"""第 39 轮：跑真实恢复入口、清理和磁盘追加，界面与模型调用用替身。"""
import asyncio
import gzip
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import main
from core import commands, session
from core.conversation import Conversation
from core.history.history_manager import HistoryManager
from core.session import SessionStore, load_messages_for_resume


def user(text):
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def old(path):
    stamp = time.time() - 40 * 86400
    os.utime(path, (stamp, stamp))


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        isolated = patch.object(session, "SESSIONS_DIR", self.root)
        isolated.start()
        self.addCleanup(isolated.stop)
        self.store = SessionStore.create(messages=[user("旧消息" * 100)])
        self.path = self.store.path
        self.gz = self.path.with_suffix(".jsonl.gz")

        conv = object.__new__(Conversation)
        conv._task_depth = 0
        conv._history_manager = object.__new__(HistoryManager)
        conv._history_manager.messages_history = [[]]
        conv._history_manager.history_token_usage = []
        conv._session = None
        conv._ui_manager = Mock()
        conv._ui_manager.get_numbered_choice = AsyncMock(return_value=0)
        conv._api_client = Mock(model="test")
        conv.build_system_message = Mock(return_value={"role": "system", "content": "fresh"})
        conv._run_session_start_hooks = AsyncMock()
        conv._read_user_input = AsyncMock(return_value="新消息")
        conv._recursive_message_handling = AsyncMock()
        conv.shutdown = AsyncMock()
        self.conv = conv

    def archive(self):
        self.assertEqual(SessionStore.compress_sessions([self.path])["count"], 1)
        return self.gz.read_bytes()

    def start(self):
        with patch.object(sys, "argv", ["thinker", "--continue"]), \
                patch.object(main, "Conversation", return_value=self.conv), \
                patch.object(main, "welcome"), patch.object(main, "_print_skill_hint"), \
                patch("core.auto_memory.ensure_dir"):
            main.cli()

    def check_restart(self):
        self.assertEqual(self.conv._session.path, self.path)
        self.assertFalse(self.gz.exists())
        self.assertEqual(SessionStore.latest(os.getcwd()), self.path)
        # 新解释器重新定位同一项目的最近会话，避免误用上一轮的内存状态。
        code = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from core import session
