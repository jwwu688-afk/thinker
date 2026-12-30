"""第 42 轮。使用临时会话、真实文件和本地工具，不访问模型或 MCP。"""
import asyncio
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core import session
from core.api_client import APIClient
from core.conversation import Conversation
from core.history.history_manager import HistoryManager, resolve_window_size
from core.session import SessionRestoreError
from core.stream_pump import StreamInterrupted
from tools.file_tools import FileRead, FileWrite, FileEdit
from tools.subagent.agent_spec import AgentSpec
from tools.todo_write import TodoWrite
from tools.task import Task
from tools.tool_manager import ToolManager


class ContextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.path = self.root / "existing.txt"
        self.path.write_bytes(b"original\nsecond")
        self.other = self.root / "child.txt"
        self.other.write_bytes(b"child")
        conv = object.__new__(Conversation)
        conv._session = None
        conv._mode = "accept"

        conv._api_client = object.__new__(APIClient)
        conv._api_client.model = "parent"
        conv._api_client._total_cost = 1
        conv._api_client._cached_tokens = conv._api_client._prompt_tokens = 0
        conv._api_client.get_completion_stream = Mock()
        conv._ui_manager = Mock()
        conv._ui_manager.wait_for_user_approval = AsyncMock(return_value=(True, ""))
        conv._pre_tool_hooks = AsyncMock(return_value=None)
        conv._post_tool_hooks = AsyncMock(return_value="")
        conv.build_system_message = Mock(return_value={"role": "system", "content": "system"})
        history = object.__new__(HistoryManager)
        history.messages_history = [[]]
        history.history_token_usage = []
        history._window_auto = True
        history._model_max_tokens = 1234
        history._compressed_for_current_usage = False
        conv._history_manager = history
        manager = object.__new__(ToolManager)
        manager.tools = {}
        for tool in (TodoWrite(), FileRead(), FileEdit(), FileWrite()):
            manager._register_tool(tool.get_tool_name(), tool)
        conv._tool_manager = manager
        for guard in (patch.object(session, "SESSIONS_DIR", self.root / "sessions"),
                      patch("tools.file_tools.WORKSPACE_ROOT", self.root),
                      patch("tools.todo_write.UIManager.display_todos")):
            guard.start()
            self.addCleanup(guard.stop)
        self.conv = conv
        self.history = history
        self.index = 0
        self.spec = AgentSpec(name="explore", description="test", body="", tools=("file_read",), model="gpt-4o")
        conv.reset_conversation()

    async def call(self, name, **args):
        self.index += 1
        call = SimpleNamespace(id=str(self.index), function=SimpleNamespace(name=name, arguments=json.dumps(args)))
        self.conv.add_message({"role": "assistant", "content": "", "tool_calls": [call]})
        return (await self.conv._handle_tool_calls([call]))[0]

    async def todo(self, text):
        todos = [dict(id="1", content=text, status="pending")]
        self.assertEqual((await self.call("todo_write", todos=todos)).status, "success")

    def reminder(self):
        return self.conv.messages[-1]["content"][-1]["text"]

    async def test_clear_drops_todos(self):
        await self.todo("only-A")
        self.assertIn("only-A", self.reminder())
        self.conv.reset_conversation()
        await self.call("file_read", path=str(self.path))
        self.assertNotIn("only-A", self.reminder())

    async def test_clear_revokes_full_read_and_edit(self):
        await self.call("file_read", path=str(self.path))
        self.conv.reset_conversation()
        edit = await self.call("file_edit", path=str(self.path), old_string="original", new_string="bad")
        write = await self.call("file_write", path=str(self.path), content="bad")
        self.assertEqual((edit.status, write.status), ("failed", "failed"))
        self.assertEqual(self.path.read_bytes(), b"original\nsecond")

    async def test_cancelled_read_cannot_grant_permission_after_completion(self):
        loop = asyncio.get_running_loop()
        started, finished = asyncio.Event(), asyncio.Event()
        allow_finish = threading.Event()
        reader = self.conv._tool_manager.resolve_tool("file_read").tool
        original = reader._act

        def delayed(*args):
            loop.call_soon_threadsafe(started.set)
            try:
                if not allow_finish.wait(timeout=10):
                    raise TimeoutError("read gate")
                return original(*args)
            finally:
                loop.call_soon_threadsafe(finished.set)

        with patch.object(reader, "_act", side_effect=delayed):
            task = asyncio.create_task(self.call("file_read", path=str(self.path)))
            try:
                await asyncio.wait_for(started.wait(), 5)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                allow_finish.set()
            await asyncio.wait_for(finished.wait(), 5)
        result = await self.call("file_write", path=str(self.path), content="bad")
        self.assertEqual(result.status, "failed")
        self.assertEqual(self.path.read_bytes(), b"original\nsecond")

    async def test_partial_read_is_not_inherited(self):
        await self.call("file_read", path=str(self.path), limit=1)
        self.conv.reset_conversation()
        result = await self.call("file_write", path=str(self.path), content="bad")
        self.assertEqual(result.status, "failed")
        self.conv._ui_manager.wait_for_user_approval.assert_not_awaited()

    async def test_resume_restores_only_confirmed_todos_and_no_reads(self):
        await self.todo("only-A")
        await self.call("todo_write", todos=[{"id": "broken"}])
        await self.call("file_read", path=str(self.path))
        a = self.conv._session.path
        self.conv.reset_conversation()
        await self.todo("only-B")
        await self.call("file_read", path=str(self.other), limit=1)
        b = self.conv._session.path
        before = a.read_bytes()
        self.conv._load_session_into_history(a)
        self.assertEqual(a.read_bytes(), before)
        for path in (self.path, self.other):
            result = await self.call("file_write", path=str(path), content="bad")
            self.assertEqual(result.status, "failed")
            self.assertIn("only-A", self.reminder())
            self.assertNotIn("only-B", self.reminder())
        self.conv._load_session_into_history(b)
        await self.call("file_read", path=str(self.path))
        self.assertIn("only-B", self.reminder())
        self.assertNotIn("only-A", self.reminder())

    async def test_bad_resume_preserves_active_state(self):
        await self.todo("still-A")
        await self.call("file_read", path=str(self.path))
        active = self.conv._session
        with self.assertRaises(SessionRestoreError):
            self.conv._load_session_into_history(self.root / "missing")
        self.assertIs(self.conv._session, active)
        result = await self.call("file_write", path=str(self.path), content="ok")
        self.assertEqual(result.status, "success")
        self.assertIn("still-A", self.reminder())

    async def test_child_isolation_and_cost(self):
        await self.todo("parent-only")
        await self.call("file_read", path=str(self.path))
        path = self.conv._session.path
        before = path.read_bytes()
        self.history._compressed_for_current_usage = True
        parent_usage = list(self.history.history_token_usage)
        messages = self.conv.messages

        async def run():
            self.assertTrue(self.conv.is_subagent)
            self.assertIs(self.conv.current_agent, self.spec)
            self.assertFalse(self.conv._is_tool_allowed("file_write"))
            self.assertEqual(self.history._model_max_tokens, resolve_window_size("gpt-4o"))
            self.assertFalse(self.history._compressed_for_current_usage)
            usage = SimpleNamespace(prompt_tokens=10, completion_tokens=2, total_tokens=12,
                                    model_extra={"cost": 2})
            self.history.update_token_usage(usage)
            self.conv._api_client._record_usage(usage)
            self.conv._write_compaction(0, "child-only", {})
            await self.call("file_read", path=str(self.other))
            self.assertNotIn("parent-only", self.reminder())
            self.assertNotIn("todo_write", self.reminder())
            self.conv.add_message({"role": "assistant", "content": "done"})

        self.conv._recursive_message_handling = run
        self.assertEqual(await self.conv.start_task(agent=self.spec, user_input="go"), "done")
        self.assertEqual(self.conv.messages, messages)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.history.history_token_usage, parent_usage)
        self.assertEqual(self.history._model_max_tokens, 1234)
        self.assertTrue(self.history._compressed_for_current_usage)
        self.assertEqual(self.conv._api_client._total_cost, 3)
        self.assertEqual(self.conv._api_client.model, "parent")
        self.assertTrue(self.conv._is_tool_allowed("file_write"))
        self.assertEqual((await self.call("file_write", path=str(self.other), content="bad")).status, "failed")
        self.assertEqual((await self.call("file_write", path=str(self.path), content="ok")).status, "success")
        self.assertIn("parent-only", self.reminder())

    async def test_setup_error_exception_and_cancellation(self):
        parent = self.conv.messages
        usage = list(self.history.history_token_usage)
        for stage in ("setup", "run", "cancel"):
            with self.subTest(stage=stage), patch("traceback.print_exc"):
                self.conv._recursive_message_handling = AsyncMock(side_effect=(
                    asyncio.CancelledError if stage == "cancel" else RuntimeError("test")))
                if stage == "setup":
                    with patch("tools.subagent.agent_spec.build_system_prompt", side_effect=ValueError("bad")):
                        result = await self.conv.start_task(agent=self.spec)
                        self.assertEqual(result.status, "failed")
                elif stage == "run":
                    result = await self.conv.start_task(agent=self.spec)
                    self.assertEqual(result.status, "failed")
                else:
                    with self.assertRaises(asyncio.CancelledError):
                        await self.conv.start_task(agent=self.spec)
                self.assertFalse(self.conv.is_subagent)
                self.assertIsNone(self.conv.current_agent)
                self.assertEqual(self.history.messages_history, [parent])
                self.assertEqual(self.history.history_token_usage, usage)
                self.assertEqual(self.history._model_max_tokens, 1234)

    async def test_wrong_id_and_unfinished_todo_are_not_replayed(self):
        await self.todo("confirmed")
        fn = {"name": "todo_write", "arguments": json.dumps({
            "todos": [{"id": "2", "status": "pending", "content": "unconfirmed"}]})}
        self.conv.add_message({"role": "assistant", "content": "", "tool_calls": [
            {"id": "new", "type": "function", "function": fn}]})
        self.conv.add_message({"role": "tool", "name": "todo_write", "tool_call_id": "other",
                               "content": "待办清单已更新，共 1 项。"})
        self.conv._load_session_into_history(self.conv._session.path)
        await self.call("file_read", path=str(self.path))
        self.assertIn("confirmed", self.reminder())
        self.assertNotIn("unconfirmed", self.reminder())

    async def test_child_failure_during_page_creation(self):
        original = self.history.start_new_chat

        def broken():
            original()
            raise RuntimeError("setup failed")

        parent = self.conv.context
        with patch.object(self.history, "start_new_chat", side_effect=broken), patch("traceback.print_exc"):
            result = await self.conv.start_task(agent=self.spec)
        self.assertEqual(result.status, "failed")
        self.assertIs(self.conv.context, parent)
        self.assertEqual(len(self.history.messages_history), 1)
        self.assertEqual(len(self.history.history_token_usage), 1)

    async def test_task_tool_preserves_cancel_and_parent_receipt(self):
        tool = object.__new__(Task)
        tool._subagent_manager = Mock()
        tool._subagent_manager.list_types.return_value = ["explore"]
        tool._subagent_manager.get_spec.return_value = self.spec
        tool._ui_manager = Mock()
        self.conv._tool_manager._register_tool("task", tool)
        await self.todo("parent-only")
        self.conv._post_tool_hooks.reset_mock()

        async def stop():
            self.conv.context.interrupted = True

        self.conv._recursive_message_handling = stop
        with patch("core.conversation.Conversation", return_value=self.conv):
            result = await self.call("task", description="read", prompt="child-only", subagent_type="explore")
        self.assertEqual(result.status, "cancelled")
        self.assertIn("parent-only", self.reminder())
        self.assertEqual(self.conv.messages[-1]["name"], "task")
        self.conv._post_tool_hooks.assert_not_awaited()

    async def test_escape_returns_cancelled_not_prompt(self):
        self.history.auto_messages_compression = AsyncMock()
        self.conv._get_messages_with_cache_mark = lambda: self.conv.messages
        self.conv._get_available_tools = AsyncMock(return_value=[])
        self.conv._api_client.get_completion_stream.return_value = iter([])
        with patch("core.conversation.iter_stream_with_esc", side_effect=StreamInterrupted):
            result = await self.conv.start_task(agent=self.spec, user_input="secret prompt")
        request = self.conv._api_client.get_completion_stream.call_args.args[0]
        self.assertEqual(request["model"], "gpt-4o")
        self.assertEqual(result.status, "cancelled")
        self.assertNotIn("secret prompt", result)
        self.assertFalse(self.conv.is_subagent)
        self.assertEqual(len(self.history.messages_history), 1)
        self.assertEqual(len(self.history.history_token_usage), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
