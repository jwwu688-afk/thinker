"""第 40 轮。只模拟界面、Hook 和外部服务，使用真实工具调度和回执。"""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.agent_context import AgentContext
from core.conversation import Conversation
from core.history.history_manager import HistoryManager
from core.permissions import classify
from tools.cmd_runner import CmdRunner
from tools.file_tools import FileRead
from tools.tool_manager import ToolManager, ToolRegistration


def call(name, key="a", **args):
    return SimpleNamespace(id=key, function=SimpleNamespace(name=name, arguments=json.dumps(args)))


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.messages = []
        conv = object.__new__(Conversation)

        conv._context = AgentContext()
        conv._mode = "default"
        conv.add_message = self.messages.append
        conv._ui_manager = Mock()
        conv._ui_manager.wait_for_user_approval = AsyncMock(return_value=(True, ""))
        conv._pre_tool_hooks = AsyncMock(return_value=None)
        conv._post_tool_hooks = AsyncMock(return_value="")
        conv._tool_manager = object.__new__(ToolManager)
        self.tools = {name: SimpleNamespace(act=AsyncMock(return_value="ok")) for name in
                      ("file_read", "file_glob", "file_grep", "file_write", "todo_write", "task", "skill", "cmd_runner")}
        conv._tool_manager.tools = {name: ToolRegistration(name, tool) for name, tool in self.tools.items()}
        self.conv = conv
        reminder = patch("core.conversation.get_reminder", return_value="last")
        reminder.start()
        self.addCleanup(reminder.stop)

    def restrict(self):

        self.conv._context = AgentContext.child(SimpleNamespace(name="explore", tools=("file_read",),
                                                   tools_text=lambda: "file_read"))

    async def dispatch(self, *calls):
        self.messages.clear()
        results = await self.conv._handle_tool_calls(calls)
        self.assertEqual([m["tool_call_id"] for m in self.messages], [c.id for c in calls])
        self.assertEqual([len(m["content"]) for m in self.messages], [1] * (len(calls) - 1) + [2])
        self.assertEqual(self.messages[-1]["content"][-1]["text"], "last")
        return results

    async def test_forbidden_single(self):
        self.restrict()
        result = await self.dispatch(call("todo_write"))
        self.tools["todo_write"].act.assert_not_awaited()
        self.conv._post_tool_hooks.assert_not_awaited()
        self.assertEqual(result[0].status, "denied")

    async def test_forbidden_group(self):
        self.restrict()
        calls = [call(name, str(i)) for i, name in enumerate(
            ("todo_write", "file_read", "file_grep", "file_glob", "task", "skill", "file_write"))]
        results = await self.dispatch(*calls)
        for name, tool in self.tools.items():
            self.assertEqual(tool.act.await_count, int(name == "file_read"), name)
        self.conv._ui_manager.wait_for_user_approval.assert_not_awaited()
        self.assertEqual([r.status for r in results], ["denied", "success"] + ["denied"] * 5)
        self.conv._post_tool_hooks.assert_awaited_once()

    async def test_todo_is_serial(self):
        async def read(path):
            self.events.append(path + ":start")
            await asyncio.sleep(0)
            self.events.append(path + ":end")
            return "read"

        async def update():
            self.events.append("todo")
            return "ok"

        self.tools["file_read"].act.side_effect = read
        self.tools["todo_write"].act.side_effect = update
        await self.dispatch(call("file_read", "1", path="A"), call("todo_write", "2"),
                            call("file_read", "3", path="B"))
        self.assertEqual(self.events, ["A:start", "A:end", "todo", "B:start", "B:end"])
        self.conv._ui_manager.wait_for_user_approval.assert_not_awaited()

    async def test_hook_denial_consistent(self):
        async def pre(name, args):
            return "blocked" if args.get("path") == "deny" else None

        self.conv._pre_tool_hooks.side_effect = pre
        denied = call("file_read", path="deny", need_user_approve=False)
        single = await self.dispatch(denied)
        first = self.messages[0]["content"][0]
        group = await self.dispatch(denied, call("file_read", "b", path="allow"))
        self.assertEqual(self.messages[0]["content"][0], first)
        self.assertEqual((single[0].status, group[0].status), ("denied", "denied"))
        self.tools["file_read"].act.assert_awaited_once_with(path="allow")
        self.conv._post_tool_hooks.assert_awaited_once()

    async def test_approval_order_and_plan(self):
        async def pre(name, args):
            self.events.append("pre")
        async def approve(default_yes):
            self.events.append(("ask", default_yes))
            return False, "no"
        self.conv._pre_tool_hooks.side_effect = pre
        self.conv._ui_manager.wait_for_user_approval.side_effect = approve
        results = await self.dispatch(call("file_read", "1", need_user_approve=True),
                                      call("file_write", "2"), call("cmd_runner", "3", command="git reset --hard"))
        self.assertEqual(self.events, ["pre", ("ask", True), "pre", ("ask", True), "pre", ("ask", False)])
        self.assertEqual([r.status for r in results], ["denied"] * 3)
        self.conv._mode = "plan"
        results = await self.dispatch(call("file_write", need_user_approve=False))
        self.assertEqual(results[0].status, "denied")
        self.assertEqual(self.events[-1], "pre")
        self.tools["file_write"].act.assert_not_awaited()
        self.conv._post_tool_hooks.assert_not_awaited()

    async def test_partial_failures_and_cancel(self):
        async def read(path):
            if path == "cancel":
                raise asyncio.CancelledError
            if path == "bad":
                raise OSError("oops")
            return "ok"

        self.tools["file_read"].act.side_effect = read
        results = await self.dispatch(*(call("file_read", path, path=path) for path in ("cancel", "bad", "ok")))
        self.assertEqual([r.status for r in results], ["cancelled", "failed", "success"])
        self.conv._post_tool_hooks.assert_awaited_once()

    async def test_cancel_subtask_restores_main_history(self):
        history = object.__new__(HistoryManager)
        history.messages_history = [["original"]]
        history.history_token_usage = [1]
        self.conv._history_manager = history
        self.conv.add_message = lambda message: history.messages_history[-1].append(message)
        self.conv._recursive_message_handling = AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            await self.conv.start_task("test", "stop")
        self.assertEqual(history.messages_history, [["original"]])
        self.assertEqual(history.history_token_usage, [1])
        self.assertIsNone(self.conv.current_agent)
        self.assertFalse(self.conv.is_subagent)

    async def test_classify_once_and_serialize_prompts(self):
        async def approve(default_yes):
            self.events.append("asked")
            await asyncio.sleep(0)
            self.events.append("answered")
            return True, ""

        self.conv._ui_manager.wait_for_user_approval.side_effect = approve
        with patch("core.conversation.classify", wraps=classify) as check:
            results = await self.dispatch(call("file_read", "1"), call("file_glob", "2"),
                                          call("file_read", "3", need_user_approve=True),
                                          call("file_read", "4", need_user_approve=True))
        self.assertEqual(check.call_count, 4)
        self.assertEqual(self.events, ["asked", "answered"] * 2)
        self.assertTrue(all(r.status == "success" for r in results))

    async def test_post_hook_error_preserves_completed_write(self):
        self.conv._post_tool_hooks.side_effect = OSError("hook failed")
        results = await self.dispatch(call("file_write"))
        self.tools["file_write"].act.assert_awaited_once()
        self.assertEqual(results[0].status, "success")
        self.assertEqual(self.messages[0]["content"][0]["text"], "ok")
        self.conv._ui_manager.print_warning.assert_called_once()

    async def test_cancel_parent(self):
        started = asyncio.Event()
        async def blocked():
            started.set()
            await asyncio.Event().wait()
        self.tools["file_read"].act.side_effect = blocked
        calls = [call("file_glob", "1"), call("file_read", "2"), call("todo_write", "3")]
        task = asyncio.create_task(self.conv._handle_tool_calls(calls))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual([m["tool_call_id"] for m in self.messages], ["1", "2", "3"])
        self.assertEqual(self.messages[0]["content"][0]["text"], "ok")
        for item in self.messages[1:]:
            self.assertIn("取消", item["content"][0]["text"])
        self.tools["todo_write"].act.assert_not_awaited()

    async def test_failed_builtin_and_bad_arguments(self):
        self.conv._tool_manager.tools["file_read"] = ToolRegistration("file_read", FileRead())
        invalid = call("file_read", "2")
        invalid.function.arguments = None
        results = await self.dispatch(call("file_read", path=""), invalid)
        self.assertEqual([r.status for r in results], ["failed", "failed"])
        self.conv._post_tool_hooks.assert_not_awaited()

    async def test_stdout_only_and_no_output_on_nonzero_exit(self):
        runner = CmdRunner()
        for prefix in ("print(123); ", ""):
            result = await runner.act(command=f'"{sys.executable}" -c "{prefix}raise SystemExit(1)"')
            self.assertEqual((result.status, result.exit_code), ("failed", 1))
            self.assertIn("退出码 1", result)
            self.assertEqual(result.stderr, "")
            self.assertEqual(result.stdout.strip(), "123" if prefix else "")

    async def test_mcp_errors(self):
        fake = AsyncMock()
        self.conv._tool_manager._mcp_client = Mock()
        self.conv._tool_manager._register_server("test", fake, [SimpleNamespace(name="external")])
        self.conv._mode = "auto"
        for flag in ("is_error", "isError"):
            fake.call_tool.return_value = SimpleNamespace(content=[SimpleNamespace(text="failed remotely")],
                                                          **{flag: True})
            results = await self.dispatch(call("mcp__test__external"))
            self.assertEqual(results[0].status, "failed")
            self.assertIn("failed remotely", self.messages[0]["content"][0]["text"])
        fake.call_tool.return_value = {"content": [{"text": "remote detail"}], "isError": True}
        results = await self.dispatch(call("mcp__test__external"))
        self.assertEqual(results[0].status, "failed")
        self.assertIn("remote detail", results[0])
        fake.call_tool.side_effect = OSError("offline")
        results = await self.dispatch(call("mcp__test__external"))
        self.assertEqual(results[0].status, "failed")
        self.conv._post_tool_hooks.assert_not_awaited()
        fake.call_tool.side_effect = None
        fake.call_tool.return_value = SimpleNamespace(content=[SimpleNamespace(text="error is just text")], isError=False)
        results = await self.dispatch(call("mcp__test__external"))
        self.assertEqual(results[0].status, "success")
        self.conv._post_tool_hooks.assert_awaited_once()

    async def test_command_exit_and_both_streams(self):
        self.conv._tool_manager.tools["cmd_runner"] = ToolRegistration("cmd_runner", CmdRunner())
        self.conv._mode = "auto"
        self.conv._post_tool_hooks.return_value = "\npost ran"
        for code in (1, 7, 0):
            command = (f'"{sys.executable}" -c "import sys; print(123); '
                       f'print(456, file=sys.stderr); sys.exit({code})"')
            results = await self.dispatch(call("cmd_runner", command=command))
            result = results[0]
            self.assertEqual(result.exit_code, code)
            self.assertEqual(result.status, "failed" if code else "success")
            self.assertIn("123", result.stdout)
            self.assertIn("456", result.stderr)
            text = self.messages[0]["content"][0]["text"]
            self.assertIn("123", text)
            self.assertIn("456", text)
            self.assertEqual("post ran" in text, code == 0)
            if code:
                self.assertIn(f"退出码 {code}", text)
        self.conv._post_tool_hooks.assert_awaited_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
