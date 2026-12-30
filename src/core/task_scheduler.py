"""第 45 轮。单个事件循环中的一级子任务调度，阻塞操作使用默认执行器。"""
import asyncio
import math
import threading
from contextvars import copy_context
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Awaitable, Callable, Optional

from core.agent_context import AgentContext, current_context


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


class BudgetExceeded(RuntimeError):
    """到达单任务步数、单任务额度或会话额度上限。"""


def _positive_int(value, name):
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} 必须是正整数")


def _duration(seconds):
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("超时必须是有限正数")


@dataclass(frozen=True)
class TaskLimits:
    max_steps: int = 20
    timeout: float = 120
    budget: int = 10000

    def __post_init__(self):
        _positive_int(self.max_steps, "步数")
        _positive_int(self.budget, "任务预算")
        _duration(self.timeout)


@dataclass(frozen=True)
class TaskRecord:
    session_id: str
    task_id: str
    parent_id: str
    tool_call_id: str
    limits: TaskLimits
    queued_at: float
    status: TaskStatus = TaskStatus.QUEUED
    started_at: Optional[float] = None
    ended_at: Optional[float] = None
    steps: int = 0
    spent: int = 0
    result: Any = None
    error: str = ""

    @property
    def elapsed(self):
        """运行秒数，排队后直接取消为零。所有时间戳都来自本地单调钟。"""
        if self.started_at is None:
            return 0.0
        end = self.ended_at if self.ended_at is not None else asyncio.get_running_loop().time()
        return end - self.started_at


@dataclass(frozen=True)
class Occupancy:
    queued: int
    running: int
    requests: int
    blocking_io: int
    draining: int
    closing: int


class TaskHandle:
    """调度器持有终态写入权，调用方通过 wait 获取只读记录。"""

    def __init__(self, scheduler, record):
        self._scheduler = scheduler
        self._record = record
        self._done = asyncio.get_running_loop().create_future()
        self._worker = None
        self._context = None
        self._deadline = None
        self._timer = None
        self._active = set()

    @property
    def record(self):
        return self._record

    async def wait(self):
        # 某一个观察者取消等待时，其余观察者仍能拿到同一份结果。
        return await asyncio.shield(self._done)

    def _finish(self, status, *, result=None, error=""):
        # 仅事件循环线程进入此处。检查、更新和交付之间没有 await。
        if self._done.done():
            return False
        if self._timer is not None:
            self._timer.cancel()
        self._record = replace(self._record, status=status, ended_at=asyncio.get_running_loop().time(),
                               result=result, error=error)
        self._done.set_result(self._record)
        # 同组操作中如果有一个失败，其余尚未收尾的阻塞调用仍属于本任务。
        for operation in tuple(self._active):
            operation.abort()
        return True

    def _stop(self, status, error):
        if not self._finish(status, error=error):
            return False
        if self._worker is not None and self._worker is not asyncio.current_task():
            self._worker.cancel()
        return True

    def cancel(self):
        return self._stop(TaskStatus.CANCELLED, "用户取消")

    def _expire(self):
        self._stop(TaskStatus.TIMED_OUT, "任务运行超时")

    def _check(self):
        if self._done.done():
            raise asyncio.CancelledError()
        if self._record.status != TaskStatus.RUNNING:
            raise RuntimeError("任务尚未开始")
        if current_context() is not self._context:
            raise PermissionError("调用方只能消耗当前任务的预算")
        if asyncio.get_running_loop().time() >= self._deadline:
            self._expire()
            raise asyncio.CancelledError()

    def step(self, units=1):
        """一步预扣一次调度额度，超限时在启动调用之前停止。"""
        self._check()
        _positive_int(units, "消耗")
        record = self._record
        try:
            if record.steps >= record.limits.max_steps:
                raise BudgetExceeded("任务达到步数上限")
            if record.spent + units > record.limits.budget:
                raise BudgetExceeded("任务预算不足")
            self._scheduler._charge(record.session_id, units)
        except BudgetExceeded as error:
            self._finish(TaskStatus.FAILED, error=str(error))
            raise
        self._record = replace(record, steps=record.steps + 1, spent=record.spent + units)

    async def request(self, operation, *, units=1, close=None):
        """共享模型名额。operation 为同步函数，close 是可选的线程安全中止入口。"""
        return await self._scheduler._offload(self, operation, True, units, close)

    async def io(self, operation, *, units=1, close=None):
        """本地阻塞操作有单独的并发额度。"""
        return await self._scheduler._offload(self, operation, False, units, close)

    async def _run(self, body):
        try:
            async with self._scheduler._slots:
                if self._done.done():
                    return
                loop = asyncio.get_running_loop()
                self._record = replace(self._record, status=TaskStatus.RUNNING, started_at=loop.time())
                self._deadline = self._record.started_at + self._record.limits.timeout
                self._timer = loop.call_at(self._deadline, self._expire)
                self._context = AgentContext.child()
                with self._context.activate():
                    result = await body(self)
                    self._check()
                self._finish(TaskStatus.COMPLETED, result=result)
        except asyncio.CancelledError:
            self._stop(TaskStatus.CANCELLED, "调度协程取消")
        except asyncio.TimeoutError:
            self._stop(TaskStatus.TIMED_OUT, "等待超时")
        except Exception as error:
            self._finish(TaskStatus.FAILED, error=f"{type(error).__name__}: {error}")
        finally:
            # 保留终态索引时，释放工具运行期间积累的读取记录等临时状态。
            self._context = None


