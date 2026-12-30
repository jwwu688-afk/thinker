"""第 44 轮。替换 SDK 网络入口，把原始分片交给真实 APIClient 和 Conversation。"""
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import httpx
from openai import APIStatusError
from openai.types.chat import ChatCompletionChunk

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from core.api_client import APIClient
from core.agent_context import AgentContext
from core.conversation import Conversation
from core.stream_pump import StreamInterrupted


def frame(text=None, reason=None, tokens=None, calls=None, empty=False):
    delta = {"content": text, "tool_calls": calls}
    choices = [] if empty else [{"index": 0, "delta": delta, "finish_reason": reason}]
    usage = None if tokens is None else dict(prompt_tokens=tokens, completion_tokens=1,
                                             total_tokens=tokens + 1, cost=0.25)
    return ChatCompletionChunk(id="chat-1", created=1, model="offline", object="chat.completion.chunk",
                               choices=choices, usage=usage)


def tool(arguments="{}", key="a", index=0):
    return dict(index=index, id=key, type="function",
                function={"name": "file_write", "arguments": arguments})


def rejection(status, param=None):
    request = httpx.Request("POST", "https://example.invalid/")
    return APIStatusError("rejected", response=httpx.Response(status, request=request),
                          body={"param": param, "message": "unsupported parameter"})


def broken():
    yield frame("前半段", tokens=7)
    raise httpx.ReadError("offline")


class ResponseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        api = object.__new__(APIClient)
        api.model = "offline"
        api._total_cost = api._cached_tokens = api._prompt_tokens = 0
        api.client = Mock()
        self.create = api.client.chat.completions.create
        self.api = api
        conv = object.__new__(Conversation)
        conv._context = AgentContext(is_subagent=True)
        conv._api_client = api
        conv._history_manager = Mock()
        conv._ui_manager = Mock()
        conv._get_available_tools = AsyncMock(return_value=[])
        conv._prepare_messages = AsyncMock(return_value=[])
        conv._print_context_window_and_total_cost = Mock()
        conv._handle_tool_calls = AsyncMock()
        conv.add_message = Mock()
        self.conv = conv

    def collect(self, *frames):
        self.create.return_value = iter(frames)
        return list(self.api.get_completion_stream({"messages": []}))

    def test_merged(self):
        chunks = self.collect(frame("final", "stop", 11))
        self.assertEqual(chunks[:-1], ["final"])
        self.assertEqual(chunks[-1].content, "final")
        self.assertEqual(chunks[-1].finish_reason, "stop")
        self.assertEqual(chunks[-1].usage.prompt_tokens, 11)

    def test_usage_tail_and_duplicate(self):
        chunks = self.collect(frame("A", tokens=1), frame("B", "stop", 9),
                              frame(empty=True, tokens=10), frame(empty=True, tokens=10))
        self.assertEqual(chunks[-1].content, "AB")
        self.assertEqual(chunks[-1].usage.prompt_tokens, 10)
        self.assertEqual(self.api._prompt_tokens, 10)
        self.assertEqual(self.api._total_cost, 0.25)

    def test_length(self):
        message = self.collect(frame("保留", "length", 6, [tool()]))[-1]
        self.assertEqual(message.finish_reason, "length")
        self.assertFalse(message.tool_calls)

    async def run_stream(self, source):
        self.create.return_value = source
        return await self.conv._run_one_iteration()

    async def test_missing_reason_or_truncation_blocks_entire_group(self):
        for reason in ("length", "content_filter", None, "function_call", "stop"):
            with self.subTest(reason=reason):
                self.assertFalse(await self.run_stream(iter([frame("前文", reason, 7, [tool(), tool("{", "b", 1)])])))
        self.conv._handle_tool_calls.assert_not_awaited()
        self.assertEqual(self.create.call_count, 5)
        self.assertEqual(self.conv._history_manager.update_token_usage.call_count, 5)

    async def test_explicit_tool_end(self):
        self.assertTrue(await self.run_stream(iter([frame(reason="tool_calls", tokens=7, calls=[tool()])])))
        self.conv._handle_tool_calls.assert_awaited_once()
        self.conv._history_manager.update_token_usage.assert_called_once()
        self.assertEqual(self.api._total_cost, 0.25)

    async def test_broken_stream(self):
        self.assertFalse(await self.run_stream(broken()))
        self.create.assert_called_once()
        self.assertEqual(self.api._total_cost, 0.25)
        self.conv._handle_tool_calls.assert_not_awaited()
        self.conv._ui_manager.stop_stream_display.assert_called_once_with(show_done=False)

    async def test_no_replay_on_http_or_transport_failure(self):
        for error in (rejection(401), rejection(400, "tools"), rejection(429), rejection(500),
                      httpx.ReadTimeout("offline"), TypeError("local")):
            with self.subTest(error=error):
                self.create.reset_mock()
                self.create.side_effect = error
                self.assertFalse(await self.conv._run_one_iteration())
                self.create.assert_called_once()
                self.api.client.with_options.assert_not_called()

    async def test_unsupported_stream_only(self):
        self.create.side_effect = rejection(400, "stream")
        fallback = self.api.client.with_options.return_value.chat.completions.create
        fallback.return_value = NS(choices=[NS(message=NS(content="ok", tool_calls=None), finish_reason="stop")],
                                   usage=frame(tokens=10).usage)
        self.assertFalse(await self.conv._run_one_iteration())
        self.create.assert_called_once()
        self.api.client.with_options.assert_called_once_with(max_retries=0)
        fallback.assert_called_once()
        self.assertFalse(fallback.call_args.kwargs["stream"])
        self.assertNotIn("stream_options", fallback.call_args.kwargs)
        self.conv._history_manager.update_token_usage.assert_called_once()
        self.assertEqual(self.api._total_cost, 0.25)

    async def test_truncated_valid_json_and_incomplete_batch(self):
        cases = [
            ("length", [tool()]),
            ("tool_calls", [tool(), tool("{", "bad", 1)]),
            ("tool_calls", [tool(), tool("{}", None, 1)]),
            ("tool_calls", [tool(), tool("{}", "a", 1)]),
        ]
        for reason, calls in cases:
            self.assertFalse(await self.run_stream(iter([frame(reason=reason, calls=calls)])))
        self.conv._handle_tool_calls.assert_not_awaited()
        self.assertEqual(self.create.call_count, len(cases))

    async def test_split_arguments_and_final_usage(self):
        start = tool('{"path":')
        end = tool('"demo.py"}')
        end["id"] = None
        end["function"]["name"] = None
        final = self.collect(frame(calls=[start]), frame("完成", "tool_calls", 8, [end]))[-1]
        self.assertEqual(final.tool_calls[0].function.arguments, '{"path":"demo.py"}')
        self.assertEqual(final.content, "完成")
        self.assertEqual(final.finish_reason, "tool_calls")
        self.assertEqual(self.api._prompt_tokens, 8)

    async def test_local_display_failure_and_partial_history(self):
        self.conv._context = AgentContext()
        self.conv._ui_manager.print_streaming_content.side_effect = ValueError("renderer")
        self.assertFalse(await self.run_stream(iter([frame("已收到", "stop")])))
        self.create.assert_called_once()
        self.api.client.with_options.assert_not_called()
        self.conv._handle_tool_calls.assert_not_awaited()

    async def test_partial_text_marked(self):
        self.conv._context = AgentContext()
        self.assertFalse(await self.run_stream(iter([frame("保留文字", "length", 8, [tool()])])))
        saved = self.conv.add_message.call_args.args[0]
        self.assertIn("保留文字", saved["content"])
        self.assertIn("长度", saved["content"])
        self.assertFalse(saved.get("tool_calls"))
        self.conv._handle_tool_calls.assert_not_awaited()

    def test_close_after_usage(self):
        stream = Mock()
        stream.__iter__ = Mock(return_value=iter([frame("收到", tokens=5), frame("另一段", "stop", 9)]))
        self.create.return_value = stream
        it = self.api.get_completion_stream({})
        self.assertEqual(next(it), "收到")
        it.close()
        stream.close.assert_called_once()
        self.assertEqual(self.api._prompt_tokens, 5)

    async def test_fallback_length_and_failure(self):
        self.create.side_effect = rejection(422, "stream_options")
        fallback = self.api.client.with_options.return_value.chat.completions.create
        choice = NS(message=NS(content="截断", tool_calls=[NS()]), finish_reason="length")
        fallback.side_effect = [NS(choices=[choice], usage=frame(tokens=3).usage), httpx.ReadError("offline")]
        for _ in range(2):
            self.assertFalse(await self.conv._run_one_iteration())
        self.assertEqual(fallback.call_count, 2)
        self.conv._handle_tool_calls.assert_not_awaited()
        self.conv._history_manager.update_token_usage.assert_called_once()

    async def test_real_sdk_retry_limit_with_mock_transport(self):
        attempts = []

        def handler(request):
            attempts.append(request)
            return httpx.Response(503, json={"error": {"message": "offline"}})

        config = {"OPENAI_API_KEY": "offline", "OPENAI_MODEL": "local",
                  "OPENAI_BASE_URL": "https://example.invalid/v1"}
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            with patch.dict(os.environ, config), patch.object(APIClient, "_build_http_client", return_value=http):
                self.api.__init__()
                with patch("time.sleep"):
                    self.assertFalse(await self.conv._run_one_iteration())
        self.assertEqual(len(attempts), 2)

    async def test_failure_after_tool_finish_before_usage(self):
        def fail_at_tail():
            yield frame(reason="tool_calls", calls=[tool()])
            raise httpx.RemoteProtocolError("missing tail")

        self.assertFalse(await self.run_stream(fail_at_tail()))
        self.create.assert_called_once()
        self.api.client.with_options.assert_not_called()
        self.conv._handle_tool_calls.assert_not_awaited()
        self.conv.add_message.assert_not_called()

    async def test_empty_stream_and_empty_usage_tail(self):
        for stream in (iter([]), iter([frame(empty=True, tokens=4)])):
            self.assertFalse(await self.run_stream(stream))
        self.assertEqual(self.create.call_count, 2)
        self.conv._handle_tool_calls.assert_not_awaited()
        self.assertEqual(self.api._prompt_tokens, 4)
        self.api.client.with_options.assert_not_called()

    async def test_stream_rejected_during_read_is_not_open_failure(self):
        def reject_late():
            yield frame("已经开始")
            raise rejection(400, "stream")
        self.assertFalse(await self.run_stream(reject_late()))
        self.create.assert_called_once()
        self.api.client.with_options.assert_not_called()

    async def test_summary_truncated(self):
        message = NS(content="一半", tool_calls=None)
        self.create.return_value = NS(choices=[NS(message=message, finish_reason="length")],
                                      usage=frame(tokens=13).usage)
        with self.assertRaisesRegex(ValueError, "length"):
            self.api.get_completion({"messages": []}, "offline-summary")
        self.assertEqual(self.api._prompt_tokens, 13)
        self.assertEqual(self.api._total_cost, 0.25)

    async def test_interrupted_after_partial_text(self):
        def interrupt(iterator, esc):
            yield next(iterator)
            raise StreamInterrupted()

        self.create.return_value = iter([frame("前半段", tokens=12), frame("其余", "stop", 14)])
        with patch("core.conversation.iter_stream_with_esc", interrupt):
            self.assertFalse(await self.conv._run_one_iteration())
        self.assertTrue(self.conv.context.interrupted)
        self.create.assert_called_once()
        self.conv._handle_tool_calls.assert_not_awaited()
        self.api.client.with_options.assert_not_called()

    def test_interleaved_tool_ids_and_index_gap(self):
        calls = [tool("{}", "b", 1), tool("{}", "a", 0)]
        final = self.collect(frame(reason="tool_calls", calls=calls))[-1]
        self.assertEqual([call.id for call in final.tool_calls], ["a", "b"])
        sparse = self.collect(frame(reason="tool_calls", calls=[tool(index=1000000)]))[-1]
        self.assertEqual(sparse.completion_status, "incomplete_tool_calls")
        self.assertIsNone(sparse.tool_calls)

    async def test_cache_usage_is_one_snapshot(self):
        first = frame("正文", tokens=6)
        last = frame("结束", "stop", 20)
        last.usage.prompt_tokens_details = NS(cached_tokens=8)
        self.assertFalse(await self.run_stream(iter([first, last])))
        self.assertEqual(self.api._cached_tokens, 8)
        self.assertEqual(self.api._prompt_tokens, 20)
        self.conv._history_manager.update_token_usage.assert_called_once_with(last.usage)
        self.assertEqual(self.conv.add_message.call_args.args[0]["content"], "正文结束")

    async def test_real_sdk_mixed_status_budget(self):
        sends = []

        def handler(request):
            sends.append(json.loads(request.content)["stream"])
            if len(sends) == 2:
                return httpx.Response(400, json={"error": {"param": "stream_options",
                                                           "code": "unsupported_parameter",
                                                           "message": "unsupported"}})
            return httpx.Response(503, json={"error": {"message": "offline"}})

        config = {"OPENAI_API_KEY": "offline", "OPENAI_MODEL": "local",
                  "OPENAI_BASE_URL": "https://example.invalid/v1"}
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            with patch.dict(os.environ, config), patch.object(APIClient, "_build_http_client", return_value=http):
                self.api.__init__()
                with patch("time.sleep"):
                    self.assertFalse(await self.conv._run_one_iteration())
        self.assertEqual(sends, [True, True, False])
        self.conv._handle_tool_calls.assert_not_awaited()

    async def test_escape(self):
        with patch("core.conversation.iter_stream_with_esc", side_effect=StreamInterrupted):
            self.assertFalse(await self.conv._run_one_iteration())
        self.assertTrue(self.conv.context.interrupted)
        self.create.assert_not_called()
        self.conv._handle_tool_calls.assert_not_awaited()


if __name__ == "__main__":
    unittest.main(verbosity=2)
