"""会话和子任务的运行状态。连接、工具定义和累计费用由进程共享。"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Optional
from uuid import uuid4

if TYPE_CHECKING:
    from core.background import BackgroundTask
    from core.task_scheduler import TaskHandle
    from core.foreground import StreamControl
    from tools.file_tools import _ReadRecord
    from tools.subagent.agent_spec import AgentSpec


@dataclass
class AgentContext:
    agent: Optional["AgentSpec"] = None
    is_subagent: bool = False
    interrupted: bool = False
    model: Optional[str] = None
    job: Optional["TaskHandle"] = field(default=None, repr=False)
    stream_control: Optional["StreamControl"] = field(default=None, repr=False)
    last_summary: Optional[tuple[tuple[str, bytes], str]] = field(default=None, repr=False)
    todos: list = field(default_factory=list)
    read_files: dict[str, "_ReadRecord"] = field(default_factory=dict)
    scheduler_key: str = field(default_factory=lambda: uuid4().hex, repr=False)
    background_tasks: dict[str, "BackgroundTask"] = field(default_factory=dict, repr=False)
    background_guard: Optional[Callable[[], None]] = field(default=None, repr=False)
    background_observer: Optional["BackgroundTask"] = field(default=None, repr=False)

    @classmethod
    def child(cls, agent=None):
        return cls(agent=agent, is_subagent=True, model=getattr(agent, "model", None))

    @contextmanager
    def activate(self):
        """同批工具共享这一份状态。子任务退出时恢复调用者的绑定。"""
        token = _active.set(self)
        try:
            yield
        finally:
            _active.reset(token)


_active: ContextVar[AgentContext] = ContextVar("thinker_agent_context")


def current_context() -> AgentContext:
    """直接使用工具时也能在当前执行上下文中共享读写记录。"""
    context = _active.get(None)
    if context is None:
        context = AgentContext()
        _active.set(context)
    return context


def new_session_context(todos=None) -> AgentContext:
    """切换采用新对象，旧任务持有的引用无法改写新会话。"""
    context = AgentContext(todos=todos or [])
    _active.set(context)
    return context