class _Operation:
    """取消等待与底层退出分开。线程仍在执行时继续占用名额。"""

    def __init__(self, scheduler, owner, model, close):
        self.scheduler = scheduler
        self.owner = owner
        self.model = model
        self.close = close
        self.stopped = threading.Event()
        self.future = None

    def abort(self):
        if self.stopped.is_set() or self.future.done():
            return
        self.stopped.set()
        if self.close is not None:
            # close 也可能阻塞，由默认执行器执行，单独跟踪它的退出。
            future = asyncio.get_running_loop().run_in_executor(None, self.close)
            self.scheduler._closing.add(future)
            future.add_done_callback(self.scheduler._closed)

    def release(self, future):
        if not future.cancelled():
            future.exception()  # 等待方可能早已取消，消费迟到的异常。
        if self.owner:
            self.owner._active.discard(self)
        self.scheduler._operations.remove(self)
        self.scheduler._gate(self.model).release()


class TaskScheduler:
    """同一循环内共享任务和模型名额。会话用量按 session_id 独立累计。"""

    def __init__(self, concurrency=2, request_limit=2, io_limit=4,
                 session_budget=50000, io_timeout=60):
        for value in (concurrency, request_limit, io_limit, session_budget):
            _positive_int(value, "并发上限和预算")
        _duration(io_timeout)
        self._slots = asyncio.Semaphore(concurrency)
        self._requests = asyncio.Semaphore(request_limit)
        self._io = asyncio.Semaphore(io_limit)
        self._session_budget = session_budget
        self._io_timeout = io_timeout
        self._jobs = {}
        self._spent = {}
        self._workers = set()
        self._operations = set()
        self._closing = set()

    def submit(self, session_id: str, task_id: str, body: Callable[[TaskHandle], Awaitable[Any]],
               *, parent_id: str, tool_call_id: str, limits=TaskLimits()):
        if current_context().is_subagent:
            raise PermissionError("子任务不能再次派发任务")
        if not isinstance(limits, TaskLimits) or not callable(body):
            raise TypeError("任务需要异步入口和 TaskLimits")
        if not all(isinstance(key, str) and key.strip() for key in
                   (session_id, task_id, parent_id, tool_call_id)):
            raise ValueError("会话、任务、父任务和工具调用必须都有 ID")
        key = (session_id, task_id)
        if key in self._jobs or (session_id, parent_id) in self._jobs or parent_id == task_id:
            raise ValueError("任务 ID 重复或父任务属于子任务")
        loop = asyncio.get_running_loop()
        record = TaskRecord(session_id, task_id, parent_id, tool_call_id, limits, loop.time())
        job = TaskHandle(self, record)
        self._jobs[key] = job
        worker = loop.create_task(job._run(body), name=f"thinker:{session_id}:{task_id}")
        job._worker = worker
        self._workers.add(worker)
        worker.add_done_callback(self._workers.discard)
        return job

    def get(self, session_id, task_id):
        return self._jobs[(session_id, task_id)]

    def cancel_session(self, session_id):
        return sum(job.cancel() for (sid, _), job in self._jobs.items() if sid == session_id)

    def retire_session(self, session_id):
        """切换会话后释放旧报告。底层阻塞操作仍由 _operations 跟踪至退出。"""
        self.cancel_session(session_id)
        self._spent.pop(session_id, None)
        for key in list(self._jobs):
            if key[0] == session_id:
                del self._jobs[key]

    def spent(self, session_id):
        return self._spent.get(session_id, 0)

    def _charge(self, session_id, units):
        total = self.spent(session_id) + units
        if total > self._session_budget:
            raise BudgetExceeded("会话总预算不足")
        self._spent[session_id] = total

    @property
    def occupancy(self):
        states = [job.record.status for job in self._jobs.values()]
        model = sum(op.model for op in self._operations)
        return Occupancy(states.count(TaskStatus.QUEUED), states.count(TaskStatus.RUNNING),
                         model, len(self._operations) - model,
                         sum(op.stopped.is_set() for op in self._operations), len(self._closing))

    def _gate(self, model):
        return self._requests if model else self._io

    async def parent_request(self, operation, *, close=None):
        """父任务取得并释放一次模型请求名额，返回后再派发、等待子任务。"""
        if current_context().is_subagent:
            raise PermissionError("子任务必须使用自己的请求入口")
        return await self._offload(None, operation, True, 0, close)

    async def _offload(self, owner, operation, model, units, close):
        if not callable(operation) or asyncio.iscoroutinefunction(operation):
            raise TypeError("阻塞操作需要同步函数")
        if close is not None and (not callable(close) or asyncio.iscoroutinefunction(close)):
            raise TypeError("中止入口需要同步函数")
        if owner:
            owner._check()
        gate = self._gate(model)
        await gate.acquire()
        op = _Operation(self, owner, model, close)

        def invoke():
            if op.stopped.is_set():
                return None
            return operation()

        try:
            if owner:
                guard = current_context().background_guard
                if guard:
                    guard()
                owner.step(units)
            loop = asyncio.get_running_loop()
            future = loop.run_in_executor(None, copy_context().run, invoke)
        except BaseException:
            gate.release()
            raise

        op.future = future
        self._operations.add(op)
        if owner:
            owner._active.add(op)
        # 只有原 Future 的完成回调能归还名额。wait_for 取消的是外层等待。
        future.add_done_callback(op.release)
        try:
            value = await asyncio.wait_for(asyncio.shield(future), self._io_timeout)
        except asyncio.TimeoutError:
            op.abort()
            if owner:
                owner._stop(TaskStatus.TIMED_OUT, "阻塞操作超时")
            raise
        except asyncio.CancelledError:
            op.abort()
            raise
        if owner:
            owner._check()
        return value

    def _closed(self, future):
        self._closing.discard(future)
        if not future.cancelled() and future.exception():
            asyncio.get_running_loop().call_exception_handler({
                "message": "中断阻塞操作时关闭失败", "exception": future.exception(),
            })

    async def drain(self):
        """等待协程和底层操作真实退出。调用方可用 wait_for 限制本次等待时间。"""
        while self._workers or self._operations or self._closing:
            pending = set(self._workers) | self._closing
            pending.update(op.future for op in self._operations)
            await asyncio.wait(pending)
