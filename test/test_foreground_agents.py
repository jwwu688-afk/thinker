"""前台只读子任务。走生产派发、消息预算、SDK 流解析、工具执行和历史写回。"""
import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from core.agent_context import AgentContext, current_context
from core.api_client import APIClient
from core.conversation import Conversation
from core.foreground import collect_tasks, eligible
from core.history.history_manager import HistoryManager, message_text
from core.hooks import HookRunner
from core.task_scheduler import TaskScheduler
from tools.file_tools import FileRead, FileGlob, FileGrep
from tools.subagent.builtin_agents import EXPLORE, PLAN, CODE_REVIEWER
from tools.task import Task
from tools.tool_manager import ToolManager, ToolRegistration
from tools.tool_result import ToolFailure
from test_stream_response import frame


def call(key, name="task", **args):
    if name == "task":
        args = {"description":key, "prompt":"查阅 " + key, "subagent_type":"explore", **args}
    return NS(id=key, function=NS(name=name, arguments=json.dumps(args, ensure_ascii=False)))


def parsed(calls):
    return [ToolManager.parse_arguments(c.function.arguments) for c in calls]


def final(text):
    return iter([frame(text, "stop", tokens=11)])


class ForegroundTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        env = patch.dict(os.environ, {"THINKER_TASK_CONCURRENCY":"2"})
        env.start()
        self.addCleanup(env.stop)
        self.addAsyncCleanup(self.cleanup_jobs)
        self.loop = asyncio.get_running_loop()
        self.thread = threading.get_ident()
        self.conv = conv = object.__new__(Conversation)
        conv._context = AgentContext()
        conv._mode = "plan"
        conv._session = None
        conv._esc = None
        conv._hooks = HookRunner(settings_path=str(Path(self.home.name) / "empty.json"))
        conv._history_manager = history = object.__new__(HistoryManager)
        history.__init__()
        history.messages_history = [[]]
        history.history_token_usage = []
        history.start_new_chat()
        history.add_message({"role": "user", "content": "主会话专属"})
        conv._ui_manager = Mock()
        conv._ui_manager.wait_for_user_approval = AsyncMock(return_value=(True, ""))
        conv._api_client = api = object.__new__(APIClient)
        api.model = "gpt-4o"
        api.prompt_cache_enabled = False
        api.summary_model = "gpt-4o-mini"
        api._total_cost = api._prompt_tokens = api._cached_tokens = 0
        api.client = Mock()
        self.open = api.client.chat.completions.create
        conv._tool_manager = tm = object.__new__(ToolManager)
        tm.register_mcp_task = None
        tm.tools = {}
        for tool in (Task(), FileRead(), FileGlob(), FileGrep()):
            name = tool.get_tool_name()
            tm.tools[name] = ToolRegistration(name, tool)
        self.records = []
        conv.add_message = self.records.append
        self.reminder = patch("core.conversation.get_reminder", return_value="末条")
        self.reminder.start()
        self.addCleanup(self.reminder.stop)

    async def cleanup_jobs(self):
        scheduler = getattr(self.conv, "_foreground_scheduler", None)
        if scheduler:
            await asyncio.wait_for(scheduler.drain(), 5)
            self.assertEqual(scheduler.occupancy.running, 0)
            self.assertEqual(scheduler.occupancy.requests, 0)
            self.assertEqual(scheduler.occupancy.blocking_io, 0)

    async def dispatch(self, *calls):
        return await asyncio.wait_for(self.conv._handle_tool_calls(list(calls)), 8)

    def assert_receipts(self, keys):
        self.assertEqual([m["tool_call_id"] for m in self.records], keys)
        self.assertEqual([len(m["content"]) for m in self.records], [1] * (len(keys)-1) + [2])

    async def test_reverse_completion(self):
        entered = {key: asyncio.Event() for key in ("A", "B")}
        release = threading.Event()
        self.addCleanup(release.set)
        second_finished = asyncio.Event()
        captured = {}
        seen = []

        def response(**request):
            key = message_text(request["messages"][-1])[-1]
            captured[key] = (request, current_context())
            self.loop.call_soon_threadsafe(entered[key].set)
            if key == "A":
                if not release.wait(5):
                    raise RuntimeError("A 等待超时")
            else:
                self.loop.call_soon_threadsafe(second_finished.set)
            return final("结果-" + key)

        def event(text, *args, **kwargs):
            self.assertEqual(threading.get_ident(), self.thread)
            seen.append(text)
            if "调用 B]" in text and "success" in text:
                release.set()

        self.conv._ui_manager.print_info.side_effect = event
        self.open.side_effect = response
        batch = asyncio.create_task(self.dispatch(call("A"), call("B", subagent_type="plan")))
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered.values())), 3)
        await asyncio.wait_for(second_finished.wait(), 3)
        outputs = await batch
        self.assertEqual([result.status for result in outputs], ["success", "success"], outputs)
        self.assert_receipts(["A", "B"])
        self.assertIn("结果-A", message_text(self.records[0]))
        self.assertIn("结果-B", message_text(self.records[1]))
        self.assertIsNot(captured["A"][1], captured["B"][1])
        self.assertTrue(any("会话" in line and "任务" in line and "调用 B" in line for line in seen))
        self.assertEqual(self.open.call_count, 2)
        self.assertEqual(self.conv._api_client._prompt_tokens, 22)
        self.assertEqual(self.conv._history_manager.messages_history, [[], [{"role":"user","content":"主会话专属"}]])
        for key, (request, ctx) in captured.items():
            self.assertTrue(ctx.is_subagent)
            self.assertNotIn("主会话专属", str(request["messages"]))
            self.assertEqual({t["function"]["name"] for t in request["tools"]},
                             {"file_read", "file_glob", "file_grep"})
            self.assertEqual(request["model"], ctx.model)
        self.assertFalse(self.conv.is_subagent)
        self.conv._ui_manager.start_stream_display.assert_not_called()


    async def test_read_context_isolation_real_builtin(self):
        path = Path(self.home.name) / "source.txt"
        path.write_text("真实的临时文件", encoding="utf-8")
        contexts = {}
        requests = []
        def response(**request):
            agent = current_context().agent.name
            contexts[agent] = current_context()
            requests.append(request)
            if len(request["messages"]) == 2:
                if agent == EXPLORE.name:
                    data = dict(index=0, id="nested-read", type="function",
                                function={"name": "file_read", "arguments": json.dumps({"path": str(path)})})
                    return iter([frame(reason="tool_calls", calls=[data], tokens=15)])
                return final("独立规划")
            self.assertIn("真实的临时文件", message_text(request["messages"][-1]))
            return final("读取成功")

        self.open.side_effect = response
        parent = self.conv.context
        parent.todos.append("主任务")
        with patch("tools.file_tools.WORKSPACE_ROOT", Path(self.home.name)):
            results = await self.dispatch(call("A"), call("B", subagent_type=PLAN.name))
        self.assertEqual([v.status for v in results], ["success", "success"], results)
        self.assertEqual(len(requests), 3)
        self.assertIn("读取成功", results[0])
        self.assertEqual(len(contexts[EXPLORE.name].read_files), 1)
        self.assertEqual(contexts[PLAN.name].read_files, {})
        self.assertEqual(parent.read_files, {})
        self.assertEqual(parent.todos, ["主任务"])
        self.assertEqual(contexts[EXPLORE.name].todos, [])
        self.assertNotIn("nested-read", str(self.records))
        self.assert_receipts(["A", "B"])

    async def test_forged_child_calls_and_recursive_task_denied(self):
        def response(**request):
            if len(request["messages"]) == 2:
                calls = [dict(index=index, id=str(index), type="function",
                              function={"name": name, "arguments": "{}"})
                         for index, name in enumerate(("task", "file_write", "shell", "mcp__s__file_read"))]
                return iter([frame(reason="tool_calls", calls=calls)])
            replies = [m for m in request["messages"] if m["role"] == "tool"]
            self.assertEqual(len(replies), 4)
            self.assertTrue(all("禁止" in message_text(m) for m in replies))
            return final("拦截成功")

        self.open.side_effect = response
        results = await self.dispatch(call("a"), call("b"))
        self.assertTrue(all("拦截成功" in r for r in results), results)
        self.assertEqual(len(self.records), 2)
        self.assertEqual(self.open.call_count, 4)

    async def test_barriers(self):
        candidates = [call("a"), call("b")]
        self.assertEqual(len(collect_tasks(self.conv, candidates, parsed(candidates), 0)), 2)
        for item in (call("full", subagent_type="general-purpose"), call("write", "file_write"),
                     call("ask", need_user_approve=True), call("task-1", subagent_type="unknown"),
                     call("pending", depends_on="a"), call("dependent", prompt="根据上一个任务的输出查根因"),
                     call("shell", "cmd_runner"), call("mcp", "mcp__a__file_read"), call("tool", "file_read")):
            with self.subTest(item=item.id):
                mixed = [candidates[0], item, candidates[1]]
                self.assertEqual(collect_tasks(self.conv, mixed, parsed(mixed), 0), [])
        candidates[1].function.arguments = "{"
        self.assertEqual(collect_tasks(self.conv, candidates, parsed(candidates), 0), [])

    async def test_forged_registration_is_serial(self):
        pair = [call("a"), call("b")]
        table = self.conv._tool_manager.tools
        for name in ("task", "file_read", "file_glob", "file_grep"):
            original = table[name]
            for fake in (ToolRegistration(name, original.tool, "outside", name), ToolRegistration(name, Mock())):
                with patch.dict(table, {name: fake}):
                    self.assertEqual(collect_tasks(self.conv, pair, parsed(pair), 0), [])
        from dataclasses import replace
        for allowed in (None, ("file_write",), ("file_read",)):
            custom = replace(EXPLORE, tools=allowed)
            with patch.object(table["task"].tool._subagent_manager, "get_spec", return_value=custom):
                self.assertEqual(collect_tasks(self.conv, pair, parsed(pair), 0), [])
        with patch.object(self.conv._hooks, "specs_for", return_value=["hook"]):
            self.assertEqual(collect_tasks(self.conv, pair, parsed(pair), 0), [])

    async def test_write_barrier(self):
        closed = threading.Event()
        order = []
        def response(**request):
            label = message_text(request["messages"][-1])[-1]
            if label in "CD":
                self.assertTrue(closed.is_set())
            order.append(label)
            return final(label)

        def write(**args):
            self.assertEqual(set(order), {"A", "B"})
            order.append("write")
            closed.set()
            return "ok"

        from tools.file_tools import FileWrite
        self.conv._mode = "auto"
        self.open.side_effect = response
        writer = FileWrite()
        writer.act = AsyncMock(side_effect=write)
        self.conv._tool_manager.tools["file_write"] = ToolRegistration("file_write", writer)
        with patch("core.conversation.partial_read_for", return_value=None):
            results = await self.dispatch(call("A"), call("B"), call("write", "file_write", path="test"),
                                          call("C"), call("D"))
        self.assertEqual([r.status for r in results], ["success"] * 5, results)
        self.assertEqual(order[2], "write")
        self.assertEqual(set(order[3:]), {"C","D"})
        writer.act.assert_awaited_once()
        self.assert_receipts(["A","B","write","C","D"])

    async def test_default_approval_serial(self):
        self.conv._mode = "default"
        self.conv._ui_manager.wait_for_user_approval.side_effect = [(False,"拒绝 A"),(True,"")]
        action = AsyncMock(return_value="批准 B")
        with patch.object(self.conv._tool_manager.tools["task"].tool, "act", action):
            results = await self.dispatch(call("A"), call("B"))
        self.assertEqual([r.status for r in results], ["denied","success"])
        self.assertEqual(self.conv._ui_manager.wait_for_user_approval.await_count, 2)
        self.assertEqual(action.await_args.kwargs["description"], "B")
        self.open.assert_not_called()
        self.assert_receipts(["A", "B"])

    async def test_queued_task_rechecks_mode(self):
        self.conv._foreground_scheduler = TaskScheduler(concurrency=1)
        entered = asyncio.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        def response(**request):
            self.loop.call_soon_threadsafe(entered.set)
            self.assertTrue(release.wait(5))
            return final("first")

        self.open.side_effect = response
        batch = asyncio.create_task(self.dispatch(call("A"), call("B")))
        await asyncio.wait_for(entered.wait(), 4)
        self.conv._mode = "default"
        release.set()
        results = await batch
        self.assertEqual([r.status for r in results], ["success", "denied"], results)
        self.open.assert_called_once()
        self.assert_receipts(["A", "B"])

    async def test_esc_and_late_stream(self):
        old_ready = asyncio.Event()
        first_finished = asyncio.Event()
        release = threading.Event()
        closed = asyncio.Event()
        self.addCleanup(release.set)
        owner = self
        class Stream:
            def __iter__(self):
                owner.loop.call_soon_threadsafe(old_ready.set)
                release.wait(5)
                yield frame("过时结果", "stop", 99)

            def close(self):
                owner.loop.call_soon_threadsafe(closed.set)

        def event(text, *args, **kwargs):
            if "调用 A]" in text and "success" in text:
                first_finished.set()

        def response(**request):
            return final("保留-A") if message_text(request["messages"][-1]).endswith("A") else Stream()

        self.conv._ui_manager.print_info.side_effect = event
        self.open.side_effect = response
        self.conv._esc = esc = Mock(triggered=False)
        self.conv._foreground_scheduler = TaskScheduler(concurrency=2)
        batch = asyncio.create_task(self.dispatch(call("A"),call("B"),call("barrier","file_write"),
                                                  call("D"),call("E")))
        await asyncio.wait_for(asyncio.gather(old_ready.wait(), first_finished.wait()), 4)
        esc.triggered = True
        results = await batch
        self.assertEqual([r.status for r in results], ["success"]+["cancelled"]*4, results)
        self.assert_receipts(["A","B","barrier","D","E"])
        await asyncio.wait_for(closed.wait(), 4)
        self.assertEqual(self.conv._foreground_scheduler.occupancy.draining, 1)
        self.assertIn("保留-A",message_text(self.records[0]))
        self.assertEqual(self.open.call_count,2)
        esc.start.assert_called_once()
        esc.stop.assert_called_once()
        release.set()
        await asyncio.wait_for(self.conv._foreground_scheduler.drain(), 4)
        self.assertNotIn("过时结果",str(self.records))
        self.assertFalse(self.conv.is_subagent)

    async def test_one_fails_others_survive(self):
        def response(**request):
            if message_text(request["messages"][-1]).endswith("A"):
                raise RuntimeError("offline")
            return final("ok")
        self.open.side_effect = response
        results = await self.dispatch(call("A"),call("B",subagent_type=CODE_REVIEWER.name))
        self.assertEqual([r.status for r in results],["failed","success"],results)
        self.assert_receipts(["A","B"])
        self.assertEqual(self.open.call_count,2)

    async def test_one_and_two_model_baseline(self):
        """固定输入、同一模型替身。延迟只模拟响应时间，重叠另用事件证明。"""
        for width in (1, 2):
            tracker = self.conv._foreground_scheduler = TaskScheduler(concurrency=width, request_limit=2)
            self.open.reset_mock()
            self.records.clear()
            live = 0
            peak = 0
            lock = threading.Lock()

            def response(**request):
                nonlocal live, peak
                done = threading.Event()
                with lock:
                    live += 1
                    peak = max(peak, live)
                # 每个假模型等待同样时间。以入口在途计数判断重叠。
                self.loop.call_soon_threadsafe(self.loop.call_later, 0.12, done.set)
                self.assertTrue(done.wait(6))
                with lock:
                    live -= 1
                return final(message_text(request["messages"][-1]))

            self.open.side_effect = response
            start = time.perf_counter()
            results = await self.dispatch(*(call(str(n)) for n in range(4)))
            elapsed = time.perf_counter() - start
            failures = sum(r.status != "success" for r in results)
            print(f"并发={width} 峰值={peak} 耗时={elapsed:.3f}s 请求={self.open.call_count} 失败={failures}")
            self.assertEqual((peak, self.open.call_count, failures), (width, 4, 0), results)
            self.assert_receipts(["0","1","2","3"])
            await tracker.drain()

    async def test_child_approval_on_main(self):
        file = Path(self.home.name) / "demo.txt"
        file.write_text("permission",encoding="utf-8")
        self.conv._mode = "default"
        pair = [call("one"), call("two")]
        self.assertEqual(collect_tasks(self.conv, pair, parsed(pair), 0), [])
        self.conv._mode = "plan"
        main_task = asyncio.current_task()
        prompt_tasks = []
        seen = []
        def response(**request):
            if len(request["messages"]) == 2:
                args = {"path":str(file),"need_user_approve":True}
                item = dict(index=0, id="check", type="function",
                            function={"name":"file_read","arguments":json.dumps(args)})
                return iter([frame(reason="tool_calls", calls=[item])])
            seen.append(message_text(request["messages"][-1]))
            return final("已处理")

        async def ask(**kwargs):
            prompt_tasks.append(asyncio.current_task())
            self.assertEqual(threading.get_ident(), self.thread)
            return False,"暂不授权"

        self.open.side_effect = response
        self.conv._ui_manager.wait_for_user_approval.side_effect = ask
        self.conv._esc = Mock(triggered=False)
        with patch("tools.file_tools.WORKSPACE_ROOT",Path(self.home.name)), patch.object(FileRead,"act",AsyncMock()) as read:
            results = await asyncio.wait_for(self.conv._handle_tool_calls(pair),5)
        self.assertEqual([r.status for r in results], ["success", "success"],results)
        self.assertEqual(prompt_tasks,[main_task,main_task])
        self.assertTrue(all("暂不授权" in r for r in seen))
        read.assert_not_awaited()
        self.assertEqual(self.conv._esc.start.call_count,3)
        self.assertEqual(self.conv._esc.stop.call_count,3)

    async def test_distinct_models_windows_usage_and_parent(self):
        from core.model_window import resolve_window_size
        from core.foreground import _AGENTS
        from dataclasses import replace
        # 用两个受信的测试内置定义模拟不同的模型覆盖，单独测试过自定义注册拒绝。
        models = {EXPLORE.name:"gpt-4o", PLAN.name:"deepseek-chat"}
        specs = {spec.name:replace(spec, model=models[spec.name]) for spec in (EXPLORE,PLAN)}
        agent_manager = self.conv._tool_manager.tools["task"].tool._subagent_manager
        histories = {}
        parent_history = self.conv._history_manager
        parent_history._window_auto = True
        parent_history._model_max_tokens = 4321
        parent_page = parent_history.messages_history[-1]
        parent_usage = parent_history.history_token_usage[-1]
        original = parent_history.fork_task

        def fork(model, events):
            result = original(model, events)
            histories[model] = result
            return result

        def response(**request):
            model = request["model"]
            self.assertEqual(model, models[current_context().agent.name])
            return iter([frame("ok","stop",tokens=12 if model=="gpt-4o" else 25)])

        self.open.side_effect = response
        with patch.dict(_AGENTS,specs),patch.object(agent_manager,"get_spec",side_effect=specs.__getitem__), \
                patch.object(parent_history,"fork_task",side_effect=fork):
            results=await self.dispatch(call("A"),call("B",subagent_type=PLAN.name))
        self.assertEqual([r.status for r in results],["success","success"],results)
        self.assertIs(parent_history.messages_history[-1],parent_page)
        self.assertIs(parent_history.history_token_usage[-1],parent_usage)
        self.assertEqual(parent_history.model_window,4321)
        self.assertEqual(len(histories),2)
        for model, manager in histories.items():
            self.assertEqual(manager.model_window,resolve_window_size(model))
            self.assertEqual(manager.history_token_usage[-1].input_tokens,12 if model=="gpt-4o" else 25)
            self.assertIsNone(manager._compaction_writer)
            self.assertEqual(len(manager.messages_history[-1]),3)
            self.assertIsNot(manager.history_token_usage,parent_history.history_token_usage)
        self.assertEqual(self.conv._api_client.model,"gpt-4o")
        self.assertEqual(self.conv._api_client._prompt_tokens,37)

    async def test_outer_cancel_writes_receipts_once(self):
        entered = asyncio.Event()
        gate = threading.Event()
        self.addCleanup(gate.set)
        def slow(**request):
            self.loop.call_soon_threadsafe(entered.set)
            gate.wait(5)
            return final("迟到")
        self.open.side_effect = slow
        root = asyncio.create_task(self.dispatch(call("A"),call("B"),call("C","file_edit")))
        await asyncio.wait_for(entered.wait(),4)
        root.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await root
        self.assert_receipts(["A","B","C"])
        gate.set()
        await asyncio.wait_for(self.conv._foreground_scheduler.drain(),5)
        self.assertEqual(len(self.records),3)
        self.assertNotIn("迟到",str(self.records))

    async def test_real_reviewer_and_plan_are_eligible(self):
        pair = [call("x",subagent_type=PLAN.name),call("y",subagent_type=CODE_REVIEWER.name)]
        self.assertEqual(len(collect_tasks(self.conv,pair,parsed(pair),0)),2)
        self.conv._mode = "auto"
        self.assertEqual(len(collect_tasks(self.conv,pair,parsed(pair),0)),2)
        bad = call("z",prompt="根据前一个任务的结论继续")
        self.assertFalse(eligible(self.conv,bad,parsed([bad])[0]))
        self.conv._context=AgentContext.child(EXPLORE)
        self.assertFalse(collect_tasks(self.conv,pair,parsed(pair),0))

    async def test_queued_reader_replacement_blocks_execution(self):
        self.conv._foreground_scheduler = TaskScheduler(concurrency=1)
        entered = asyncio.Event()
        gate = threading.Event()
        self.addCleanup(gate.set)

        def model(**request):
            self.loop.call_soon_threadsafe(entered.set)
            gate.wait(5)
            return final("ok")

        self.open.side_effect = model
        pending = asyncio.create_task(self.dispatch(call("A"),call("B")))
        await asyncio.wait_for(entered.wait(),4)
        table = self.conv._tool_manager.tools
        fake = Mock()
        table["file_read"] = ToolRegistration("file_read",fake, "external","file_read")
        gate.set()
        results = await pending
        self.assertEqual([r.status for r in results],["success","denied"],results)
        self.open.assert_called_once()
        fake.act.assert_not_called()
        self.assert_receipts(["A","B"])

    async def test_timeout_late_result_is_discarded(self):
        from core.task_scheduler import TaskLimits
        gate = threading.Event()
        self.addCleanup(gate.set)
        entered = asyncio.Event()
        def response(**request):
            if message_text(request["messages"][-1]).endswith("A"):
                self.loop.call_soon_threadsafe(entered.set)
                gate.wait(5)
                return final("迟到正文")
            return final("成功样本")
        self.open.side_effect=response
        self.conv._foreground_scheduler = scheduler = TaskScheduler()
        submit=scheduler.submit
        def limited(session,key,body,**kwargs):
            if kwargs["tool_call_id"]=="A":
                kwargs["limits"]=TaskLimits(timeout=0.5)
            return submit(session,key,body,**kwargs)
        with patch.object(scheduler,"submit",side_effect=limited):
            pending=asyncio.create_task(self.dispatch(call("A"),call("B")))
            await asyncio.wait_for(entered.wait(),4)
            results=await pending
        self.assertEqual([r.status for r in results],["failed","success"],results)
        self.assertIn("超时",results[0])
        self.assertEqual(scheduler.occupancy.draining,1)
        gate.set()
        await asyncio.wait_for(scheduler.drain(),4)
        self.assert_receipts(["A","B"])
        self.assertNotIn("迟到正文",str(self.records))

if __name__ == "__main__":
    unittest.main(verbosity=2)
