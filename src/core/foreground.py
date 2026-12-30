"""第 46 轮。只接收同一条助手消息里连续、无需审批的内置只读任务。"""
import asyncio
import os
import re
import threading
from dataclasses import dataclass
from functools import partial
from uuid import uuid4

from core.agent_context import current_context
from core.api_client import StreamReadError
from core.history.history_manager import message_text
from tools.tool_manager import ToolRegistration
from core.permissions import classify
from core.task_scheduler import TaskScheduler, TaskStatus
from tools.file_tools import FileRead, FileGlob, FileGrep
from tools.subagent.agent_spec import build_system_prompt
from tools.subagent.builtin_agents import EXPLORE, PLAN, CODE_REVIEWER
from tools.task import Task
from tools.subagent.subagent_manager import SubagentManager
from tools.tool_result import ToolFailure, ToolResult


_READERS = {"file_read": FileRead, "file_glob": FileGlob, "file_grep": FileGrep}
_AGENTS = {agent.name: agent for agent in (EXPLORE, PLAN, CODE_REVIEWER)}
_FIELDS = {"description", "subagent_type", "prompt"}
_DEPENDENCY = re.compile(r"依赖(?:前|上|另)|(?:等|根据|基于|使用|参考)(?:上|前|另)(?:一|个|面|项|条)|"
                         r"(?:depends? on|after|based on|using) (?:the )?(?:previous|first|other) (?:task|result|agent)", re.I)


def trusted_reader(entry):
    return (type(entry) is ToolRegistration and entry.name in _READERS
            and not entry.is_mcp and type(entry.tool) is _READERS[entry.name])


def has_hooks(parent, name):
    hooks = getattr(parent, "_hooks", None)
    return bool(hooks and any(hooks.specs_for(event, name) for event in ("PreToolUse", "PostToolUse")))


def eligible(parent, call, args, *, background=False, recheck=False):
    # 串行 task 可能暂时借用主 Conversation 的子页面。既有后台任务按其所属会话重验；
    # 新提交仍要求提交者为主 agent，嵌套任务不能获得后台入口。
    if ((parent.is_subagent and not recheck) or call.function.name != "task" or not isinstance(args, dict)
            or set(args) - {"need_user_approve"} != _FIELDS or args.get("need_user_approve")
            or not all(isinstance(args[k], str) and args[k].strip() for k in _FIELDS)
            or not isinstance(getattr(call, "id", None), str) or not call.id.strip()
            or (not background and _DEPENDENCY.search(args["description"] + " " + args["prompt"]))):
        return None
    spec = _AGENTS.get(args["subagent_type"])
    if not spec or not spec.tools or not set(spec.tools).issubset(_READERS):
        return None
    try:
        entry = parent._tool_manager.resolve_tool("task")
        if (type(entry) is not ToolRegistration or entry.is_mcp or type(entry.tool) is not Task
                or has_hooks(parent, "task")):
            return None
        if type(entry.tool._subagent_manager) is not SubagentManager:
            return None
        if entry.tool._subagent_manager.get_spec(spec.name) is not spec:
            return None
        decision = classify("task", args, parent.mode)
        if decision.is_denied or decision.need_approval:
            return None
        for name in spec.tools:
            reader = parent._tool_manager.resolve_tool(name)
            if not trusted_reader(reader) or has_hooks(parent, name):
                return None
        return entry, spec
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def collect_tasks(parent, calls, parsed, start):
    """跳过单条和不确定的来源。每个串行调用均是批次边界。"""
    if parent.is_subagent or start + 1 >= len(calls) or calls[start].function.name != "task":
        return []
    batch = []
    ids = set()
    for index in range(start, len(calls)):
        call, args = calls[index], parsed[index]
        if not eligible(parent, call, args) or call.id in ids:
            break
        if any(len(key) >= 5 and key in args["prompt"] for key in ids):
            break
        ids.add(call.id)
        batch.append((call, args))
    return batch if len(batch) >= 2 else []


