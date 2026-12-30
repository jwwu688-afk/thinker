"""当前主会话的后台任务。只在显式查询时交付结果。"""
import asyncio
import hashlib
import threading
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from core.agent_context import current_context
from core.foreground import ChildEvents, eligible, run_child, shared_scheduler
from core.task_scheduler import TaskHandle, TaskStatus
from tools.file_tools import _version
from tools.tool_result import ToolFailure, ToolResult


MAX_BACKGROUND_TASKS = 100


class QuietEvents(ChildEvents):
    def __init__(self, guard):
        self.guard = guard

    def print_info(self, text):
        pass

    print_warning = print_info
    show_tool_denied = print_info

    async def wait_for_user_approval(self, default_yes):
        return False, "后台任务不能等待审批"


@dataclass
class BackgroundTask:
    handle: TaskHandle
    description: str
    reads: dict = field(default_factory=dict)
    search: bool = False
    changed: bool = False

    def summary(self):
        record = self.handle.record
        status = record.status.value
        if record.status == TaskStatus.COMPLETED and record.result.status != "success":
            status = record.result.status
        title = " ".join(self.description.split())
        return (f"{record.task_id} · {status} · {record.steps} 步 · "
                f"预算已用 {record.spent} · {title}")

    def observe(self, path, record):
        previous = self.reads.setdefault(path, record)
        if (previous.digest, previous.version) != (record.digest, record.version):
            self.changed = True

    def stale_files(self):
        changed = []
        for name, record in self.reads.items():
            path = Path(name)
            try:
                if record.version:
                    matches = _version(path.stat()) == record.version
                else:
                    digest = hashlib.sha256()
                    with path.open("rb") as stream:
                        for chunk in iter(lambda: stream.read(65536), b""):
                            digest.update(chunk)
                    matches = digest.digest() == record.digest
            except OSError:
                matches = False
            if not matches:
                changed.append(name)
        return changed


def start(parent, call, args):
    admission = eligible(parent, call, args, background=True)
    if not admission:
        return ToolResult("后台仅允许免审批、无匹配 Hook 的内置只读任务，请检查模式与类型。", "denied")
    owner = parent.context
    if len(owner.background_tasks) >= MAX_BACKGROUND_TASKS:
        return ToolFailure("当前会话已保留 100 项后台任务，请先整理结果后再开启新会话。")
    scheduler = shared_scheduler(parent)
    key = uuid4().hex[:16]
    options = args.copy()

    def guard():
        fresh = eligible(parent, call, options, background=True, recheck=True)
        if (key not in owner.background_tasks or not fresh or fresh[0] is not admission[0]
                or fresh[1] is not admission[1]):
            raise PermissionError("会话、权限或工具来源已改变，后台任务停止。")

    async def execute(handle):
        # 即使事件循环开启 eager task factory，也先完成会话登记。
        await asyncio.sleep(0)
        guard()
        current_context().background_observer = job
        answer = await run_child(parent, admission[1], options["prompt"], handle, QuietEvents(guard))
        guard()
        return answer

    handle = scheduler.submit(owner.scheduler_key, key, execute, parent_id="main", tool_call_id=call.id)
    job = BackgroundTask(handle, args["description"][:100])
    owner.background_tasks[key] = job
    return ToolResult(f'已提交后台只读任务，任务 ID：{key}。需要报告时调用 task_result(task_id="{key}")。')


async def lookup(context, key):
    jobs = context.background_tasks
    job = jobs.get(key) if isinstance(key, str) else None
    if context.is_subagent or job is None:
        return ToolFailure("当前会话没有此后台任务。")
    record = job.handle.record
    if record.status != TaskStatus.COMPLETED:
        text = job.summary() + (f"\n{record.error}" if record.error else "")
        if record.status in (TaskStatus.FAILED, TaskStatus.TIMED_OUT):
            return ToolFailure(text)
        return ToolResult(text)
    stale = await asyncio.to_thread(job.stale_files) if job.reads else []
    if jobs.get(key) is not job:
        return ToolFailure("会话已切换，结果不可用。")
    lines = [job.summary()]
    if stale or job.changed:
        lines.append("警告：文件已变更或不可用，结论可能过期。使用前请重新读取：" +
                     "、".join(stale[:8] or list(job.reads)[:8]))
    if job.search:
        lines.append("目录或搜索匹配可能变化，使用前请重新核对。")
    lines.append(str(record.result))
    return ToolResult("\n".join(lines), record.result.status)


async def control(context, args):
    parts = args.split()
    jobs = context.background_tasks
    if not parts:
        return "\n".join(job.summary() for job in jobs.values()) or "本会话暂无后台任务。"
    if len(parts) == 2 and parts[0] == "show":
        return await lookup(context, parts[1])
    if len(parts) == 2 and parts[0] == "cancel":
        job = jobs.get(parts[1])
        if not job:
            return "当前会话没有此后台任务。"
        job.handle.cancel()
        return job.summary()
    return "用法：/tasks、/tasks show <ID>、/tasks cancel <ID>"


def cancel_all(context):
    for job in context.background_tasks.values():
        job.handle.cancel()
    context.background_tasks.clear()


async def parent_chunks(iterator, esc, scheduler):
    """主界面在事件循环渲染；等网络时仍能调度后台任务、超时和取消。"""
    from core.foreground import StreamControl
    from core.stream_pump import StreamInterrupted

    loop = asyncio.get_running_loop()
    channel = asyncio.Queue()
    stopped = threading.Event()
    stream = StreamControl()

    def produce():
        # 调度器复制 ContextVar 绑定。只给本次主请求设置独立的流关闭入口。
        from core.agent_context import AgentContext

        context = AgentContext(stream_control=stream)
        with context.activate():
            try:
                for chunk in iterator:
                    if stopped.is_set():
                        return
                    loop.call_soon_threadsafe(channel.put_nowait, chunk)
            finally:
                close = getattr(iterator, "close", None)
                if close:
                    close()

    pump = asyncio.create_task(scheduler.parent_request(produce, close=stream.close))
    end = object()
    pump.add_done_callback(lambda _: channel.put_nowait(end))
    try:
        while True:
            if esc is not None and esc.triggered:
                raise StreamInterrupted()
            try:
                chunk = await asyncio.wait_for(channel.get(), 0.05)
            except asyncio.TimeoutError:
                continue
            if chunk is end:
                await pump
                return
            yield chunk
    finally:
        stopped.set()
        if not pump.done():
            pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
