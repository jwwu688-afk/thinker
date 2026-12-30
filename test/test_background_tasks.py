"""第 48 轮：阻塞实际子会话使用的离线响应，检查主动查询及会话边界。"""
import asyncio
import json
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import test_foreground_agents as fg
from core.background import control, lookup
from core.commands import handle_command
from core.session import SessionStore
from core.task_scheduler import TaskScheduler
from tools.task import TaskResult


class BackgroundTests(unittest.IsolatedAsyncioTestCase):
    cleanup_jobs = fg.ForegroundTests.cleanup_jobs
    dispatch = fg.ForegroundTests.dispatch

    async def asyncSetUp(self):
        await fg.ForegroundTests.asyncSetUp(self)
        self.conv._tool_manager._register_tool("task_result", TaskResult())
        self.jobs = self.conv.context.background_tasks

    async def launch(self, key="A", **args):
        result, = await self.dispatch(fg.call(key, background=True, **args))
        self.assertEqual(result.status, "success", result)
        task_id = list(self.jobs)[-1]
        self.assertIn(task_id, result)
        return task_id

    async def fetch(self, key):
        result, = await self.dispatch(fg.call("read", "task_result", task_id=key))
        return result

    def block(self):
        entered = asyncio.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def response(**request):
            if fg.message_text(request["messages"][-1]).endswith("A"):
                self.loop.call_soon_threadsafe(entered.set)
                if not release.wait(5):
                    raise TimeoutError("子请求等待超时")
                return fg.final("迟到的 A")
            return fg.final("独立的 B")

        self.open.side_effect = response
        return entered, release

    async def test_continue_then_collect(self):
        entered, release = self.block()
        key = await self.launch()
        await asyncio.wait_for(entered.wait(), 2)
        self.assertIn("running", await self.fetch(key))
        await handle_command("/tasks", self.conv)
        self.assertIn(key, self.conv._ui_manager.print_info.call_args.args[0])
        await self.dispatch(fg.call("next", "file_glob", pattern="*.py", path=self.home.name))
        self.assertEqual([m["tool_call_id"] for m in self.records], ["A", "read", "next"])
        release.set()
        handle = self.jobs[key].handle
        await handle.wait()
        self.assertEqual(len(self.records), 3)
        before = handle.record.spent
        first = await self.fetch(key)
        second = await self.fetch(key)
        self.assertIn("迟到的 A", first)
        self.assertEqual(first, second)
        self.assertEqual(self.open.call_count, 1)
        self.assertEqual(before, handle.record.spent)
        self.assertEqual(len(self.records), 5)

    async def test_main_stream_is_live(self):
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def stream():
            started.set()
            if not release.wait(3):
                raise TimeoutError("主请求等待期间后台没有继续")
            yield "主消息"

        def response(**request):
            if not started.wait(3):
                raise TimeoutError("主请求未开始")
            return fg.final("后台已完成")

        self.open.side_effect = response
        async def main():
            return [chunk async for chunk in self.conv._live_chunks(stream(), None)]

        self.conv._foreground_scheduler = TaskScheduler()
        key = await self.launch()
        async def release_when_done():
            await self.jobs[key].handle.wait()
            release.set()
        waiter = asyncio.create_task(release_when_done())
        # 提交回执刚交付，允许主请求与子请求交错运行。
        chunks = await asyncio.wait_for(main(), 4)
        await waiter
        self.assertIn("后台已完成", await lookup(self.conv.context, key))
        self.assertEqual(chunks, ["主消息"])
        self.assertEqual(len(self.records), 1)

    async def test_cancel_one(self):
        entered, release = self.block()
        a = await self.launch()
        await asyncio.wait_for(entered.wait(), 2)
        b = await self.launch("B")
        self.assertIn("cancelled", await control(self.conv.context, "cancel " + a))
        await asyncio.wait_for(self.jobs[b].handle.wait(), 2)
        self.assertIn("独立的 B", await control(self.conv.context, "show " + b))
        release.set()
        await self.cleanup_jobs()
        self.assertNotIn("迟到的 A", await self.fetch(a))
        self.assertIn("cancelled", await self.fetch(a))

    async def test_shutdown_cancels_and_drains(self):
        entered, release = self.block()
        key = await self.launch()
        await asyncio.wait_for(entered.wait(), 2)
        handle = self.jobs[key].handle
        self.conv._run_session_end_hooks = AsyncMock()
        self.conv._tool_manager.shutdown = AsyncMock()
        closing = asyncio.create_task(self.conv.shutdown())
        try:
            record = await asyncio.wait_for(handle.wait(), 2)
            self.assertEqual(record.status.value, "cancelled")
            self.assertFalse(self.jobs)
            self.assertFalse(closing.done())
        finally:
            release.set()
            await asyncio.wait_for(closing, 3)
        self.conv._tool_manager.shutdown.assert_awaited_once()
        self.assertEqual(self.conv._foreground_scheduler.occupancy.requests, 0)

    async def test_budget_failure_is_stable(self):
        self.conv._foreground_scheduler = scheduler = TaskScheduler(session_budget=1)
        self.open.side_effect = lambda **kw: fg.final("only")
        key = await self.launch()
        await self.jobs[key].handle.wait()
        other = await self.launch("B")
        await self.jobs[other].handle.wait()
        self.assertEqual((await self.fetch(other)).status, "failed")
        self.assertEqual((await self.fetch(other)).status, "failed")
        self.assertEqual(self.open.call_count, 1)
        self.assertEqual(scheduler.spent(self.conv.context.scheduler_key), 1)

    async def test_cancel_queued_and_unknown(self):
        self.conv._foreground_scheduler = TaskScheduler(concurrency=1)
        entered, release = self.block()
        key = await self.launch()
        await asyncio.wait_for(entered.wait(), 2)
        queued = await self.launch("B")
        self.assertIn("queued", await control(self.conv.context, "show " + queued))
        await handle_command("/tasks cancel " + queued, self.conv)
        self.assertEqual(self.jobs[queued].handle.record.status.value, "cancelled")
        self.assertEqual((await self.fetch("absent")).status, "failed")
        self.assertIn("running", await self.fetch(key))
        release.set()
        await self.jobs[key].handle.wait()
        self.assertEqual(self.open.call_count, 1)

    async def test_stale_file(self):
        path = Path(self.home.name) / "data.txt"
        path.write_text("old")
        def response(**request):
            if len(request["messages"]) == 2:
                data = dict(index=0, id="read", type="function",
                            function={"name":"file_read","arguments":json.dumps({"path":str(path)})})
                return iter([fg.frame(reason="tool_calls", calls=[data], tokens=15)])
            return fg.final("old")

        self.open.side_effect = response
        with patch("tools.file_tools.WORKSPACE_ROOT", path.parent):
            key = await self.launch()
            await self.jobs[key].handle.wait()
            self.assertIn("old", await self.fetch(key))
            self.assertNotIn("可能过期", await self.fetch(key))
            path.write_text("new")
            self.assertIn("可能过期", await self.fetch(key))
            self.assertFalse(self.conv.context.read_files)
            self.assertEqual(self.open.call_count, 2)

    async def test_switch(self):
        entered, release = self.block()
        key = await self.launch()
        await asyncio.wait_for(entered.wait(), 2)
        old = self.jobs[key].handle
        self.conv.build_system_message = lambda: {"role":"system", "content":"system"}
        self.conv.reset_conversation()
        self.assertEqual(old.record.status.value, "cancelled")
        release.set()
        await self.cleanup_jobs()
        self.assertEqual((await self.fetch(key)).status, "failed")
        self.assertFalse(self.conv.context.background_tasks)

    async def test_resume_running(self):
        entered, release = self.block()
        with patch("core.session.SESSIONS_DIR", Path(self.home.name)):
            store = SessionStore.create(messages=[{"role":"user","content":"back"}])
            self.conv._session = store
            key = await self.launch()
            await asyncio.wait_for(entered.wait(), 2)
            old = self.jobs[key].handle
            old_session = self.conv.context.scheduler_key
            self.conv.build_system_message = lambda: {"role":"system", "content":"system"}
            self.conv._load_session_into_history(store.path)
            release.set()
            await self.cleanup_jobs()
            self.assertEqual(old.record.status.value, "cancelled")
            self.assertNotEqual(self.conv.context.scheduler_key, old_session)
            self.assertEqual((await self.fetch(key)).status, "failed")

    async def test_resume(self):
        self.open.side_effect = lambda **kwargs: fg.final("old")
        key = await self.launch()
        await self.jobs[key].handle.wait()
        self.conv.build_system_message = lambda: {"role":"system", "content":"system"}
        with patch("core.session.SESSIONS_DIR", Path(self.home.name)):
            store = SessionStore.create(messages=[{"role":"user","content":"resume"}])
            self.conv._load_session_into_history(store.path)
        self.assertEqual((await self.fetch(key)).status, "failed")

    async def test_denials_and_normal_task(self):
        for args in ({"subagent_type":"general-purpose"}, {"need_user_approve": True},
                     {"subagent_type":"custom"}, {"background":"true"}):
            result, = await self.dispatch(fg.call("deny", **{"background":True, **args}))
            self.assertIn(result.status, ("denied", "failed"))
        self.conv._mode = "default"
        result, = await self.dispatch(fg.call("deny", background=True))
        self.assertEqual(result.status, "denied")
        self.assertFalse(self.jobs)
        self.open.assert_not_called()
        with patch.object(self.conv._tool_manager.tools["task"].tool, "act",
                          AsyncMock(return_value="串行")):
            result, = await self.dispatch(fg.call("serial", background=False))
            self.assertIn("串行", result)

    async def test_timeout_then_late_return(self):
        entered, release = self.block()
        scheduler = self.conv._foreground_scheduler = TaskScheduler()
        original = scheduler.submit

        def limited(*args, **options):
            from core.task_scheduler import TaskLimits
            return original(*args, **options, limits=TaskLimits(timeout=0.5))

        with patch.object(scheduler, "submit", limited):
            key = await self.launch()
        await asyncio.wait_for(entered.wait(), 2)
        result = await asyncio.wait_for(self.jobs[key].handle.wait(), 2)
        self.assertEqual(result.status.value, "timed_out")
        release.set()
        await self.cleanup_jobs()
        receipt = await self.fetch(key)
        self.assertEqual(receipt.status, "failed")
        self.assertIn("timed_out", receipt)
        self.assertNotIn("迟到的 A", receipt)

    async def test_background_cannot_prompt_or_delegate(self):
        def response(**request):
            if len(request["messages"]) == 2:
                calls = [dict(index=i, id=str(i), type="function",
                              function={"name":name,"arguments":json.dumps(args)})
                         for i, (name, args) in enumerate([
                            ("task", {"background":True}),
                            ("task_result", {"task_id":"other"}),
                            ("file_write", {"path":"unexpected"}),
                            ("file_read", {"path":"unknown","need_user_approve":True}),
                         ])]
                return iter([fg.frame(reason="tool_calls", calls=calls)])
            replies = [fg.message_text(m) for m in request["messages"] if m["role"] == "tool"]
            self.assertEqual(len(replies), 4)
            self.assertIn("后台", replies[0])
            self.assertIn("禁止", replies[1])
            self.assertIn("禁止", replies[2])
            self.assertIn("人工", replies[3])
            return fg.final("只读检查结束")

        self.open.side_effect = response
        key = await self.launch()
        await self.jobs[key].handle.wait()
        self.assertIn("只读检查结束", await self.fetch(key))
        self.conv._ui_manager.wait_for_user_approval.assert_not_awaited()
        self.assertEqual(len(self.jobs), 1)

    async def test_batch_receipts_and_local_queries(self):
        self.open.side_effect = lambda **request: fg.final("独立结果")
        await self.dispatch(fg.call("alpha", background=True), fg.call("beta", background=True))
        self.assertEqual(len(self.jobs), 2)
        for key, job in self.jobs.items():
            await job.handle.wait()
            await handle_command("/tasks show " + key, self.conv)
            self.assertIn("独立结果", self.conv._ui_manager.print_info.call_args.args[0])
        self.assertEqual([item["tool_call_id"] for item in self.records], ["alpha", "beta"])
        self.assertEqual([len(m["content"]) for m in self.records], [1, 2])

    async def test_waiting_revalidates(self):
        self.conv._foreground_scheduler = TaskScheduler(concurrency=1)
        entered, release = self.block()
        a = await self.launch()
        await asyncio.wait_for(entered.wait(), 2)
        b = await self.launch("B")
        self.conv._mode = "default"
        release.set()
        await self.jobs[a].handle.wait()
        await self.jobs[b].handle.wait()
        self.assertIn("failed", await lookup(self.conv.context, b))
        self.assertEqual(self.open.call_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