class StreamControl:
    """执行器线程负责读流，调度器的关闭回调可打断支持 close 的响应。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._stopped = False
        self._stream = None

    def bind(self, stream):
        with self._lock:
            if not self._stopped:
                self._stream = stream
                return True
        self._close(stream)
        return False

    @staticmethod
    def _close(stream):
        close = getattr(stream, "close", None)
        if close:
            close()

    def release(self):
        with self._lock:
            stream, self._stream = self._stream, None
        if stream is not None:
            self._close(stream)

    def close(self):
        with self._lock:
            self._stopped = True
        self.release()

    def read(self, client, request):
        # 线程占用模型名额直至读完尾包。界面只接收主线程汇总的进度。
        final = None
        try:
            for part in client.get_completion_stream(request):
                if self._stopped:
                    return None
                if getattr(part, "role", None) == "assistant":
                    final = part
            if final is None:
                raise StreamReadError("子任务流提前结束")
            return final
        finally:
            self.close()


@dataclass
class Progress:
    tag: str
    text: str
    approval: object = None
    default_yes: bool = False


class ChildEvents:
    """工作协程只提交进度和确认请求。终端渲染、Esc、确认统一在父协程执行。"""

    def __init__(self, queue, tag):
        self.queue = queue
        self.tag = tag
        self.pending = ""

    def print_info(self, text):
        self.queue.put_nowait(Progress(self.tag, text))

    print_warning = print_info
    show_tool_denied = print_info

    def format_tool_call(self, name, args):
        return f"{name} {args}"

    def show_preparing_tool(self, name, args):
        self.pending = self.format_tool_call(name, args)
        self.print_info(f"正在执行 {name}")

    def show_tool_execution(self, name, args, **kwargs):
        self.print_info(f"{name} 执行完成" if kwargs["success"] else f"{name} 执行失败")

    async def wait_for_user_approval(self, default_yes):
        answer = asyncio.get_running_loop().create_future()
        self.queue.put_nowait(Progress(self.tag, self.pending, answer, default_yes))
        return await answer


def shared_scheduler(parent):
    scheduler = getattr(parent, "_foreground_scheduler", None)
    if scheduler is None:
        limit = 1 if os.getenv("THINKER_TASK_CONCURRENCY", "").strip() == "1" else 2
        scheduler = parent._foreground_scheduler = TaskScheduler(concurrency=limit)
    return scheduler


class ForegroundBatch:
    def __init__(self, parent):
        self.parent = parent
        self.events = asyncio.Queue()
        self.handles = []
        self.interrupted = False
        self.esc = getattr(parent, "_esc", None)
        self.session = parent.context.scheduler_key
        self.group = uuid4().hex
        self.scheduler = shared_scheduler(parent)

    def _listen(self):
        if self.esc is not None:
            self.esc.reset()
            self.esc.start()

    def _stop(self):
        if self.esc is not None:
            self.esc.stop()

    def _cancel(self):
        self.interrupted = True
        for handle in self.handles:
            handle.cancel()

    async def _display(self, event):
        manager = self.parent._ui_manager
        manager.print_info(f"{event.tag} {event.text}")
        if event.approval is None or event.approval.done():
            return
        self._stop()
        try:
            answer = await manager.wait_for_user_approval(default_yes=event.default_yes)
            if not event.approval.done():
                event.approval.set_result(answer)
        finally:
            self._listen()

    async def run(self, batch):
        # 每项只登记一次，父协程按调用顺序消费最终结果。
        waiters = []
        try:
            self._listen()
            for index, (call, args) in enumerate(batch):
                task_id = f"{self.group}-{index + 1}"
                admission = eligible(self.parent, call, args)
                body = partial(self._execute, call, args.copy(), admission)
                handle = self.scheduler.submit(self.session, task_id, body,
                                               parent_id="main", tool_call_id=call.id)
                self.handles.append(handle)
                waiters.append(asyncio.create_task(handle.wait()))
            pending = set(waiters)
            while pending or not self.events.empty():
                if self.esc is not None and self.esc.triggered and not self.interrupted:
                    self._cancel()
                while not self.events.empty():
                    if self.esc is not None and self.esc.triggered and not self.interrupted:
                        self._cancel()
                    event = self.events.get_nowait()
                    if not self.interrupted:
                        await self._display(event)
                if pending:
                    _, pending = await asyncio.wait(pending, timeout=0.05,
                                                    return_when=asyncio.FIRST_COMPLETED)
            if self.esc is not None and self.esc.triggered:
                self._cancel()
            return self.outputs()
        except BaseException:
            self._cancel()
            for waiter in waiters:
                waiter.cancel()
            raise
        finally:
            self._stop()

    def outputs(self):
        results = []
        for handle in self.handles:
            record = handle.record
            if record.status == TaskStatus.COMPLETED:
                results.append(record.result)
            elif record.status == TaskStatus.CANCELLED:
                results.append(ToolResult("用户已取消前台子任务。", "cancelled"))
            elif record.status == TaskStatus.TIMED_OUT:
                results.append(ToolFailure(f"只读子任务超时。{record.error}"))
            else:
                results.append(ToolFailure(record.error or "子任务未返回结果"))
        return results

    async def _execute(self, call, args, admission, handle):
        # 从排队到实际开始可能有一段时间，再查一遍权限、登记对象和模式。
        candidate = eligible(self.parent, call, args)
        if (candidate is None or admission is None or candidate[0] is not admission[0]
                or candidate[1] is not admission[1]):
            return ToolResult("权限或工具配置已经变化，已暂停这次任务，请重新发起。", "denied")
        entry, spec = candidate
        record = handle.record
        tag = f"[会话 {record.session_id} / 任务 {record.task_id} / 调用 {record.tool_call_id}]"
        events = ChildEvents(self.events, tag)
        events.print_info(f"开始 {spec.name} · {args['description']}")
        result = await self.parent._execute_tool(call, args, foreground=(entry, spec, handle, events))
        events.print_info(f"{spec.name} · {result.status} · {handle.record.steps} 步")
        return result


async def run_child(parent, spec, prompt, handle, events):
    """复用会话的预算、工具权限及历史格式，单独持有当前页和工具状态。"""
    from core.conversation import Conversation
    # 绕过 __new__ 的单例入口，父会话仍可被 task 的串行入口安全取得。
    child = object.__new__(Conversation)
    child._context = current_context()
    child.context.agent = spec
    child.context.model = spec.model or parent._api_client.model
    child.context.job = handle
    child.context.background_guard = getattr(events, "guard", None)
    child._parent = parent
    child._session = None
    child._output_namespace = handle.record.task_id
    child._api_client = parent._api_client
    child._ui_manager = events
    child._tool_manager = parent._tool_manager
    child._hooks = parent._hooks
    child._history_manager = parent._history_manager.fork_task(child.context.model, events)
    child._history_manager.set_summarizer(child._summarize_messages)
    child._reader_bindings = {name: child._tool_manager.resolve_tool(name) for name in spec.tools}
    child.add_message({"role": "system", "content": [{"type": "text", "text": build_system_prompt(spec)}]})
    child.add_message({"role": "user", "content": [{"type": "text", "text": prompt}]})
    while True:
        if child.context.background_guard:
            child.context.background_guard()
        tools = []
        for name in spec.tools:
            reader = child._tool_manager.resolve_tool(name)
            if reader is not child._reader_bindings[name] or not trusted_reader(reader) or has_hooks(child, name):
                return ToolFailure("只读工具来源或 Hook 配置已变更，任务停止。")
            tools.append(reader.json_schema())
        messages = await child._prepare_messages(tools)
        if child.context.background_guard:
            child.context.background_guard()
        request = {"model": child.context.model, "messages": messages, "tools": tools}
        control = StreamControl()
        child.context.stream_control = control
        try:
            answer = await handle.request(partial(control.read, child._api_client, request), close=control.close)
        except StreamReadError as exc:
            if not exc.allow_fallback:
                raise
            answer, usage = await handle.request(partial(child._api_client.get_completion, request, fallback=True))
        else:
            usage = getattr(answer, "usage", None)
        finally:
            child.context.stream_control = None

        if answer is None:
            raise asyncio.CancelledError()
        if usage is not None:
            child._history_manager.update_token_usage(usage)
            events.print_info(f"{child.context.model} · 本次 {usage.total_tokens} token")
        if answer.completion_status not in ("stop", "tool_calls"):
            raise RuntimeError(f"子任务回复不完整（{answer.completion_status}）")
        child.add_message({"role": "assistant", "content": answer.content, "tool_calls": answer.tool_calls})
        if answer.tool_calls:
            await child._handle_tool_calls(answer.tool_calls)
            continue
        return ToolResult(f"任务已结束，子 agent 的汇报如下：\n{message_text(child.messages[-1])}")