session.SESSIONS_DIR = Path(sys.argv[2])
path = session.SessionStore.latest(os.getcwd())
messages = session.load_messages_for_resume(path)
assert len(messages) == 2
assert messages[0]['content'][0]['text'] == '旧消息' * 100
assert messages[1]['content'][0]['text'] == '新消息'
"""
        subprocess.run([sys.executable, "-c", code, str(SRC), str(self.root)], check=True, timeout=15)

    def test_continue_reopens_archive(self):
        self.archive()
        self.start()
        self.check_restart()

    def test_resume_reopens_archive(self):
        self.archive()
        asyncio.run(commands.cmd_resume(self.conv, ""))
        self.conv.add_message(user("新消息"))
        self.check_restart()

    def test_invalid_archives_untouched(self):
        original = self.archive()
        for data in (original[:-5], b"bad", gzip.compress(b""), gzip.compress(b"{}\n"),
                     gzip.compress(b'{"type":"header"}\n{"type":'), gzip.compress(b"\xff")):
            with self.subTest(length=len(data)):
                self.gz.write_bytes(data)
                with self.assertRaises(OSError):
                    SessionStore.open_archive(self.gz)
                self.assertEqual(self.gz.read_bytes(), data)
                self.assertEqual(list(self.root.iterdir()), [self.gz])

    def test_both_directions_refuse_conflicts(self):
        live = self.path.read_bytes()
        self.gz.write_bytes(gzip.compress(live + b"\n"))
        archive = self.gz.read_bytes()
        self.assertTrue(SessionStore.compress_sessions([self.path])["failed"])
        with self.assertRaises(OSError):
            SessionStore.open_archive(self.gz)
        self.assertEqual(self.path.read_bytes(), live)
        self.assertEqual(self.gz.read_bytes(), archive)

    def test_restore_write_failure_and_state(self):
        archive = self.archive()
        self.conv._session = self.store
        self.conv._history_manager.messages_history[-1] = [user("当前对话")]
        with patch.object(os, "fsync", side_effect=OSError("disk full")):
            asyncio.run(commands.cmd_resume(self.conv, ""))
            self.conv._ui_manager.print_error.assert_called_once()
            self.assertEqual(self.conv.messages, [user("当前对话")])
            self.assertIs(self.conv._session, self.store)
            self.assertEqual(self.conv._history_manager.history_token_usage, [])
            with self.assertRaises(SystemExit) as failure:
                self.start()
            self.assertNotEqual(failure.exception.code, 0)
            self.conv._read_user_input.assert_not_awaited()
        self.assertEqual(self.gz.read_bytes(), archive)
        self.assertEqual(list(self.root.iterdir()), [self.gz])

    def test_active_excluded_after_resume(self):
        old(self.path)
        asyncio.run(commands.cmd_resume(self.conv, ""))
        self.conv._ui_manager.get_numbered_choice.reset_mock()
        asyncio.run(commands.cmd_clean(self.conv, ""))
        self.conv._ui_manager.get_numbered_choice.assert_not_awaited()
        self.conv.add_message(user("新消息"))
        self.check_restart()

    def test_modified_during_confirmation(self):
        for action in (0, 1):
            with self.subTest(action=action):
                old(self.path)
                def choose(title, items):
                    if "删除" in title:
                        return 0
                    self.store.append_message(user("另一个终端"))
                    return action
                self.conv._ui_manager.get_numbered_choice = AsyncMock(side_effect=choose)
                asyncio.run(commands.cmd_clean(self.conv, ""))
                self.assertTrue(self.path.exists())
                self.assertFalse(self.gz.exists())
                self.assertEqual(load_messages_for_resume(self.path)[-1], user("另一个终端"))

    def test_torn_tail_unicode_and_counts(self):
        special = user("一\u2028二\u2029三\u0085四")
        self.store.append_message(special)
        with self.path.open("ab") as out:
            out.write(b'null\n[]\n{"type":"message","message":1}\n{"type":"message","text":"\xe4')
        before = self.path.read_bytes()
        asyncio.run(commands.cmd_resume(self.conv, ""))
        self.conv.add_message(user("续写"))
        self.assertTrue(self.path.read_bytes().startswith(before + b"\n"))
        self.assertEqual(self.store.count_messages(), 3)
        self.assertEqual(load_messages_for_resume(self.path)[1:], [special, user("续写")])
        self.store.append_compaction(keep_from=2, summary="摘要")
        self.assertEqual(load_messages_for_resume(self.path)[1:], [user("续写")])

    def test_complete_unterminated_line(self):
        self.path.write_bytes(self.path.read_bytes().rstrip(b"\r\n"))
        self.store.append_message(user("下一条"))
        self.assertEqual(len(SessionStore.load(self.path)[0]), 2)

    def test_missing_target_not_recreated(self):
        self.path.unlink()
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.store.append_message(user("不能丢在无头文件里"))
        self.assertIn("[会话存档]", errors.getvalue())
        self.assertFalse(self.path.exists())

    def test_concurrent_append_during_compression(self):
        with patch.object(os, "fsync", side_effect=lambda fd: self.store.append_message(user("另一个进程"))):
            result = SessionStore.compress_sessions([self.path])
        self.assertTrue(result["failed"])
        self.assertEqual(list(self.root.iterdir()), [self.path])
        self.assertEqual(load_messages_for_resume(self.path)[-1], user("另一个进程"))

    def test_concurrent_creation_during_restore(self):
        archive = self.archive()
        with patch.object(os, "fsync", side_effect=lambda fd: self.path.write_bytes(b"other")):
            with self.assertRaises(OSError):
                SessionStore.open_archive(self.gz)
        self.assertEqual(self.path.read_bytes(), b"other")
        self.assertEqual(self.gz.read_bytes(), archive)
        self.assertEqual(set(self.root.iterdir()), {self.path, self.gz})

    def test_session_create_retries(self):
        with patch.object(SessionStore, "create", side_effect=OSError("disk full")):
            self.conv.add_message(user("第一次"))
        self.conv._ui_manager.print_warning.assert_called_once()
        self.assertIsNone(self.conv._session)
        self.conv.add_message(user("第二次"))
        self.assertEqual(load_messages_for_resume(self.conv._session.path), [user("第一次"), user("第二次")])

    def test_compaction_and_repair_roundtrip(self):
        self.store.append_compaction(keep_from=1, summary="先前摘要")
        self.store.append_message({"role": "assistant", "tool_calls": [{"id": "c1", "name": "file_read"}]})
        original = self.path.read_bytes()
        self.archive()
        preview = session.inspect_session(self.gz)
        store, restored = SessionStore.open_for_resume(self.gz)
        self.assertTrue(preview["compacted"])
        self.assertEqual(preview["effective"], restored)
        self.assertEqual(restored[-1]["tool_call_id"], "c1")
        self.assertEqual(store.count_messages(), 2)
        self.assertEqual(store.path.read_bytes(), original)
        store.append_message(user("继续"))
        self.assertEqual(load_messages_for_resume(store.path), restored + [user("继续")])

    def test_bad_compaction_never_hides_future_messages(self):
        self.store.append_compaction(keep_from=2, summary="越界")
        self.store.append_message(user("继续"))
        self.assertEqual(len(load_messages_for_resume(self.path)), 2)
        self.assertEqual(load_messages_for_resume(self.path)[-1], user("继续"))

    def test_write_errors_visible(self):
        errors = io.StringIO()
        before = self.path.read_bytes()
        with redirect_stderr(errors):
            self.store.append_message(user("\ud800"))
        self.assertIn("[会话存档]", errors.getvalue())
        self.assertEqual(self.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
