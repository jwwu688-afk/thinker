"""第 45 轮。用事件决定先后，超时只用作故障输入或测试卡死保护。"""
import asyncio
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from core.agent_context import AgentContext, current_context
from core.task_scheduler import TaskLimits, TaskScheduler, TaskStatus


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scheduler = TaskScheduler()
        self.addAsyncCleanup(self.cleanup_scheduler)

    async def cleanup_scheduler(self):
        for session in ("s", "other"):
            self.scheduler.cancel_session(session)
        await asyncio.wait_for(self.scheduler.drain(), 5)
        snapshot = self.scheduler.occupancy
        self.assertEqual((snapshot.queued, snapshot.running, snapshot.requests,
                          snapshot.blocking_io, snapshot.draining, snapshot.closing), (0,) * 6)

    def submit(self, name, body, session="s", **limits):
        return self.scheduler.submit(session, name, body, parent_id="main",
                                     tool_call_id="call-" + name, limits=TaskLimits(**limits))

    async def wait(self, item):
        return await asyncio.wait_for(item.wait(), 5)

    def blocked(self):
        # 从线程通知事件循环。线程本身只能等 threading.Event。
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def read():
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise RuntimeError("测试没有释放工作线程")
            return "迟到数据"

        return read, entered, release

    async def test_two_running_third_queued_then_cancel(self):
        ready = [asyncio.Event(), asyncio.Event()]
        release = asyncio.Event()
        never = Mock()

        async def body(job):
            job.step(3)
            index = int(job.record.task_id)
            ready[index].set()
            await release.wait()
            return index

        jobs = [self.submit(str(i), body) for i in range(2)]
        third = self.submit("later", lambda job: job.request(never))
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in ready)), 5)
        self.assertEqual(self.scheduler.occupancy.running, 2)
        self.assertEqual(self.scheduler.occupancy.queued, 1)
        self.assertEqual(third.record.status, TaskStatus.QUEUED)
        self.assertTrue(third.cancel())
        self.assertFalse(third.cancel())
        release.set()
        results = await asyncio.gather(*(self.wait(j) for j in jobs + [third]))
        self.assertEqual([r.status for r in results],
                         [TaskStatus.COMPLETED, TaskStatus.COMPLETED, TaskStatus.CANCELLED])
        self.assertEqual([r.result for r in results], [0, 1, None])
        self.assertIsNone(results[2].started_at)
        self.assertEqual(results[2].elapsed, 0)
        self.assertEqual(self.scheduler.spent("s"), 6)
        never.assert_not_called()

    async def test_running_failure_does_not_cancel_sibling(self):
        ready = asyncio.Event()

        async def fail(job):
            await ready.wait()
            raise ValueError("bad task")

        async def succeed(job):
            ready.set()
            return await job.io(lambda: 42, units=4)

        left = self.submit("bad", fail)
        right = self.submit("good", succeed)
        bad, good = await asyncio.gather(left.wait(), right.wait())
        self.assertEqual(bad.status, TaskStatus.FAILED)
        self.assertIn("bad task", bad.error)
        self.assertEqual(good.result, 42)
        self.assertEqual(good.spent, self.scheduler.spent("s"))
        self.assertFalse(right.cancel())
        self.assertIs(await right.wait(), good)

    async def test_parent_releases_only_model_slot(self):
        self.scheduler = TaskScheduler(request_limit=1)
        read, entered, release = self.blocked()
        parent = asyncio.create_task(self.scheduler.parent_request(read))
        await asyncio.wait_for(entered.wait(), 5)
        waiting = asyncio.Event()
        operation = Mock(return_value="完成")

        async def child(job):
            waiting.set()
            return await job.request(operation, units=2)

        job = self.submit("child", child)
        await asyncio.wait_for(waiting.wait(), 5)
        self.assertEqual(self.scheduler.occupancy.requests, 1)
        self.assertEqual(job.record.spent, 0)
        operation.assert_not_called()
        release.set()
        self.assertEqual(await parent, "迟到数据")
        result = await self.wait(job)
        self.assertEqual(result.result, "完成")
        self.assertEqual(self.scheduler.occupancy.requests, 0)
        self.assertEqual(self.scheduler.spent("s"), 2)
        operation.assert_called_once()

    async def test_serial_mode_and_session_identity(self):
        self.scheduler = TaskScheduler(concurrency=1)
        started = asyncio.Event()
        gate = asyncio.Event()

        async def block(job):
            started.set()
            await gate.wait()

        a = self.submit("x", block)
        b = self.submit("x", lambda job: job.io(lambda: "B"), session="other")
        await asyncio.wait_for(started.wait(), 5)
        self.assertEqual(b.record.status, TaskStatus.QUEUED)
        self.assertIs(self.scheduler.get("other", "x"), b)
        self.assertEqual(self.scheduler.cancel_session("s"), 1)
        self.assertEqual((await a.wait()).status, TaskStatus.CANCELLED)
        result = await self.wait(b)
        self.assertEqual((result.session_id, result.task_id, result.parent_id, result.tool_call_id),
                         ("other", "x", "main", "call-x"))
        self.assertEqual(result.result, "B")
        self.assertEqual(self.scheduler.spent("s"), 0)
        self.assertEqual(self.scheduler.spent("other"), 1)
        with self.assertRaises(ValueError):
            self.submit("x", block)

    async def test_timeout_releases_task_but_holds_request_until_real_exit(self):
        self.scheduler = TaskScheduler(concurrency=1, request_limit=1)
        read, entered, release = self.blocked()
        closed = asyncio.Event()
        loop = asyncio.get_running_loop()
        close = Mock(side_effect=lambda: loop.call_soon_threadsafe(closed.set))
        job = self.submit("slow", lambda ctx: ctx.request(read, units=7, close=close), timeout=0.5)
        await asyncio.wait_for(entered.wait(), 5)
        result = await self.wait(job)
        self.assertEqual(result.status, TaskStatus.TIMED_OUT)
        self.assertGreater(result.elapsed, 0)
        self.assertIsNone(result.result)
        self.assertFalse(job.cancel())
        await asyncio.wait_for(closed.wait(), 5)
        close.assert_called_once()
        waiting = asyncio.Event()
        next_call = Mock(return_value="new")

        async def follow(ctx):
            waiting.set()
            return await ctx.request(next_call, units=2)

        other = self.submit("next", follow)
        await asyncio.wait_for(waiting.wait(), 5)
        stats = self.scheduler.occupancy
        self.assertEqual((stats.running, stats.requests, stats.draining), (1, 1, 1))
        self.assertEqual(other.record.spent, 0)
        next_call.assert_not_called()
        release.set()
        self.assertEqual((await self.wait(other)).result, "new")
        self.assertIs(await job.wait(), result)
        self.assertEqual(self.scheduler.spent("s"), 9)
        next_call.assert_called_once()

    async def test_io_timeout_and_late_exception(self):
        self.scheduler = TaskScheduler(io_limit=1, io_timeout=0.4)
        read, entered, release = self.blocked()

        def fail_late():
            read()
            raise RuntimeError("已超时的线程")

        job = self.submit("io", lambda ctx: ctx.io(fail_late, units=3))
        await asyncio.wait_for(entered.wait(), 5)
        result = await self.wait(job)
        self.assertEqual(result.status, TaskStatus.TIMED_OUT)
        self.assertEqual(self.scheduler.occupancy.blocking_io, 1)
        self.assertEqual(self.scheduler.occupancy.draining, 1)
        self.assertEqual(self.scheduler.occupancy.requests, 0)
        release.set()
        await asyncio.wait_for(self.scheduler.drain(), 5)
        self.assertIs(await job.wait(), result)
        self.assertEqual(self.scheduler.spent("s"), 3)
        self.assertEqual(self.scheduler.occupancy.blocking_io, 0)

    async def test_cancel_active_closes_once_and_refuses_later_calls(self):
        read, entered, release = self.blocked()
        close = Mock(side_effect=release.set)
        next_call = Mock()
        attempted = asyncio.Event()

        async def body(ctx):
            try:
                await ctx.request(read, close=close, units=5)
            except asyncio.CancelledError:
                attempted.set()
                await ctx.request(next_call)
            return "已取消后仍返回"

        job = self.submit("stream", body)
        await asyncio.wait_for(entered.wait(), 5)
        self.assertTrue(job.cancel())
        self.assertFalse(job.cancel())
        result = await self.wait(job)
        await asyncio.wait_for(attempted.wait(), 5)
        await asyncio.wait_for(self.scheduler.drain(), 5)
        self.assertEqual(result.status, TaskStatus.CANCELLED)
        self.assertIsNone(result.result)
        self.assertEqual(self.scheduler.spent("s"), 5)
        next_call.assert_not_called()
        close.assert_called_once()

    async def test_cancel_waiting_for_model_has_no_charge(self):
        self.scheduler = TaskScheduler(request_limit=1)
        read, entered, release = self.blocked()
        busy = self.submit("busy", lambda ctx: ctx.request(read))
        await asyncio.wait_for(entered.wait(), 5)
        started = asyncio.Event()
        call = Mock()

        async def waiting(ctx):
            started.set()
            return await ctx.request(call, units=8)

        second = self.submit("waiting", waiting)
        await asyncio.wait_for(started.wait(), 5)
        second.cancel()
        release.set()
        await self.wait(busy)
        self.assertEqual((await second.wait()).spent, 0)
        self.assertEqual(self.scheduler.spent("s"), 1)
        call.assert_not_called()

    async def test_step_and_budget_limits(self):
        for name, limits, reason in (("steps", {"max_steps": 1}, "步数"),
                                     ("budget", {"budget": 3}, "任务预算")):
            call = Mock()

            async def body(ctx):
                ctx.step(2)
                return await ctx.request(call, units=2)

            result = await self.wait(self.submit(name, body, **limits))
            self.assertEqual(result.status, TaskStatus.FAILED)
            self.assertIn(reason, result.error)
            self.assertEqual((result.spent, result.steps), (2, 1))
            call.assert_not_called()
        self.assertEqual(self.scheduler.spent("s"), 4)

    async def test_shared_budget_atomic(self):
        self.scheduler = TaskScheduler(session_budget=5)
        ready = asyncio.Event()
        count = 0
        call = Mock(return_value="done")

        async def body(ctx):
            nonlocal count
            count += 1
            if count == 2:
                ready.set()
            await ready.wait()
            return await ctx.request(call, units=3)

        results = await asyncio.gather(*(self.wait(self.submit(str(i), body)) for i in range(2)))
        self.assertEqual({r.status for r in results}, {TaskStatus.COMPLETED, TaskStatus.FAILED})
        self.assertEqual(sum(r.spent for r in results), 3)
        self.assertEqual(self.scheduler.spent("s"), 3)
        call.assert_called_once()

    async def test_child_cannot_spawn_or_bypass(self):
        async def child(job):
            self.assertTrue(current_context().is_subagent)
            with self.assertRaises(PermissionError):
                self.submit("child-2", child)
            with self.assertRaises(PermissionError):
                await self.scheduler.parent_request(lambda: None)
            self.assertTrue(await job.io(lambda: current_context().is_subagent))
            return "ok"

        result = await self.wait(self.submit("child", child))
        self.assertEqual(result.result, "ok")
        self.assertFalse(current_context().is_subagent)
        with AgentContext.child().activate(), self.assertRaises(PermissionError):
            self.submit("nested", child)

    async def test_cancel_observer_and_immediate_cancel(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def body(ctx):
            entered.set()
            await release.wait()
            return "ok"

        cancelled = self.submit("not-started", body)
        self.assertTrue(cancelled.cancel())
        self.assertIsNone((await cancelled.wait()).started_at)
        active = self.submit("active", body)
        await asyncio.wait_for(entered.wait(), 5)
        observer = asyncio.create_task(active.wait())
        observer.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await observer
        release.set()
        self.assertEqual((await self.wait(active)).result, "ok")
        self.assertEqual(self.scheduler.cancel_session("s"), 0)

    async def test_cancelled_reader_never_publishes_in_next_request(self):
        self.scheduler = TaskScheduler(request_limit=1)
        read, entered, release = self.blocked()
        received = []
        waiting = asyncio.Event()

        async def consumer(ctx):
            value = await ctx.request(read, units=2)
            received.append(value)
            return value

        old = self.submit("old", consumer)
        await asyncio.wait_for(entered.wait(), 5)
        old.cancel()
        record = await self.wait(old)
        self.assertEqual(self.scheduler.occupancy.draining, 1)

        async def new(ctx):
            waiting.set()
            value = await ctx.request(lambda: "新任务分片")
            received.append(value)
            return value

        fresh = self.submit("fresh", new)
        await asyncio.wait_for(waiting.wait(), 5)
        release.set()
        self.assertEqual((await self.wait(fresh)).result, "新任务分片")
        self.assertEqual(received, ["新任务分片"])
        self.assertIs(await old.wait(), record)
        self.assertEqual(self.scheduler.spent("s"), 3)

    async def test_independent_io_and_requests(self):
        self.scheduler = TaskScheduler(request_limit=1, io_limit=1)
        read_a, a, release_a = self.blocked()
        read_b, b, release_b = self.blocked()
        api_job = self.submit("model", lambda job: job.request(read_a))
        io_job = self.submit("file", lambda job: job.io(read_b))
        await asyncio.wait_for(asyncio.gather(a.wait(), b.wait()), 5)
        counts = self.scheduler.occupancy
        self.assertEqual((counts.requests, counts.blocking_io), (1, 1))
        release_a.set()
        release_b.set()
        for job in (api_job, io_job):
            self.assertEqual((await self.wait(job)).status, TaskStatus.COMPLETED)

    async def test_parallel_failure_interrupts_outstanding_calls(self):
        read, entered, release = self.blocked()
        close = Mock(side_effect=release.set)

        async def body(job):
            async def fail():
                await entered.wait()
                raise RuntimeError("同一任务的后续处理失败")
            await asyncio.gather(job.request(read, close=close, units=5), fail())

        job = self.submit("a", body)
        result = await self.wait(job)
        self.assertEqual(result.status, TaskStatus.FAILED)
        await asyncio.wait_for(self.scheduler.drain(), 5)
        close.assert_called_once()
        self.assertEqual(result.spent, 5)
        self.assertEqual(self.scheduler.spent("s"), 5)

    async def test_record_immutable_and_queue_rejects_external_step(self):
        async def body(job):
            job.step(5)
            return "first"

        handle = self.submit("queued", body)
        snapshot = handle.record
        with self.assertRaises(RuntimeError):
            handle.step()
        with self.assertRaises(AttributeError):
            snapshot.spent = 999
        final = await self.wait(handle)
        self.assertEqual(snapshot.status, TaskStatus.QUEUED)
        self.assertEqual(final.status, TaskStatus.COMPLETED)
        self.assertLessEqual(final.queued_at, final.started_at)
        self.assertLessEqual(final.started_at, final.ended_at)
        self.assertEqual(final.elapsed, final.ended_at - final.started_at)
        self.assertEqual(final.spent, 5)
        with self.assertRaises(asyncio.CancelledError):
            handle.step()
        self.assertEqual(self.scheduler.spent("s"), 5)

    async def test_duplicate_and_explicit_nested_parent(self):
        async def body(job):
            return 1

        one = self.submit("one", body)
        with self.assertRaises(ValueError):
            self.scheduler.submit("s", "nested", body, parent_id="one", tool_call_id="attempt")
        with self.assertRaises(ValueError):
            self.submit("one", body)
        self.assertEqual((await self.wait(one)).result, 1)
        with self.assertRaises(ValueError):
            self.scheduler.submit("s", "nested", body, parent_id="one", tool_call_id="late")

    async def test_queued_cancellation_does_not_leak_permit(self):
        self.scheduler = TaskScheduler(concurrency=1, request_limit=1)
        done = asyncio.Event()
        calls = Mock(return_value="released")

        async def body(job):
            await done.wait()
            return await job.request(calls)

        first = self.submit("first", body)
        expected = [self.submit(str(i), body) for i in range(8)]
        for handle in expected:
            self.assertTrue(handle.cancel())
        last = self.submit("last", body)
        done.set()
        self.assertEqual((await self.wait(last)).result, "released")
        self.assertEqual((await self.wait(first)).result, "released")
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(self.scheduler.spent("s"), 2)

    async def test_close_can_block_independently(self):
        read, entered, release = self.blocked()
        close, closing, close_release = self.blocked()
        job = self.submit("blocking-close", lambda ctx: ctx.request(read, close=close))
        await asyncio.wait_for(entered.wait(), 5)
        job.cancel()
        await asyncio.wait_for(closing.wait(), 5)
        release.set()
        self.assertEqual((await self.wait(job)).status, TaskStatus.CANCELLED)
        self.assertEqual(self.scheduler.occupancy.closing, 1)
        close_release.set()
        await asyncio.wait_for(self.scheduler.drain(), 5)
        self.assertEqual(self.scheduler.occupancy.closing, 0)

    async def test_context_cannot_spend_sibling_budget(self):
        ready = asyncio.Event()
        release = asyncio.Event()

        async def first(ctx):
            current_context().todos.append("first")
            ready.set()
            await release.wait()
            return list(current_context().todos)

        left = self.submit("left", first)

        async def second(ctx):
            await ready.wait()
            self.assertEqual(current_context().todos, [])
            with self.assertRaises(PermissionError):
                left.step(9)
            release.set()
            return await ctx.io(lambda: 2, units=2)

        right = self.submit("right", second)
        a, b = await asyncio.wait_for(asyncio.gather(left.wait(), right.wait()), 5)
        self.assertEqual((a.spent, b.spent), (0, 2))
        self.assertEqual((a.result, b.result), (["first"], 2))
        self.assertEqual(self.scheduler.spent("s"), 2)

    async def test_timeout_cannot_be_replaced_by_cleanup_result(self):
        wait = asyncio.Event()
        cleaned = asyncio.Event()

        async def body(ctx):
            ctx.step(3)
            try:
                await wait.wait()
            except asyncio.CancelledError:
                cleaned.set()
                return "忽略本次迟到的返回"

        job = self.submit("timeout", body, timeout=0.1)
        snapshot = await self.wait(job)
        await asyncio.wait_for(cleaned.wait(), 5)
        await asyncio.wait_for(self.scheduler.drain(), 5)
        self.assertEqual(snapshot.status, TaskStatus.TIMED_OUT)
        self.assertIsNone(snapshot.result)
        self.assertIs(await job.wait(), snapshot)
        self.assertEqual(self.scheduler.spent("s"), 3)
        self.assertFalse(job.cancel())

    async def test_timeout_cannot_be_caught_to_issue_more_io(self):
        self.scheduler = TaskScheduler(io_timeout=0.4)
        read, entered, release = self.blocked()
        follow = Mock()
        caught = asyncio.Event()

        async def guarded(ctx):
            try:
                return await ctx.io(read, close=release.set, units=4)
            except asyncio.TimeoutError:
                caught.set()
                return await ctx.request(follow)

        job = self.submit("expired", guarded)
        await asyncio.wait_for(entered.wait(), 5)
        result = await self.wait(job)
        await asyncio.wait_for(caught.wait(), 5)
        self.assertEqual(result.status, TaskStatus.TIMED_OUT)
        self.assertEqual(result.steps, 1)
        self.assertEqual(result.spent, 4)
        follow.assert_not_called()

    async def test_session_cancellation_is_idempotent(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def active(job):
            entered.set()
            await release.wait()

        self.scheduler = TaskScheduler(concurrency=1)
        first = self.submit("a", active)
        queued = self.submit("b", active)
        await asyncio.wait_for(entered.wait(), 5)
        self.assertEqual(self.scheduler.cancel_session("s"), 2)
        self.assertEqual(self.scheduler.cancel_session("s"), 0)
        self.assertEqual((await self.wait(first)).status, TaskStatus.CANCELLED)
        self.assertIsNone((await self.wait(queued)).started_at)
        self.assertEqual(self.scheduler.spent("s"), 0)

    def test_invalid_limits(self):
        for options in ({"concurrency": 0}, {"request_limit": -1}, {"io_limit": True},
                        {"session_budget": 0}, {"io_timeout": float("nan")}):
            with self.assertRaises(ValueError):
                TaskScheduler(**options)
        for options in ({"max_steps": 0}, {"timeout": float("inf")}, {"budget": -1}):
            with self.assertRaises(ValueError):
                TaskLimits(**options)


if __name__ == "__main__":
    unittest.main(verbosity=2)
