# 第 47 轮。真实本地子进程与临时会话，禁止依赖外部服务。
import asyncio
import os
import sys
import time
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core import tool_output_store as store
from core.agent_context import AgentContext
from core.conversation import Conversation
from core.history.history_manager import HistoryManager, message_text
from core.session import SessionStore, load_messages_for_resume
from tools.cmd_runner import CmdRunner
from tools.file_tools import FileRead
from tools.tool_manager import ToolManager, ToolRegistration


def emit(n, errors=0, code=0):
    return (f'"{sys.executable}" -c "import os; '
            f"os.write(1,b'A'*{n}+b'CENTER'+b'Z'*{n}); "
            f"os.write(2,b'E'*{errors}+b'ERROR-MID'+b'F'*{errors}); "
            f'raise SystemExit({code})"')


class CommandLogs(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        base = patch.object(store, "TOOL_RESULTS_DIR", self.root / "logs")
        base.start()
        self.addCleanup(base.stop)
        token = store.output_scope.set(("session", "id"))
        self.addCleanup(store.output_scope.reset, token)
        self.runner = CmdRunner()

    async def test_character_limit_then_byte_limit(self):
        for size in (20_000, 500_000):
            result = await self.runner.act(command=emit(size, size, 7))
            self.assertEqual(result.exit_code, 7)
            self.assertNotIn("CENTER", result)
            stdout, stderr = result.with_note("hook").logs
            for log, expected in [(stdout, b"A"*size + b"CENTER" + b"Z"*size),
                                  (stderr, b"E"*size + b"ERROR-MID" + b"F"*size)]:
                self.assertEqual(log.path.read_bytes(), expected)
                self.assertEqual(log.total, len(expected))
                self.assertIn(str(log.path), result)
            self.assertLess(len(result), 63_000)

    async def test_short_and_combined(self):
        self.assertFalse((await self.runner.act(command=emit(10))).logs)
        self.assertFalse(list(self.root.rglob("*")))
        result = await self.runner.act(command=emit(9000, 9000))
        self.assertEqual(len(result.logs), 2)
        self.assertEqual(result.logs[1].path.read_bytes(), b"E"*9000 + b"ERROR-MID" + b"F"*9000)

    async def test_write_failure(self):
        with patch.object(store, "_directory", side_effect=PermissionError):
            result = await self.runner.act(command=emit(300_000))
        self.assertIn("保存失败", result)
        self.assertNotIn("完整原文已保存", result)
        self.assertIn("ERROR-MID", result)
        self.assertEqual(result.exit_code, 0)

    async def test_limits_and_no_partial_publication(self):
        for key in ("MAX_STREAM_BYTES", "MAX_SESSION_BYTES"):
            with patch.object(store, key, 100):
                result = await self.runner.act(command=emit(300_000))
            self.assertIn("容量上限", result)
            self.assertIsNone(result.logs[0].path)
            self.assertFalse(list(self.root.rglob("*.tmp")))
            self.assertEqual(result.logs[1].path.read_bytes(), b"ERROR-MID")

    async def test_clean_referenced_text_only(self):
        with patch("core.session.SESSIONS_DIR", self.root):
            session = SessionStore.create()
            path = session.path
            conv = object.__new__(Conversation)
            conv._session = session
            preview = conv._externalize_tool_output("长" * 80000, {"id": "log1"})
            target = next(self.root.rglob("log1.txt"))
            other = target.with_name("other.txt")
            other.write_text("keep")
            message = {"role": "tool", "tool_call_id": "log1",
                       "content": [{"type": "text", "text": preview}]}
            session.append_message(message)
            session.append_message(message)
            size = target.stat().st_size
            # 使用实际的 30 天筛选条件，避开 Windows 文件时间精度边界。
            old = time.time() - 40 * 86400
            os.utime(path, (old, old))
            report = SessionStore.usage_report(days=30)
            self.assertEqual(report["output_bytes"], size)
            self.assertEqual(SessionStore.usage_report(days=30, active=path)["output_bytes"], 0)
            self.assertEqual(SessionStore.delete_sessions([path], active=path)["count"], 0)
            self.assertTrue(target.exists())
            result = SessionStore.delete_sessions([path], versions=report["versions"])
            self.assertEqual(result["freed_bytes"], report["old_bytes"] + size)
            self.assertFalse(target.exists())
            self.assertTrue(other.exists())

    async def test_receipt_resume_and_clean(self):
        with patch("core.session.SESSIONS_DIR", self.root):
            session = SessionStore.create()
        path = session.path
        conv = object.__new__(Conversation)
        conv._context = AgentContext()
        conv._session = session
        conv._ui_manager = Mock()
        conv.add_message = session.append_message
        call = SimpleNamespace(id="id", function=SimpleNamespace(name="cmd_runner"))
        conv._mode = "auto"
        conv._pre_tool_hooks = AsyncMock(return_value=None)
        conv._post_tool_hooks = AsyncMock(return_value="HOOK")
        conv._tool_manager = object.__new__(ToolManager)
        conv._tool_manager.tools = {"cmd_runner": ToolRegistration("cmd_runner", self.runner)}
        conv._ui_manager.wait_for_user_approval = AsyncMock(return_value=(True, ""))
        result = await conv._execute_tool(call, {"command": emit(260_000, 250_000, 2)})
        self.assertEqual(result.exit_code, 2)
        self.assertEqual(store.output_scope.get(), ("session", "id"))
        self.assertEqual(result.logs[0].path.parent.name, path.stem)
        conv._finish_tool_call(call, {}, result.with_note("HOOK"), False)
        shown = conv._ui_manager.show_tool_execution.call_args.kwargs["result"]
        self.assertTrue(shown.startswith("stdout"))
        self.assertIn("stderr", shown.splitlines()[1])
        self.assertIn("AAAAA", shown)
        self.assertIn("ZZZZZ", shown)
        self.assertIn("EEEEE", shown)
        self.assertIn("FFFFF", shown)
        text = message_text(load_messages_for_resume(path)[-1])
        self.assertIn("HOOK", text)
        self.assertEqual(conv._externalize_tool_output(result, call).count("完整原文已保存到"), 2)
        manager = HistoryManager()
        manager.set_repeatable_checker(lambda name: True)
        manager.messages_history = [[dict(role="tool", name="cmd_runner", content=t)
                                     for t in (text, "last")]]
        self.assertTrue(manager._microcompact_tool_outputs(keep_recent=1))
        folded = message_text(manager.messages_history[-1][0])
        for log in result.logs:
            self.assertEqual(text.count(str(log.path)), 1)
            self.assertIn(str(log.path), folded)
            self.assertIn(str(log.total), text)
        self.assertFalse(list(self.root.rglob("*.txt")))
        other = result.logs[0].path.parent / "other.txt"
        other.write_text("keep")
        orphan = result.logs[0].path.with_suffix(".log.tmp")
        orphan.write_bytes(b"stale")
        self.assertEqual(SessionStore.delete_sessions([path])["count"], 1)
        self.assertTrue(other.exists())
        self.assertFalse(orphan.exists())
        self.assertFalse(list(self.root.rglob("*.log")))

    async def test_large_file_change_rejects_edit(self):
        from tools.file_tools import FileEdit

        path = self.root / "changing.txt"
        path.write_bytes(b"old\n" + b"z" * 200_000)
        await FileRead().act(path=str(path), offset=0, limit=1)
        with path.open("ab") as target:
            target.write(b"later")
        result = await FileEdit().act(path=str(path), old_string="old", new_string="new")
        self.assertEqual(result.status, "failed")
        self.assertTrue(path.read_bytes().startswith(b"old"))

    async def test_short_write_cannot_be_published(self):
        log = store.CommandLog("stdout")
        log.total = 100
        log.write(b"partial")
        log.publish(b"", b"")
        self.assertIsNone(log.path)
        self.assertIn("字节数不符", log.error)
        self.assertFalse(list(self.root.rglob("*.tmp")))

    async def test_timeout_removes_staging(self):
        stdout = asyncio.StreamReader()
        stdout.feed_data(b"x" * 500_000)
        stdout.feed_eof()
        stderr = asyncio.StreamReader()
        stderr.feed_eof()
        process = Mock(stdout=stdout, stderr=stderr)

        async def timeout():
            await asyncio.sleep(0)
            self.assertTrue(list(self.root.rglob("*.tmp")))
            raise asyncio.TimeoutError()

        process.wait = timeout
        with patch("asyncio.create_subprocess_shell", AsyncMock(return_value=process)), \
                patch.object(self.runner, "_kill_process_tree", AsyncMock()):
            result = await self.runner.act(command="mock")
        self.assertIn("超时", result)
        self.assertFalse(list(self.root.rglob("*.*")))

    async def test_original_bytes_and_partial_read(self):
        stream = asyncio.StreamReader()
        payload = b"raw\r\n" * 80000 + b"\xff"
        stream.feed_data(payload)
        stream.feed_eof()
        log = store.CommandLog("stdout")
        captured = await self.runner._read_stream(stream, log)
        log.publish(captured[1], captured[2])
        self.assertEqual(log.path.read_bytes(), payload)
        self.assertTrue(captured[3])
        with patch.object(Path, "read_bytes", side_effect=AssertionError("整文件读取")):
            page = await FileRead().act(path=str(log.path), offset=5, limit=1)
            self.assertIn("offset=6", page)

    async def test_large_page(self):
        path = self.root / "large.log"
        path.write_bytes(b"one\r\n" * 60000 + "中段标记\n".encode() + b"x"*700000)
        with patch.object(Path, "read_bytes", side_effect=AssertionError("整文件读取")):
            page = await FileRead().act(path=str(path), offset=60000, limit=1)
            self.assertIn("中段标记", page)
            self.assertIn("offset=60001", page)
            tail = await FileRead().act(path=str(path), offset=60001, limit=1)
            self.assertIn("截断", tail)
            self.assertLess(len(tail), 2300)

    async def test_repeated_id_keeps_snapshots(self):
        first = await self.runner.act(command=emit(32_000))
        second = await self.runner.act(command=emit(42_000))
        self.assertNotEqual(first.logs[0].path, second.logs[0].path)
        self.assertEqual(first.logs[0].path.stat().st_size, 64_006)
        with patch.object(store, "MAX_SESSION_BYTES", 1):
            result = await self.runner.act(command=emit(32_000))
        self.assertIn("会话容量上限", result)
        self.assertTrue(first.logs[0].path.exists())

    async def test_cancel_and_archive_key(self):
        stream = asyncio.StreamReader()
        stream.feed_data(b"x"*90_000)
        log = store.CommandLog("stdout")
        reader = asyncio.create_task(self.runner._read_stream(stream, log))
        await asyncio.sleep(0)
        try:
            self.assertTrue(list(self.root.rglob("*.tmp")))
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            log.abort()
        self.assertFalse(list(self.root.rglob("*.tmp")))
        self.assertEqual(store.session_key_from_path(Path("archive.jsonl.gz")), "archive")

    async def test_fold_preserves_pointer(self):
        conv = object.__new__(Conversation)
        conv._session = SimpleNamespace(path=self.root / "session.jsonl")
        text = conv._externalize_tool_output("x"*50000, {"id": "abc"})
        manager = HistoryManager()
        manager.set_repeatable_checker(lambda name: True)
        manager.messages_history = [[dict(role="tool", name="file_read", content=t)
                                     for t in (text, "last")]]
        self.assertTrue(manager._microcompact_tool_outputs(keep_recent=1))
        folded = message_text(manager.messages_history[-1][0])
        self.assertIn(str(next(self.root.rglob("abc.txt"))), folded)
        self.assertLess(len(folded), 1024)


if __name__ == "__main__":
    unittest.main(verbosity=2)
