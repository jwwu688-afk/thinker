"""第 43 轮离线回归，实际进入请求组装，模型与工具均为本地替身。"""
import copy
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from core.agent_context import AgentContext
from core.conversation import Conversation
from core.history.history_manager import HistoryManager, TokenUsage, message_text, estimate_messages_tokens
from core.history.request_budget import ContextLimitError, RequestBudget, message_cost


def batch(index, size=1000, count=1, argument="{}"):
    ids = [f"call{index}_{n}" for n in range(count)]
    calls = [{"id": key, "type": "function",
              "function": {"name": "file_read", "arguments": argument}} for key in ids]
    return [{"role": "assistant", "content": "", "tool_calls": calls}] + [
        {"role": "tool", "name": "file_read", "tool_call_id": key, "content": "文" * size}
        for key in ids
    ]


class BudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conv = object.__new__(Conversation)
        self.conv._context = AgentContext()
        self.conv._api_client = Mock(prompt_cache_enabled=False, summary_model="gpt-4o")
        self.conv._ui_manager = Mock()
        self.conv._get_available_tools = AsyncMock(return_value=[])
        history = object.__new__(HistoryManager)
        history.__init__()
        self.history = history
        self.conv._history_manager = history
        history._model_max_tokens = 8192
        history._compress_threshold, history._snip_threshold = 0.8, 0.85
        history._micro_threshold, history._collapse_threshold = 0.9, 0.95
        history._window_auto = True
        history._compressed_for_current_usage = True
        self.page = [{"role": "system", "content": "s"}, {"role": "user", "content": "查单"}]
        history.messages_history = [self.page]
        self.usage = TokenUsage(input_tokens=10, output_tokens=2, total_tokens=12)
        history.history_token_usage = [self.usage]
        self.summary = AsyncMock(return_value="已定位 orders.py")
        history.set_summarizer(self.summary)
        history.set_repeatable_checker(lambda name: name == "file_read")

    def check_pairs(self, messages):
        pending = set()
        for m in messages:
            if m["role"] == "tool":
                pending.remove(m["tool_call_id"])
            else:
                self.assertFalse(pending)
                pending = {c["id"] for c in m.get("tool_calls") or []}
        self.assertFalse(pending)

    async def test_ten_batches_on_one_goal(self):
        for i in range(10):
            self.page.extend(batch(i))
        original = copy.deepcopy(self.page)
        sent = await self.conv._prepare_messages([])
        self.assertEqual(estimate_messages_tokens(original), 10112)
        self.assertEqual(await self.conv._prepare_messages([]), sent)
        self.assertEqual(len(sent), 22)
        self.assertEqual(sent[:2], original[:2])
        self.assertEqual(sent[-6:], original[-6:])
        self.assertLessEqual(message_cost(sent), 7168)
        self.check_pairs(sent)
        self.assertEqual(self.page, original)
        self.assertIs(self.history.history_token_usage[-1], self.usage)
        self.summary.assert_not_awaited()

    async def test_switch_and_consecutive_parallel_groups(self):
        self.history.update_window_for_model("gpt-4o")
        for i in range(5):
            self.page.extend(batch(i, 1300, 2))
        self.assertEqual(await self.conv._prepare_messages([]), self.page)
        self.history._model_max_tokens = 8192
        for n in (2, 4):
            self.page.extend(batch(n + 10, 1000, n))
            sent = await self.conv._prepare_messages([])
            self.assertEqual(sent[-n-1:], self.page[-n-1:])
            self.assertLessEqual(message_cost(sent), 7168)
            self.check_pairs(sent)
        self.summary.assert_not_awaited()

    async def test_tools_and_oversized_latest_group_stop_before_stream(self):
        for tools in ([{"description": "大" * 8300}], []):
            if not tools:
                self.page.extend(batch(1, 2000, 4))
            self.conv._get_available_tools.return_value = tools
            self.assertFalse(await self.conv._run_one_iteration())
            self.conv._api_client.get_completion_stream.assert_not_called()
            self.conv._api_client.get_completion.assert_not_called()
            self.assertIn("8,192", self.conv._ui_manager.print_error.call_args.args[0])
        self.summary.assert_not_awaited()

    async def test_summary_and_parallel_pairing(self):
        self.page.extend(batch(0, 40, argument=json.dumps({"path": "x" * 30000})))
        self.page.extend(batch(1, 400, 2))
        before = copy.deepcopy(self.page)
        sent = await self.conv._prepare_messages([])
        self.summary.assert_awaited_once()
        self.assertIn("已定位", message_text(sent[2]))
        self.assertEqual(sent[:2], before[:2])
        self.assertEqual(sent[-3:], before[-3:])
        self.assertEqual(self.page, before)
        self.check_pairs(sent)

    async def test_failure_and_large_summary(self):
        self.page.extend(batch(1, 50, argument="a" * 32000))
        self.page.extend(batch(2, 80))
        original = copy.deepcopy(self.page)
        self.summary.side_effect = [RuntimeError("offline"), "大" * 10000]
        for expected in ("摘要失败", "摘要后"):
            with self.assertRaisesRegex(ContextLimitError, expected):
                await self.conv._prepare_messages([])
            self.assertEqual(self.page, original)
        self.assertEqual(self.summary.await_count, 2)

    async def test_no_summary_for_short_request_or_stale_high_usage(self):
        self.usage.total_tokens = 100000
        self.history._compressed_for_current_usage = False
        self.assertEqual(await self.conv._prepare_messages([]), self.page)
        self.summary.assert_not_awaited()
        self.assertEqual(self.usage.total_tokens, 100000)

    async def test_summary_accounting_and_middle(self):
        self.conv._api_client.get_completion.return_value = (SimpleNamespace(content="摘要"), object())
        old = [{"role": "assistant", "content": "甲" * 30000 + "\n决定采用 src/orders.py\n" + "乙"*30000}]
        self.assertEqual(await self.conv._summarize_messages(old), "摘要")
        self.assertEqual(await self.conv._summarize_messages(old), "摘要")
        self.conv._api_client.get_completion.assert_called_once()
        request = self.conv._api_client.get_completion.call_args.args[0]
        text = message_text(request["messages"][1])
        self.assertLessEqual(len(text), 24000)
        self.assertIn("决定采用", text)
        self.assertIn("src/orders.py", text)
        self.assertIs(self.history.history_token_usage[-1], self.usage)

    async def test_normal_request_includes_tools_and_respects_fixed_window(self):
        self.page.extend(batch(1, 6000))
        self.history._window_auto = False
        self.history.update_window_for_model("gpt-4o")
        self.assertEqual(self.history.model_window, 8192)
        tools = [{"type": "function", "function": {"name": "search", "description": "查" * 1500}}]
        with self.assertRaisesRegex(ContextLimitError, "工具定义"):
            await self.conv._prepare_messages(tools)
        self.summary.assert_not_awaited()

    async def test_task_window_restored_after_failure(self):
        self.history._model_max_tokens = 200000
        self.page.extend(batch(1, 75000))
        with self.history.task_page("deepseek-chat"):
            self.assertEqual(self.history.model_window, 64000)
            self.history.messages_history[-1] = copy.deepcopy(self.page)
            with self.assertRaises(ContextLimitError):
                await self.conv._prepare_messages([])
        self.assertEqual(self.history.model_window, 200000)
        self.assertEqual(await self.conv._prepare_messages([]), self.page)

    async def test_summary_uses_original_middle_and_rechecks_result(self):
        self.page.extend(batch(1, argument="x" * 32000))
        self.page[-1]["content"] = "早" * 5000 + "决定保留 orders.py" + "晚" * 5000
        self.page.extend(batch(2, 100))
        await self.conv._prepare_messages([])
        source = self.summary.await_args.args[0]
        self.assertIn("决定保留 orders.py", message_text(source[-1]))
        self.summary.assert_awaited_once()

    async def test_many_rounds_and_latest_target(self):
        for i in range(5):
            self.page.extend(batch(i, 3000))
            self.page.append({"role": "user", "content": f"第{i}个目标"})
        self.page.extend(batch(7, 1500, 2))
        sent = await self.conv._prepare_messages([])
        self.assertEqual(sent[-4:], self.page[-4:])
        self.assertLessEqual(message_cost(sent), 7168)
        self.check_pairs(sent)

    async def test_write_receipt_keeps_original_when_reads_can_fold(self):
        self.page.extend(batch(0, 1400))
        self.page[2]["tool_calls"][0]["function"]["name"] = "file_write"
        self.page[3]["name"] = "file_write"
        for i in range(1, 9):
            self.page.extend(batch(i))
        sent = await self.conv._prepare_messages([])
        self.assertEqual(sent[3], self.page[3])
        self.assertLessEqual(message_cost(sent), 7168)
        self.summary.assert_not_awaited()

    async def test_fresh_estimate_reaches_ordinary_compression(self):
        self.history._model_max_tokens = 100000
        self.page.extend(batch(0, 87000, 1))
        # 旧账本仅有 12 token，当前回执已经触发 L3。
        with patch.object(self.history, "_microcompact_tool_outputs", return_value=False) as fold:
            await self.conv._prepare_messages([])
            fold.assert_called_once_with()
        self.summary.assert_not_awaited()

    async def test_fit_after_tool_schema_growth(self):
        for i in range(6):
            self.page.extend(batch(i))
        self.assertEqual(await self.conv._prepare_messages([]), self.page)
        tools = [{"type": "function", "function": {"name": "lookup", "description": "查" * 2100}}]
        sent = await self.conv._prepare_messages(tools)
        self.assertLess(message_cost(sent), message_cost(self.page))
        self.assertLessEqual(message_cost(sent), RequestBudget.for_tools(8192, tools).available)
        self.assertEqual(sent[-6:], self.page[-6:])
        self.summary.assert_not_awaited()

    async def test_dangling_call_and_budget(self):
        self.page.append(batch(9, count=2)[0])
        sent = await self.conv._prepare_messages([])
        self.check_pairs(sent)
        self.assertEqual(len(self.page), 3)
        self.assertEqual(RequestBudget.for_tools(8192, []).available, 7168)


if __name__ == "__main__":
    unittest.main(verbosity=2)
