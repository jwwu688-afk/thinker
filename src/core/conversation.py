# =============================================================================
# 文件：src/core/conversation.py
# 作用：整个程序的「大脑」，也是最核心的一个文件。它负责把一次聊天串起来：
#
#   把消息发给模型 → 模型说要调工具 → 执行工具 → 把结果放回消息列表 → 再发给模型 → ...
#
# 这个"再发一次"的动作，原来是靠函数自己调用自己完成的（叫"递归"）。
# 【2026-11-06 第 8 轮】已改成 while 循环驱动 _run_one_iteration()：
#   每用一次工具、每等一次用户输入，原来都会让调用栈厚一层，
#   Python 默认递归上限 1000，长任务跑到几百轮就会 RecursionError。
#   现在栈深度始终是常数，跑多少轮都不会涨。
#
# 另外这里还管着"子 agent"（subagent）：主 agent 可以把一个复杂任务
# 分包给一个临时的小 agent 去做，那个小 agent 的聊天记录会单独放在一边，
# 做完只把结论带回来。AgentContext 保存当前任务的身份和工具状态。
# =============================================================================

"""
Conversation management with refactored UI components and history manager integration.
（上面这段是原作者的英文说明，意思是：对话管理，UI 拆成了独立组件，历史记录交给 HistoryManager 管）
"""

import hashlib
from functools import partial
import asyncio  # 【2026-11-06 第 2 轮新增】摘要生成要把同步的接口调用丢到线程池，需要用到它
import os  # 【第 13 轮】取当前目录，写进会话文件的 header
import sys  # 【第 37 轮】外置工具输出失败时把告警打到 stderr
import traceback  # traceback 库：程序出错时，用它把"出错的完整现场"打印出来，方便排查
from contextlib import contextmanager
from core.agent_context import AgentContext, current_context, new_session_context
from tools.todo_write import restored_todos
from core.api_client import APIClient, StreamReadError, ThinkingChunk, ToolCallChunk  # 导入 API 客户端：真正发请求给大模型的家伙；后两个是"模型还在动"的心跳
from core.commands import REGISTRY, handle_command, is_command  # 【第 14 轮】斜杠命令：在消息进历史之前截下来；【第 16 轮】REGISTRY 供 Tab 补全
from core.foreground import ForegroundBatch, collect_tasks, eligible, run_child, trusted_reader, has_hooks
from core.hooks import HookRunner  # 【第 32 轮】生命周期 hook（SessionStart / PreToolUse / PostToolUse / SessionEnd）
from core.limits import MAX_TOOL_OUTPUT_CHARS  # 【第 9 轮】输出上限统一到一处，不再各处各写一个数
from core.history.request_budget import (
    ContextLimitError, RequestBudget, clip_transcript, fit_messages, message_cost, output_reserve,
)
from core.model_window import resolve_window_size
from core.message_repair import repair_dangling_tool_calls  # 【第 37 轮】发请求前兜底补齐悬空工具调用
from core.tool_output_store import output_scope, save_tool_output, session_key_from_store  # 【第 37 轮】长工具输出落盘，留路径给模型回读
# 【2026-11-12 第 33 轮】工作模式：四档定义、循环切换、给模型看的提示文案。
#   注意这里只 import 纯数据和纯函数，模式状态本身存在 Conversation 实例上——
#   状态必须跟着会话走，放模块级全局会让子 agent 和 /resume 串味。
from core.modes import (
    MODE_DEFAULT,
    MODE_PLAN,
    cycle_mode,
    mode_reminder,
    normalize_mode,
    status_line,
)
from core.permissions import PARALLEL_TOOLS, READ_ONLY_TOOLS, classify  # 【第 9 轮】权限判定集中到 core/permissions.py
from core.prompt.prompt_manager import PromptManager  # 导入提示词管理器：负责生成"系统提示词"
from core.prompt.reminder import get_reminder  # 导入函数：生成一段"提醒模型去看 todo"的文字
from core.session import SessionStore  # 【第 13 轮】会话持久化
from core.stream_pump import StreamInterrupted, iter_stream_with_esc  # 【第 18.7 轮】Esc 在等待首字节时也能打断
from tools.file_tools import partial_read_for
from tools.tool_result import ToolFailure, ToolResult
from tools.tool_manager import ToolManager  # 导入工具管理器：负责注册工具、执行工具
from ui.esc_watcher import EscWatcher  # 【第 13 轮】Esc 打断
from ui.ui_manager import UIManager  # 导入界面管理器：负责显示和要输入
from ui.theme import DOT  # 【第 4 轮】状态行里的分隔点 ·
from .history.history_manager import HistoryManager, message_text  # 导入历史管理器；message_text 用来把消息转成纯文本


# 【2026-11-06 第 2 轮新增】压缩旧对话时用的提示词。
# 核心思路：明确告诉模型"哪些必须留、哪些可以丢"，否则它会写一堆没用的客套话。
# 【2026-11-06 第 6 轮新增】单条工具输出写进对话历史时，最多保留多少字符。
#   为什么要在这里截，而不是只在界面上截？
#     界面截断只是"不刷屏"，模型拿到的仍然是全文（可能几万字），
#     照样会把上下文吃满、把预算烧掉。真正省钱的截断必须发生在"写进历史之前"。
# 【2026-11-06 第 9 轮】这个数字移到 core/limits.py，和 cmd_runner 共用同一个。
#   原来这里有 12000、cmd_runner 里有 30000，两刀砍在同一个输出上，
#   30000 那一刀等于白写；file_read 读满 2000 行也会被这里腰斩。
#   导入的那一行在上面（from core.limits import MAX_TOOL_OUTPUT_CHARS）。

# 【2026-11-06 第 8 轮】只读工具清单：这些工具不改磁盘文件、不启动外部进程，
# 没必要每次都弹窗打断用户。第 8 轮新加的三个文件检索工具都在这里。
# 注意 smart_context_cropper 不在此列——它会真的删掉聊天记录，属于有风险的操作。
# 【2026-11-06 第 9 轮】清单本体搬到 core/permissions.py（上面的 import 已引入），
#   这里保留名字是为了兼容：测试和其他模块仍在 from core.conversation import READ_ONLY_TOOLS。
__all__ = ["Conversation", "READ_ONLY_TOOLS"]
# ↑ 为什么需要这行？
#   READ_ONLY_TOOLS 在本文件里已经不再被直接用到（判定全交给 classify 了），
#   但它是"对外导出的名字"——test/test_conversation_loop.py 就是从这个模块 import 它的。
#   不声明 __all__ 的话，PyCharm / flake8 会把它标成"导入后未使用"（黄色波浪线）。
#   写进 __all__ 等于告诉静态检查：这是我故意留着给外面用的，别报。


_MAIN_AGENT_ONLY = frozenset({"task", "task_result", "skill", "todo_write"})



# =============================================================================
# 【2026-11-08 第 14.2 轮】把 SDK 的 tool_calls 对象转成普通字典
#
# 【为什么必须转，两个原因一个比一个硬】
#   1. 会崩。assistant 消息里的 tool_calls 来自 openai SDK，是 pydantic 对象
#      （ChatCompletionMessageFunctionToolCall）。第 13 轮加了"每条消息即时落盘"之后，
#      SessionStore 会拿 json.dumps 写文件，而它不认识 pydantic 对象：
#        TypeError: Object of type ChatCompletionMessageFunctionToolCall is not JSON serializable
#      于是**这个会话第一次真正用上工具就会中断**，而且断在"模型已经答完、
#      正要去执行工具"的那一刻——用户看到的是半截回答加一段红色堆栈。
#   2. 前后不一致。内存里是对象、从 JSONL 读回来是字典，同一份历史有两种形态。
#      第 9 轮修压缩裁剪时就为此写了一堆"字典和对象都支持"的兜底
#      （见 history_manager 的 _role / _tool_calls），每处都要两条分支。
#      在入口统一成字典，后面所有代码就只需要认一种形态。
#
# 【为什么放在 add_message 而不是 _run_one_iteration】
#   add_message 是**所有**消息进入历史的唯一入口（user / assistant / tool / system）。
#   在入口处规范化，等于给整条链路加了一道闸；在某一类消息上单独处理，
#   下次换个地方塞进对象又会漏。
# =============================================================================

def normalize_message(message):
    """把消息里的 tool_calls 对象转成字典，不需要转换时原样返回（2026-11-08 第 14.2 轮）

    参数 message：一条消息。正常是 dict；测试里也可能传别的形态，那就原样返回
                  （这个函数只负责"能转就转"，不负责类型校验）。

    返回：转换过就是**新字典**，没转换就是传入的那个对象。

    边界与取舍：
      · tool_calls 为 None 或空列表 → 原样返回，不制造一个空列表塞进去。
        为什么在意这个：空列表和 None 在 OpenAI 接口里语义不同，
        None 表示"这条消息没申请工具"，空列表则可能被当成"申请了零个"。
      · 已经是字典（从 JSONL 读回来的）→ 原样返回，不做无意义的复制。
      · **不原地修改传入的字典**。调用方（_run_one_iteration）构造完
        assistant_message 还会用它，原地改会让"存进历史的那份"和
        "调用方手里那份"悄悄变成两个版本，排查起来极难。
    """
    if not isinstance(message, dict):  # 不是字典（测试里的自定义对象）就不管
        return message

    tool_calls = message.get("tool_calls")
    if not tool_calls:  # None 或空列表：没什么可转的
        return message

    if all(isinstance(call, dict) for call in tool_calls):
        return message  # 已经是干净数据（恢复会话时就是这种），省一次复制

    normalized = dict(message)  # 浅拷贝：只替换 tool_calls 这一个字段
    normalized["tool_calls"] = [_tool_call_to_dict(call) for call in tool_calls]
    return normalized


def _tool_call_to_dict(call) -> dict:
    """把单个 tool_call 转成 OpenAI 标准字典（2026-11-08 第 14.2 轮）

    优先用 pydantic 自己的 model_dump()：它知道哪些字段该带、哪些是内部字段，
    比手写字段映射可靠（SDK 以后加字段也不会漏）。
    v2 叫 model_dump()，v1 叫 dict()，两个都试。
    都拿不到才退回手写——那时候宁可少几个字段，也不能让整条消息存不进去：
    消息存不进去等于这段对话在恢复时会缺一环，比字段不全严重得多。

    边界：model_dump() 也可能抛异常（自定义对象、字段里有不可序列化的东西），
    所以调用外面套了 try；异常一律当作"这条路走不通"，换下一种方式。
    """
    if isinstance(call, dict):  # 已经是字典，直接返回
        return call

    for method_name in ("model_dump", "dict"):  # pydantic v2 / v1
        method = getattr(call, method_name, None)
        if not callable(method):
            continue
        try:
            dumped = method()
        except Exception:
            continue  # 这条转换路径不可用，试下一条
        if isinstance(dumped, dict):
            return dumped

    # 兜底：手写三个 OpenAI 规定必有的字段。
    # 这里用 getattr 带默认值，因为 call 可能是个残缺对象（测试造的假数据）。
    function = getattr(call, "function", None)
    return {
        "id": getattr(call, "id", None),
        "type": getattr(call, "type", "function"),
        "function": {
            "name": getattr(function, "name", None),
            "arguments": getattr(function, "arguments", "") or "",
        },
    }


SUMMARY_SYSTEM_PROMPT = """你是一个对话压缩器。

用户会给你一段命令行编程助手的工作记录。请把它压缩成一段中文摘要（不超过 400 字），
供后续继续工作时参考。

必须保留的内容：
1. 用户的目标、明确要求和约束条件
2. 已经做过的关键决定，以及为什么这么决定
3. 改动过的文件路径，以及每个文件做了什么改动（新建/修改/删除）
4. 遇到过的错误和对应的解决办法
5. 还没做完的事、下一步计划、当前的待办清单
6. 用户明确表达过的偏好（比如"不要加注释""用中文回复"）

可以丢弃的内容：
寒暄、重复的试探、工具输出的具体内容（除非结论重要）、已被否决的方案细节。

只输出摘要正文，不要写"以下是摘要"之类的话。"""
# 注意上面这行开头的 "." 表示"同一个文件夹下的"，是相对导入


class Conversation:
    """
    对话总管。整个程序只会有一个（下面用了单例写法）。

    它自己不干具体活，而是当"调度员"：
      - 要发请求   → 找 _api_client
      - 要执行工具 → 找 _tool_manager
      - 要显示内容 → 找 _ui_manager
      - 要存消息   → 找 _history_manager
    """

    _instance = None  # 类属性：存放唯一实例，一开始为空
    _initialized = False  # 类属性：记录是否已初始化过
    _tool_manager = None  # 类属性：工具管理器（全程序共用一个）
    _api_client = None  # 类属性：API 客户端
    _ui_manager = None  # 类属性：界面管理器
    _history_manager = None  # 类属性：历史管理器
    _prompt_manager = None  # 类属性：提示词管理器

    def __new__(cls):
        """Singleton pattern implementation.（单例模式：保证全程序只有一个 Conversation）"""
        if cls._instance is None:  # 如果还没造过
            cls._instance = super(Conversation, cls).__new__(cls)  # 造一个存起来
        return cls._instance  # 已经造过就直接返回旧的

    def __init__(self):
        """Initialize the conversation with required managers.（把几个"管家"都创建出来）"""
        if not self._initialized:  # 只有第一次创建时才做这件事
            self._tool_manager = ToolManager()  # 建工具管理器（它会顺便去连 MCP 服务器）
            self._api_client = APIClient()  # 建 API 客户端（它会读 .env 里的配置）
            self._ui_manager = UIManager()  # 建界面管理器
            self._history_manager = HistoryManager()  # 建历史管理器
            # 【2026-12-26 第 37 轮】让历史管理器的窗口和当前主模型对齐：
            #   HistoryManager 初始化时自己会按 OPENAI_MODEL 解析；这里再同步一次，
            #   是为了处理"单例更早被别人以旧环境初始化过"的边界（测试/嵌入场景），
            #   且只有自动模式才会真的改窗口（显式 MODEL_MAX_TOKENS 不受影响）。
            self._history_manager.update_window_for_model(getattr(self._api_client, "model", ""))
            # 【2026-11-06 第 2 轮优化】把"摘要生成器"交给历史管理器：
            #   以后上下文太长需要压缩时，它会先调这个方法把旧对话总结成摘要，
            #   而不是直接把旧消息删掉（那样模型会真的忘事）。
            self._history_manager.set_summarizer(self._summarize_messages)
            # 【2026-11-09 五层压缩第 3 批】把"工具是否可重复查询"的判断函数交给历史管理器：
            #   L3 Microcompact 折叠旧工具结果时，只折叠"可重复查询"（读操作）的结果，
            #   有副作用的（写文件/跑命令）绝不折叠——否则模型会误以为重跑能无害拿回数据。
            #   这里用 lambda 包一层，把"查工具属性"这件事从 ToolManager 转交给 HistoryManager，
            #   避免 HistoryManager 直接依赖 ToolManager（那会形成循环导入）。
            self._history_manager.set_repeatable_checker(
                lambda name: self._tool_manager.is_tool_repeatable(name)
            )
            # 【2026-11-13 第 34 轮】压缩落盘回调：压完之后把"压到哪儿了"写进会话文件。
            #   不写的话，resume 读到的是压缩前的完整历史（文件是 append-only、从不重写），
            #   估算必然超标，于是每次 resume 都重新压一次、每次都真花一次摘要调用。
            #   这里只传方法引用，真正落盘发生在压缩成功那一刻——那时 self._session 已就绪。
            self._history_manager.set_compaction_writer(self._write_compaction)
            self._prompt_manager = PromptManager()  # 建提示词管理器
            # 【2026-11-07 第 13 轮】会话落盘 + Esc 打断
            self._session = None  # 当前会话的存储句柄，start_conversation 时才创建
            self._context = new_session_context()
            # 【2026-11-10 第 21 轮】"待发消息"槽位。斜杠命令 /技能名 在这里放一段
            #   已经渲染好的技能正文，_read_user_input 会把它当成用户这一句返回，
            #   于是它走正常的 add_message → 发模型流程。普通命令永远是 None。
            self._pending_input = None
            # 【2026-11-12 第 33 轮】当前工作模式（四档，见 core/modes.py）。
            #   为什么放在 Conversation 上而不是全局：
            #     它是**会话级**状态，跟着这次对话走；放模块级全局会让
            #     子 agent、/resume 的另一条会话、测试之间互相串味。
            #   为什么要给默认值：单例的 __init__ 只跑一次，测试会用 __new__
            #     造裸对象（不走 __init__），那种对象上访问它会 AttributeError。
            #     后面所有读取点都用 getattr(self, "_mode", MODE_DEFAULT) 兜底。
            self._mode = MODE_DEFAULT
            # 【第 33 轮】模式切换后"还没告诉模型"的提示。
            #   切换发生在等用户输入的时候，此刻没有请求可发；把提示存在这里，
            #   等用户真正说下一句时拼进那条 user 消息（见 _user_message）。
            #   为什么不留一条单独的 system 消息：那会让历史多一条消息、
            #   而且有些接口对连续 system 消息的处理不一致；拼进 user 消息的第二块
            #   最稳，也不影响前缀缓存（它在尾部）。
            self._mode_notice = None
            self._esc = EscWatcher()  # 监听 Esc 的后台线程（不支持的平台会自动降级）
            # 【2026-11-12 第 32 轮】hook 执行器 + SessionStart 的上下文。
            #   _hook_context 在 start_conversation 里由 SessionStart 的 stdout 填充，
            #   再由 build_system_message 拼进系统提示词末尾——放属性而不是直接改
            #   PromptManager，是因为后者是单例、被 /resume 和子 agent 共用，
            #   往里塞会话级状态会串味。
            self._hooks = HookRunner()
            self._hook_context = ""
            self._initialized = True  # 打上标记，下次不再重复创建

    @property
    def messages(self):
        """Get current messages from history manager.（取出当前这一轮对话的全部消息）"""
        return self._history_manager.get_current_messages()  # 转手问历史管理器要

    @property
    def context(self) -> AgentContext:
        if not hasattr(self, "_context"):
            self._context = current_context()
        return self._context

    @property
    def is_subagent(self) -> bool:
        return self.context.is_subagent

    @property
    def current_agent(self):
        return self.context.agent

    def add_message(self, message):
        """Add message through history manager.（往当前对话里追加一条消息）

        【第 13 轮】顺手把消息写进会话文件，这样进程被杀也不会丢上下文。
        只在主 agent 时写：子 agent 的消息属于"临时草稿"，最后只会把结论交回来，
        把它们也落盘会让会话文件里混进大量无关内容，恢复时反而干扰模型。

        【2026-11-08 第 14.2 轮】进历史前先调用 normalize_message()：
          模型的回复带着 SDK 的 tool_calls **对象**，直接落盘会抛
          TypeError: ... is not JSON serializable，把整轮对话打断（详见该函数注释）。
          这一步必须在 add_message 里做、而不是在 _run_one_iteration 里做：
          这里是所有消息进历史的唯一入口，闸口只有一道才不会漏。
        """
        message = normalize_message(message)  # 转成可序列化的纯数据
        self._history_manager.add_message(message)  # 转手交给历史管理器

        # 【2026-11-10 第 21.7 轮】会话文件**懒创建**：第一条"真正发给模型的消息"出现时才落盘。
        #   改前：启动（或 /clear）就立刻建 JSONL——用户开 thinker 看一眼 /cost 就退出，
        #   也会留下一个只有 header + system 的空会话文件，/resume 列表被这种空壳填满。
        #   现在的口径：**系统提示词只进内存**；斜杠命令不进历史、自然也不建文件；
        #   第一条 user / assistant / tool 消息出现时，才把"header + 系统提示词 +
        #   到目前为止的全部消息"一次性写进新文件。
        #   为什么把整页一起补写而不是只写当前这条：文件格式约定是
        #   "header 行 + 按顺序的消息行"，漏掉 system 行的话 --continue 恢复时
        #   就少了系统提示词的占位（恢复逻辑会替换 system，但格式上得有这一行）。
        #   为什么子 agent 不触发创建：它们不落盘（见下面的 is_subagent 判断），
        #   而且子 agent 运行的前提是主对话已经有用户消息了。
        session = getattr(self, "_session", None)
        if session is None and not self.is_subagent and message.get("role") != "system":
            try:
                self._session = SessionStore.create(
                    cwd=os.getcwd(),
                    model=getattr(self._api_client, "model", "") or "",
                    messages=self.messages,
                )
            except (OSError, ValueError) as exc:
                self._ui_manager.print_warning(f"无法新建会话存档：{exc}。对话仍在内存中，下条消息将重试。")
            return  # 这条消息已经随 create 写进去了，再 append 就重复了
        # 【第 13 轮】用 getattr 兜底而不是直接 self._session：
        #   单例的 __init__ 只在第一次执行，某些测试/子 agent 场景下对象是先 __new__ 出来的，
        #   属性可能还没被赋值。用 getattr 拿默认值，比依赖初始化顺序更稳。
        session = getattr(self, "_session", None)
        if session is not None and not self.is_subagent:
            session.append_message(message)  # 追加一行到 JSONL

    def build_system_message(self) -> dict:
        """造一条系统消息（2026-11-07 第 14 轮抽出）

        为什么抽出来：新建会话、`--continue` 恢复、`/resume` 切会话，三处都要造它。
        原来只有第一处有，另外两处得各自复制一遍字典字面量——
        系统提示词的包装结构一旦变（比如以后要加图片块），复制的那两处必然漏改。

        【2026-11-12 第 32 轮】末尾追加 SessionStart hook 的输出。
          为什么接在最后、而不是塞进 PromptManager：
            ① PromptManager 是单例，被 /resume 和子 agent 共用，往里放会话级状态会串味；
            ② 环境信息本来就该排在提示词尾部（第 11 轮的判断），hook 的 git status /
               待办列表正好属于同一类"本轮环境"，接在后面读起来是连贯的。
          没有 hook 输出时（绝大多数人）拼接结果和以前一字不差。
        """
        prompt = self._prompt_manager.get_system_prompt()
        if getattr(self, "_hook_context", ""):
            prompt = f"{prompt}\n\n## 会话启动时注入的信息（hook 生成）\n{self._hook_context}"

        return {
            "role": "system",  # system 表示"系统设定"，是给模型看的规则，用户一般看不到
            "content": [
                # content 用列表而不是字符串：以后可以塞图片、文件等不同类型的内容块
                {"type": "text", "text": prompt}
            ],
        }

    def _load_session_into_history(self, path):
        """把某个会话文件的内容装进当前历史（2026-11-07 第 14 轮抽出）

        返回 (恢复的消息条数, 估算 token 数)。

        启动时的 `--continue` 和运行中的 `/resume` 走的是同一段逻辑：
          读文件 → 换消息列表 → 补用量账本 → 换会话句柄。
        四步缺一不可，尤其是"补用量账本"——第 13.1 轮就是漏了它，
        恢复长会话后第一次请求会绕过压缩直接 400。

        为什么不用「清空再逐条 append」：
          append 会走 add_message，进而触发会话落盘。
          恢复时把从文件读出来的消息再写回同一个文件，等于每条都存两遍，
          文件会越滚越大。直接替换列表就绕过了这条路径。
        """
        if self.is_subagent:
            raise RuntimeError("子任务不能切换主会话。")
        store, restored = SessionStore.open_for_resume(path)
        todos = restored_todos(restored)
        messages = [self.build_system_message()] + restored
        estimated = self._history_manager.seed_usage_from_messages(messages)
        self._cancel_background()
        self._history_manager.messages_history[-1] = messages
        self._session = store
        self._context = new_session_context(todos)
        self._pending_input = None
        return len(restored), estimated

    def reset_conversation(self):
        """清空当前上下文，并换一个新的会话文件（2026-11-08 第 14.5 轮新增）

        返回 (旧会话文件路径, 新会话文件路径)。旧的可能为 None（还没建过会话）。

        【为什么"清空"必须同时换会话文件】
          只把内存里这一页清掉的话，旧内容仍然躺在 JSONL 里。
          用户下次 `--continue`（或用 /resume 选中它），那些"已经清掉"的对话
          会原样回来——他会认为命令没生效，而且完全没法察觉
          是"清了内存、文件还在"。
          换成新文件之后两条路都不丢：新会话从零开始，旧文件完整保留，
          想回去随时 /resume。

        【为什么用 add_message 放回 system，而不是直接拼一行】
          add_message 会同时写历史和落盘，复用它就顺带享受了 normalize_message
          那一层处理，不必再多写一份"怎么序列化"的逻辑。

        【为什么最后要重算用量】
          清空前账本记的是"十几条消息、8000 token"，清空后如果不改，
          /cost 和状态行会继续显示那个数字，用户会以为没清干净。
          这里用和恢复会话同一个估算函数，保证两处口径一致。
        """
        if self.is_subagent:
            raise RuntimeError("子任务不能清空主会话。")
        self._cancel_background()
        old_path = getattr(getattr(self, "_session", None), "path", None)

        # 【第 21.7 轮】不再立刻建新文件，和启动时一样懒创建：
        #   用户 /clear 之后可能又只敲了个 /cost 就退出，立刻建文件同样会留下空壳。
        #   self._session 置 None 之后，第一条真正的消息会走 add_message 里的
        #   懒创建分支，把 system + 那条消息一起写进新文件。
        self._session = None

        self._context = new_session_context()
        self._pending_input = None
        self._history_manager.messages_history[-1] = []  # 清空当前这一页
        self.add_message(self.build_system_message())  # 重新放回系统提示词（只进内存）
        self._history_manager.seed_usage_from_messages(self.messages)  # 重算占用

        # 第二个返回值可能是 None：还没有新文件（懒创建）。
        #   调用方（cmd_clear）要按 None 单独提示，不能直接 .name。
        return old_path, None

    async def _read_user_input(self) -> str:
        """读一行用户输入；如果是斜杠命令，本地处理完继续等（2026-11-07 第 14 轮新增）

        为什么要收成一个方法，而不是三个调用点各写一遍：
          主 agent 有三处会等输入——开场、Esc 中断之后、一轮说完之后。
          三处各写一遍判断，将来加第四处必然漏；收在这里，
          "命令对所有用户输入都生效"就是结构上保证的，不靠人记得。

        为什么命令处理完要接着 while，而不是直接返回一个空串：
          `/cost` 打完用户当然还要继续说下一句。返回空串当用户消息的话，
          模型会收到一条空消息，还要为它付一次输入费用——而这条命令
          问的偏偏是"我花了多少钱"。

        子 agent 不走这里：它们不读用户输入（子任务结束时主循环直接返回）。
        这里保留一个兜底判断，是为了将来万一有别的地方调用。

        【第 21 轮】多了一个 pending 分支：技能的斜杠命令（/pdf a.pdf）在 handler 里
          把渲染好的正文放进"待发消息"槽位，这里取出来当成用户这一句返回。
          为什么放在 handle_command 之后、add_message 之前：
            · 之后：只有命令 handler 会写 pending，普通命令的 pending 永远是 None，
              所以"斜杠命令不进历史、不计费"的规矩一字不变（第 14 轮）；
            · 之前：返回的这段话会走正常流程被 add_message 记进历史、发给模型——
              这正是技能想要的效果（"我说了这段要求"）。
          为什么不走"先让模型调一次 skill 工具"：
            用户是主动点名的，语义上就是"我说了这段要求"；而且那样要多花一次
            往返（模型先决定调工具、再看着正文干活），白付一次输入。
        """
        while True:
            # 【第 16 轮】把补全源传进去：用户敲 "/" 之后按 Tab，就能把命令名补全。
            #   传 None 的调用点（授权提问、选会话编号）不受影响，仍然走老路。
            text = await self._ui_manager.get_user_input(completer=self._complete_command)
            if not is_command(text) or self.is_subagent:
                return text
            await handle_command(text, self)  # 处理完继续循环，等用户真正想说的话

            # 【第 21 轮】技能命令会在这里留下待发正文。取出即清空（见 take_pending_input），
            #   所以同一段正文不可能被发两次、也不会串到下一句输入上。
            pending = self.take_pending_input()
            if pending:
                return pending  # 当成用户这一句，正常进历史

    def set_pending_input(self, text: str) -> None:
        """放一段"等着被当成用户输入"的文字（2026-11-10 第 21 轮新增）

        谁会用：技能的斜杠命令 handler。它把渲染好的技能正文放进来，
        让主循环把它当成用户这一句处理，而不是自己直接去调模型
        （那样会绕过 add_message，这段话就不在历史里了，下一轮模型会"忘了自己读过"）。

        为什么只留一个槽位、后写覆盖先写：
          一次输入只可能触发一条命令，两条命令同时写 pending 是不可能的。
          用列表反而会引出"要不要按顺序发、发完要不要清空"这些没必要的分支。
        """
        self._pending_input = text

    # =========================================================================
    # 【2026-11-12 第 33 轮】工作模式：状态、切换、以及"什么时候告诉模型"
    #
    # 为什么这一组方法直接放在 Conversation 上、不另做一个 ModeManager：
    #   模式的全部状态就是一个字符串 + 一个待发提示，没有任何需要封装的资源。
    #   多一个单例只会多一处"初始化时序"的坑（项目里已经有四个单例了），
    #   而它需要读写的东西（_ui_manager、历史注入点）本来就在 Conversation 手里。
    # =========================================================================

    @property
    def mode(self) -> str:
        """当前工作模式（2026-11-12 第 33 轮新增）

        用 getattr 兜底的理由见 __init__ 里 _mode 的注释：
        测试可能先 __new__ 造裸对象、不走 __init__，那种对象上没有这个属性。
        返回默认档是安全方向——问得最多的那一档。
        """
        if hasattr(self, "_parent"):
            return self._parent.mode
        return getattr(self, "_mode", MODE_DEFAULT)

    def set_mode(self, raw) -> tuple:
        """切换工作模式（2026-11-12 第 33 轮新增；33.3 轮去掉 announce）

        返回 (是否切换成功, 给用户看的一句话)。失败时成功标志为 False，
        调用方据此决定要不要列出可选模式——这里不打印错误，因为
        `/mode`、启动参数、快捷键三个入口的错误文案不该一模一样。

        为什么没有 announce 了：第 33 轮它控制"切换时要不要打一行/刷底栏"，
        而现在底栏不显示模式、`/mode` 又自己负责打印那一行状态，
        两条路都不需要 set_mode 亲自往屏幕上写东西。留着一个"什么也不做"的
        参数，只会让调用方以为它还在起作用。

        为什么切换时还要写 _mode_notice：
          切换发生在等用户输入的时候，此刻没有请求在飞。
          模型要到用户说下一句才知道模式变了——那时 _user_message 会把
          这段提示拼进同一条消息。不这么做的话，模型会拿着旧模式的认知
          继续干活（最典型的是 plan 切回 accept 之后，它还在问"要不要我动手"）。
        """
        name = normalize_mode(raw)
        if name is None:
            return False, f"未知模式：{raw}"

        if name == self.mode:
            # 已经是这一档：仍然返回一行状态，让快捷键路径把它刷在输入行上方。
            # 为什么不返回"已经是计划模式，没有变化"：那是一句日志，
            # 连按到循环回原档时会多出一行噪音；状态行覆盖同一行，视觉上没变化。
            return True, status_line(name)

        self._mode = name
        self._mode_notice = mode_reminder(name)

        # 【第 33.3 轮】切换只做两件事：更新状态、把新档位告诉输入层（供状态行上色）。
        #   屏幕上那句话由调用方决定怎么显示——/mode 用 print_mode_status 打一行，
        #   快捷键交给 LineEditor 原地覆盖。set_mode 不再碰界面。
        message = status_line(name)
        self._ui_manager.set_mode_state(name)
        return True, message

    def cycle_mode(self) -> tuple:
        """按 Shift+Tab 的顺序切到下一档（2026-11-12 第 33 轮新增）

        顺序由 core/modes.py 的 MODE_SPECS 决定（default → plan → accept → auto），
        这里不重复写一遍——两处各写一份顺序，加第五档时必然漏一处。
        """
        return self.set_mode(cycle_mode(self.mode))

    def _cycle_mode_from_key(self) -> tuple:
        """快捷键按下时的回调（2026-11-12 第 33 轮新增）

        为什么单独包一层、不把 set_mode 直接交给 UI：
          set_mode 只改状态、不打印，但"这一行由谁画"必须由调用方决定。
          快捷键这条路上光标还停在输入行中间，只有 LineEditor 知道当前屏幕状态
          （它会"清行 → 打提示 → 重画输入行"）。包一层把这个入口显式标出来，
          以后再加"从别的地方切模式"时，能一眼看到这里还有一条专用通道。
        """
        return self.cycle_mode()

    def _user_message(self, text: str) -> dict:
        """构造一条用户消息，必要时把"模式已切换"的提示拼在后面（第 33 轮新增）

        为什么把提示作为**第二个内容块**，而不是直接改用户输入的文字：
          用户看到的必须是他自己说的话；模型可以多看到一块"当前模式"。
          分块之后，将来要拆、要换成 system 消息，都只是改这里一处。

        为什么提示放在用户文字**后面**：
          模型是按顺序读的，"用户让我做 X，当前模式是 plan"读起来是
          "这条要求受这个约束"；反过来会变成"模式是 plan，然后用户让我做 X"，
          约束容易被当成背景信息忽略掉。

        为什么取出即清空：和 _pending_input 同一个理由——同一条提示只该发一次。
        忘了清会让之后每一轮都白带一段文字，还重复计费。
        """
        content = [{"type": "text", "text": text}]
        notice = getattr(self, "_mode_notice", None)
        if notice:
            content.append({"type": "text", "text": notice})
            self._mode_notice = None
        return {"role": "user", "content": content}

    def take_pending_input(self):

        """取出待发消息，**取出即清空**；没有就返回 None（2026-11-10 第 21 轮新增）

        为什么取出就清空，而不是让调用方自己清：
          这里最容易出的 bug 是"忘了清"，后果是同一段技能正文被重复当成用户消息，
          每一轮都白发一次、还重复计费。把清空和取出绑在同一个动作里，
          调用方就没有机会写错。

        为什么用 getattr 拿默认值：
          Conversation 是单例，测试和子 agent 场景会先 __new__ 造裸对象、不走 __init__，
          那种对象上没有 _pending_input。返回 None 等于"没有待发消息"，是安全方向。
        """
        pending = getattr(self, "_pending_input", None)
        self._pending_input = None
        return pending

    @staticmethod
    def _complete_command(text: str) -> list:
        """给 Tab 补全提供候选（2026-11-08 第 16 轮新增）

        只补**命令名**，不补参数。三个判断：

          1. 不是 "/" 开头 → 没有候选。正常对话按 Tab 不该有任何反应。
          2. 已经有空格 → 没有候选。说明用户已经在写参数了
             （比如 `/memory 笔记.md`），这时候还弹出命令名列表只会碍事。
          3. 其余 → 把注册表里所有命令名列出来。

        为什么直接用 REGISTRY 而不另外维护一份清单：
          第 14 轮起命令都登记在 REGISTRY 里，`/help` 也是遍历它生成的。
          另写一份"补全用的命令名清单"，等于同一件事维护两处——
          新增命令时一定会漏更新，然后在补全里消失，而且没人会想到是这里的问题。

        为什么返回"完整候选"而不是"前缀匹配的结果"：
          过滤和补全的逻辑统一交给 LineEditor.resolve_completion，
          这里只回答"有哪些可能"。职责分开，测试也好写（纯函数，不用碰键盘）。
        """
        if not text.startswith("/") or " " in text:
            return []
        return ["/" + name for name in sorted(REGISTRY)]

    # =========================================================================
    # 【第 32 轮】hook 的四个触发点集中在这里，方便对照 settings.json 的事件名。
    #   刻意不散落在各处：以后加 Stop / UserPromptSubmit 时，
    #   "一共支持哪些事件"应该能在一屏里数清楚。

    def _hook_payload(self, event: str, tool_name: str = None, tool_input: dict = None) -> dict:
        """拼出 hook 子进程的 stdin 内容（字段名对齐 Claude Code）

        session_id 可能为空串：第 21.7 轮起会话文件是懒创建的，
        全新启动、还没发过消息时 self._session 是 None。
        空串比省略这个键更好——脚本里写 data["session_id"] 不会 KeyError。
        """
        session_id = getattr(self._session, "id", "") if self._session is not None else ""
        payload = {
            "session_id": session_id or "",
            "cwd": os.getcwd(),
            "hook_event_name": event,
        }
        if tool_name is not None:
            payload["tool_name"] = tool_name
            payload["tool_input"] = tool_input or {}
        return payload

    def _report_hook_problems(self, outcome) -> None:
        """把加载期问题和运行期错误打出来（只在不影响流程时用）

        为什么统一走 print_warning 而不是静默：hook 最气人的失败方式就是"配了没生效"。
        用户没有任何反馈，只能怀疑自己写错了事件名 / 放错了文件。
        """
        for note in outcome.errors:
            self._ui_manager.print_warning(f"[hooks] {note}")

    async def _run_session_start_hooks(self) -> None:
        """SessionStart：在系统提示词造出来之前跑，stdout 进上下文（第 32 轮新增）

        为什么 SessionStart 不能阻断启动：
          它的定位是"给模型塞点环境信息"。exit 2 在 Claude Code 里也只是把 stderr
          给用户看。为一条取 git status 的脚本拒绝启动整个 CLI，是本末倒置。
        """
        # 加载期的问题（未知事件名、JSON 写坏）在这里报一次就清掉。
        # 不清的话，/resume 之后重建系统提示词时会再刷一遍，看起来像新问题。
        for note in self._hooks.notes:
            self._ui_manager.print_warning(f"[hooks] {note}")
        self._hooks.notes.clear()

        # 【第 32 轮】配了 hook 就报一行。hook 是典型的"配了却看不见"的功能：
        #   SessionStart 的输出进系统提示词（不打印），PreToolUse 平时也不出声，
        #   用户唯一能感知的时刻是"被拦了一次"。没有这一行，他只能怀疑配置没读到。
        #   和技能那行提示（_print_skill_hint）是同一个理由：功能做得再好，
        #   不写在用户会看的地方等于没做。
        if self._hooks.specs:
            self._ui_manager.print_info(
                f"已加载 {len(self._hooks.specs)} 个 hook（{self._hooks.settings_path}）"
            )

        outcome = await self._hooks.run_event(
            "SessionStart", self._hook_payload("SessionStart")
        )
        self._hook_context = outcome.context  # 由 build_system_message 拼进提示词
        self._report_hook_problems(outcome)
        if outcome.blocked:
            # 脚本写了 exit 2：不拦启动，但要让人知道这句话没被当成"环境信息"
            self._ui_manager.print_warning(f"[hooks] SessionStart 返回了阻断信号，已忽略：{outcome.reason}")

    async def _pre_tool_hooks(self, tool_name: str, tool_input: dict):
        """PreToolUse：返回拒绝原因（None 表示放行）（第 32 轮新增）

        调用时机是"权限确认之前"：用户按下同意之后才被告知"hook 不让干"，
        那一次确认就白点了。放前面还有个好处——被 hook 拦掉的调用
        根本不会出现高危提示，屏幕上更干净。
        """
        outcome = await self._hooks.run_event(
            "PreToolUse", self._hook_payload("PreToolUse", tool_name, tool_input), tool_name=tool_name
        )
        self._report_hook_problems(outcome)
        if outcome.blocked:
            return outcome.reason or f"PreToolUse hook 拒绝了 {tool_name}"
        return None

    async def _post_tool_hooks(self, tool_name: str, tool_input: dict, result):
        """PostToolUse：工具成功执行之后跑（第 32 轮新增）

        返回"要追加到工具结果末尾的文本"（没有就是空串）。
        为什么追加而不是替换结果：PostToolUse 的典型用途是格式化 / 记日志 / 提醒，
        把工具真正返回的内容换掉，模型就看不到它要的数据了。
        （要让 hook 改写结果，用 Claude Code 的 updatedInput/decision 那套，P3 再说。）
        """
        outcome = await self._hooks.run_event(
            "PostToolUse",
            self._hook_payload("PostToolUse", tool_name, tool_input),
            tool_name=tool_name,
        )
        self._report_hook_problems(outcome)
        if outcome.blocked:
            # PostToolUse 的 exit 2 语义：工具已经跑完了，拦不住，只能把话带给模型
            return f"\n\n[PostToolUse hook] {outcome.reason}"
        return f"\n\n[PostToolUse hook] {outcome.context}" if outcome.context else ""

    async def _run_session_end_hooks(self) -> None:
        """SessionEnd：退出前跑（第 32 轮新增）

        放在 shutdown 的最前面、并且自己兜住异常：
        后面还要关 MCP 进程，一条清理脚本抛错不能把"关连接"也拖下水。
        """
        try:
            outcome = await self._hooks.run_event(
                "SessionEnd", self._hook_payload("SessionEnd")
            )
            self._report_hook_problems(outcome)
        except Exception as error:  # 退出路径上任何异常都不该冒泡（已经在 finally 里了）
            self._ui_manager.print_warning(f"[hooks] SessionEnd 执行异常：{type(error).__name__}: {error}")

    async def start_conversation(self, resume_path=None):
        """Start a new conversation.（开始一次全新的对话：这是用户按下回车后的第一步）

        参数 resume_path（第 13 轮新增）：
          传了会话文件路径 → 恢复那次对话，接着聊；
          传 None → 全新开始。
        """
        # 【第 12 轮】先把记忆目录建出来。
        #   为什么要在这里做：模型第一次想写记忆时，如果目录不存在，
        #   file_write 可能因为"父目录不存在"失败，那次记忆就丢了。
        #   提前建成空目录，写入路径就永远是通的。exist_ok=True，重复调用无副作用。
        from core.auto_memory import ensure_dir as ensure_memory_dir

        ensure_memory_dir()

        # 【2026-11-12 第 33 轮】把模式相关的两个钩子交给输入层：
        #   · cycler：快捷键按下时调用，负责真正切档并返回提示文案；
        #   · state ：当前档位，底栏用它决定显示什么名字、什么颜色。
        # 每次 start_conversation 都设一遍是幂等的（/resume 会再进来一次），
        # 代价是两次属性赋值，换来的是"任何进入对话的路径都保证钩子已就位"。
        self._ui_manager.set_mode_cycler(self._cycle_mode_from_key)
        self._ui_manager.set_mode_state(self.mode)

        # 【第 32 轮】SessionStart 必须在 build_system_message 之前：
        #   它的 stdout 要拼进系统提示词，晚一步这一轮就少了那段环境信息。
        await self._run_session_start_hooks()

        # Initialize with system message
        # 【第 14 轮】改成调用 build_system_message()：恢复会话、/resume 切会话也要造它，
        #   三处共用一份，包装结构变了才不用改三遍。
        # 【第 13 轮】建立会话存储。
        #   恢复时直接续写**原来那个文件**，而不是新建一个——这样一次对话
        #   从头到尾都在同一个 JSONL 里，翻起来是连续的，也不会重复存旧消息。
        if resume_path:
            # 【第 14 轮】整段抽进 _load_session_into_history()：
            #   运行中的 /resume 用的是同一份逻辑。两处各写一遍的话，
            #   第 13.1 轮补的那个"用量估算"迟早只补在一处。
            count, estimated_tokens = self._load_session_into_history(resume_path)
            self._ui_manager.print_info(
                f"已恢复上次会话：{count} 条消息"
                f"（按字符估算上下文约 {estimated_tokens:,} token）"
            )
        else:
            # 【第 21.7 轮】启动时**不再立刻建会话文件**（懒创建）。
            #   改前这里就 SessionStore.create(...)：用户开 thinker 看一眼 /cost 就退出，
            #   也会留下一个空会话文件，/resume 列表被这种空壳填满。
            #   现在 self._session 保持 None，第一条真正发给模型的消息
            #   （add_message 里的懒创建分支）才落盘；系统提示词只进内存。
            #   为什么 system 也不写：它每轮都由 build_system_message 重新生成
            #   （日期/目录会变），落盘的意义只在"文件格式上有这一行"，
            #   那件事由懒创建时的 messages=self.messages 一次性补齐。
            self.reset_conversation()  # 把系统提示词放进消息列表（永远排在最前面）

        # 【第 14 轮】走 _read_user_input：斜杠命令在这里被截下，不进历史、不发模型
        user_input = await self._read_user_input()
        # 【第 33 轮】改走 _user_message：模式切换后的提示要拼进这条消息。
        #   为什么不在上面直接改 user_input：用户看到的和模型看到的应该分开处理。
        self.add_message(self._user_message(user_input))  # 放进消息列表

        try:  # 开始试：后面的整个对话循环都可能出错
            await self._recursive_message_handling()  # 进入主循环（下文详解）
        except Exception as e:  # 如果循环里出现任何没被处理的错误
            self._ui_manager.print_error(f"发生系统错误：{e}")  # 在界面上报个错
            traceback.print_exc()  # 再把完整的错误现场打印出来，方便定位问题

    @contextmanager
    def _task_scope(self, agent):
        """串行切换工具状态、模型、权限和历史页。共享 API 客户端的累计费用。"""
        parent = self.context
        child = AgentContext.child(agent)
        self._context = child
        try:
            with child.activate(), self._history_manager.task_page(child.model):
                yield child
        finally:
            self._context = parent

    async def start_task(self, task_system_prompt: str = None, user_input: str = "", agent=None) -> str:
        """子任务只交回最终回复，取消、失败和初始化异常都由同一作用域收尾。"""
        if self.is_subagent:
            return ToolFailure("子任务不能再次派发任务。")
        try:
            with self._task_scope(agent) as child:
                if agent is not None:
                    from tools.subagent.agent_spec import build_system_prompt
                    task_system_prompt = build_system_prompt(agent)
                self.add_message({"role": "system", "content": [{"type": "text", "text": task_system_prompt}]})
                self.add_message({"role": "user", "content": [{"type": "text", "text": user_input}]})
                await self._recursive_message_handling()
                if child.interrupted:
                    return ToolResult("用户已中断子任务（Esc）。", "cancelled")
                messages = self._history_manager.messages_history[-1]
                if not messages or messages[-1].get("role") != "assistant":
                    return ToolFailure("子任务未返回助手回复。")
                return message_text(messages[-1])
        except Exception as e:
            self._ui_manager.print_error(f"执行子任务时发生系统错误：{e}")
            traceback.print_exc()
            return ToolFailure(f"子任务执行失败：{e}")

    async def _recursive_message_handling(self):
        """主循环驱动器（2026-11-06 第 8 轮重写）

        原来整个方法是"自己调自己"的递归：每用一次工具、每等一次用户输入，
        调用栈就厚一层。Python 默认递归上限是 1000（本机实测），
        一次长任务跑上几百轮就会抛 RecursionError，而且异常冒到最外层
        会被 start_conversation 捕获成"发生系统错误"，整个对话直接结束。

        现在改成 while：每一轮交给 _run_one_iteration() 干完
        "问模型一次 + 处理工具结果"，由它决定还要不要继续转：
          返回 True  → 还有后续（工具结果要再问、或要等用户下一句）
          返回 False → 这一页该收尾（子 agent 交差、请求彻底失败）

        栈深度始终只有一层，跑多少轮都不会涨；异常也照样往上冒，
        和原来的捕获行为一致。

        为什么保留这个老名字？start_conversation / start_task 都调它，
        改名要牵动多处；而且它确实还是"整个对话的心跳"。
        """
        while True:
            should_continue = await self._run_one_iteration()  # 跑一轮
            if not should_continue:  # 该收尾了
                return

    def _save_partial_response(self, content, reason):
        """主会话保留用户已经看到的片段。子任务交给 start_task 的失败分支收尾。"""
        if content and content.strip() and not self.is_subagent:
            self.add_message({"role": "assistant", "content": content + f"\n\n[{reason}]"})

    def _background_active(self):
        return not self.is_subagent and any(
            job.handle.record.ended_at is None for job in self.context.background_tasks.values()
        )

    async def _live_chunks(self, iterator, esc):
        if self._background_active():
            from core.background import parent_chunks

            chunks = parent_chunks(iterator, esc, self._foreground_scheduler)
            try:
                async for chunk in chunks:
                    yield chunk
            finally:
                await chunks.aclose()
        else:
            for chunk in iter_stream_with_esc(iterator, esc):
                yield chunk

    async def _run_one_iteration(self) -> bool:
        """单层迭代：问模型一次 → 处理它的回答（2026-11-06 第 8 轮从递归体拆出）

        流程：
          1. 看看上下文是不是太长了，太长就先压缩
          2. 把消息 + 工具清单打包，发给模型
          3. 模型边想边说，界面边收边显示
          4. 如果模型说要调工具 → 执行工具 → 把结果塞回消息列表 → 返回 True 让外层再转一圈
          5. 如果模型没调工具 → 这一轮说完了 → 等用户下一句话 → 同样返回 True

        返回值含义见 _recursive_message_handling 的说明。
        """

        tools = await self._get_available_tools()
        try:
            messages = await self._prepare_messages(tools)
        except ContextLimitError as error:
            self._ui_manager.print_error(str(error))
            return False
        request = {"messages": messages, "tools": tools}

        # 【第 18 轮】子 agent 可以自带模型（md 里写 model: xxx）。
        #   为什么不直接改 self._api_client.model：那是全局状态，子 agent 结束后
        #   还得改回来，一旦中途异常就永久改了主 agent 的模型。
        #   走 request 字段是"只对这一轮生效"，天然没有还原问题。
        #   APIClient 那边已改成"request 里有就用 request 的"（见 get_completion_stream）。
        if self.context.model:
            request["model"] = self.context.model

        full_content = ""
        display_started = False
        try:
            stream_generator = self._api_client.get_completion_stream(request)  # 拿到数据流

            response_message = None
            token_usage = None
            iterator = iter(stream_generator)

            # Start streaming display
            self._ui_manager.start_stream_display()
            display_started = True

            # 【第 13 轮】开始监听 Esc。
            #   放 start() 之前先 reset()：上一轮可能按过 Esc，标志不清会让这一轮
            #   刚开始就被判成"已中断"。
            #   try/finally 保证无论怎么退出（正常读完、中断、抛异常）都会 stop，
            #   否则监听线程会活到下一次 start，和新线程抢键盘。
            esc = getattr(self, "_esc", None)  # 兜底：没初始化过就当没有 Esc 打断
            if esc is not None:
                esc.reset()
                esc.start()
            interrupted = False  # 这一轮是不是被用户打断的

            # Process streaming response
            try:
                # 【第 18.7 轮】改走 iter_stream_with_esc：读流的活交给后台线程，
                #   这里每 50ms 醒一次先看 Esc 再看队列。
                #   改前是 `for chunk in iterator` + 循环体内检查 Esc——模型思考时
                #   （首字节还没到）循环体一次都不执行，那 11 秒里按 Esc 完全没反应。
                chunks = self._live_chunks(iterator, esc)
                async for chunk in chunks:
                    # 【第 28 轮】先处理"思考心跳"。
                    #   推理模型在开口前可能想几分钟，这期间 content 一直是空的。
                    #   原来这类 chunk 在 api_client 里被静默丢掉，界面完全不知道
                    #   网络还在传数据，只能干等——用户看到的就是"光标在闪、像死机"。
                    #   现在把字数转给界面，让 spinner 那行的数字持续上涨。
                    #   注意它不能进 full_content：思考内容一旦被当成"模型说过的话"
                    #   存进历史，下一轮会连内心独白一起发回去，上下文暴涨。
                    if isinstance(chunk, ThinkingChunk):
                        self._ui_manager.note_thinking(chunk.chars)
                        continue
                    # 【第 30 轮】工具参数生成阶段的心跳。
                    #   模型说完"我继续改 effects.js"之后，可能还要好几秒才把
                    #   file_edit 的参数吐完；这段时间 api_client 只往本地拼参数、
                    #   不产出正文，而 spinner 已经在第一个正文字到达时被停掉，
                    #   屏幕上一动不动，看起来就是卡死。把"参数又长了一截"转给
                    #   界面，让它在正文下方单独一行画心跳。
                    #   同样必须 continue：它不是文字，绝不能进 full_content / 历史，
                    #   否则工具参数会被当成"模型说过的话"，下一轮原样发回去。
                    if isinstance(chunk, ToolCallChunk):
                        self._ui_manager.note_tool_call(chunk.chars)
                        continue
                    if isinstance(chunk, str):  # 情况一：这是一小段文字
                        # This is content chunk
                        full_content += chunk  # 拼到总文字上
                        self._ui_manager.print_streaming_content(chunk)  # 立刻显示出来
                    elif hasattr(chunk, 'role') and chunk.role == 'assistant':  # 情况二：这是最后那条完整消息
                        # This is the final message object (ChatCompletionMessage)
                        response_message = chunk  # 存起来
                        # Extract usage information if present
                        if hasattr(chunk, 'usage') and chunk.usage:  # 如果它带着用量
                            token_usage = chunk.usage  # 记下来
                        break  # 已经拿到完整消息了，后面的不用再读，跳出循环
            except StreamInterrupted:
                # 【第 18.7 轮】Esc 打断走这里，不再在循环体里 break。
                #   为什么用异常：打断可能发生在"还没收到任何数据"的时候，
                #   那时根本没有循环体可执行，只能在等的地方抛出来。
                #   已经输出的半截内容保留（下面 interrupted 分支统一处理）。
                interrupted = True
            finally:
                if esc is not None:
                    esc.stop()  # 收掉监听线程
                await chunks.aclose()
            if not interrupted and response_message is None:
                raise StreamReadError("响应流提前结束，缺少最终消息")
            done = not interrupted and response_message.completion_status in ("stop", "tool_calls")
            display_started = False
            self._ui_manager.stop_stream_display(show_done=done)

            # 【第 13 轮】被中断：保住已经说出来的部分，然后直接问用户下一步。
            if interrupted:
                text = full_content.strip()
                if text:  # 已经输出过内容才存，一个字都没说就没什么好留的
                    # 标上 [已中断]：模型下次读历史时能看出"这条是被打断的半截话"，
                    # 不会误以为那就是它的完整回答。
                    self.add_message({
                        "role": "assistant",
                        "content": [{"type": "text", "text": f"{text}\n\n[用户中断]"}],
                    })
                if self.is_subagent:
                    self.context.interrupted = True
                    return False
                self._ui_manager.print_info("已中断（Esc）。直接说你想怎么改。")
                # 主 agent：等用户下一句话。这里手动走一遍"等输入"的流程，
                # 而不是 return True 让外层再转一圈——那样会立刻又去请求模型，
                # 用户根本没机会改口。
                user_input = await self._read_user_input()  # 【第 14 轮】命令也在这里截
                # 【第 33 轮】同样走 _user_message：中断这条路上切换过模式也要告知模型
                self.add_message(self._user_message(user_input))
                return True

        except Exception as error:
            if display_started:
                self._ui_manager.stop_stream_display(show_done=False)
            if not isinstance(error, StreamReadError) or not error.allow_fallback or full_content:
                label = str(error) if isinstance(error, StreamReadError) else f"本地处理失败（{type(error).__name__}）"
                self._ui_manager.print_error(label)
                self._save_partial_response(full_content, "回复中断")
                return False

            self._ui_manager.print_info("接口拒绝流式参数，改用普通请求一次。")
            try:
                operation = partial(self._api_client.get_completion, request, fallback=True)
                if self._background_active():
                    response_message, token_usage = await self._foreground_scheduler.parent_request(operation)
                else:
                    response_message, token_usage = await asyncio.to_thread(operation)
                if response_message.content:
                    self._ui_manager.print_assistant_message(response_message.content)
            except Exception as fallback_error:
                self._ui_manager.print_error(f"普通请求失败（{type(fallback_error).__name__}）")
                return False

        # 客户端统一累计费用。两条路径在这里更新一次当前历史页。
        if token_usage is not None:
            self._history_manager.update_token_usage(token_usage)
        reason = response_message.completion_status
        if reason not in ("stop", "tool_calls"):
            detail = {
                "length": "达到输出长度上限",
                "content_filter": "服务过滤了回复",
                "missing_finish_reason": "缺少结束标志",
                "incomplete_tool_calls": "工具调用不完整",
            }.get(reason, "未识别的结束标志")
            self._ui_manager.print_error(f"回复未完成（{reason}），{detail}。已停止本轮处理。")
            self._save_partial_response(response_message.content, detail)
            return False

        # Add response to message history through history manager
        assistant_message = {
            "role": "assistant",  # 这是模型自己说的话，要存进历史
            "content": response_message.content,  # 它说的文字内容
            "tool_calls": response_message.tool_calls if hasattr(response_message, 'tool_calls') and response_message.tool_calls else None
            # 它提出的工具申请（没有就是 None）
            # 这行的意思：如果有 tool_calls 且不为空，就存下来；否则存 None
        }
        self.add_message(assistant_message)  # 存进历史

        # 等整批工具回执写完，在下一次实际发送前统一判断预算。
        # Handle tool calls
        if hasattr(response_message, 'tool_calls') and response_message.tool_calls is not None and len(response_message.tool_calls) > 0:
            # 情况 A：模型要用工具（可能一次要用好几个）
            self._batch_interrupted = False
            await self._handle_tool_calls(response_message.tool_calls)  # 一个个执行
            # Update token usage in history manager
            if self._batch_interrupted:
                self._ui_manager.print_info("前台批次已中断。已完成的汇报已保留。")
                user_input = await self._read_user_input()
                self.add_message(self._user_message(user_input))
                return True
            self._print_context_window_and_total_cost()  # 打印"上下文用了百分之几、一共花了多少钱"
            return True  # 【第 8 轮】交给外层 while 再转一圈：把工具结果发给模型，让它接着说
        else:
            # 情况 B：模型没要用工具，说明这一轮它说完了
            self._print_context_window_and_total_cost()  # 打印用量
            # No tool calls, wait for user input
            if self.is_subagent:  # 如果我是子 agent
                return False  # 【第 8 轮】活干完了，让外层 while 停下，把结论交给主 agent——不要再去问用户要输入
            user_input = await self._read_user_input()  # 主 agent 就等用户说下一句（【第 14 轮】命令已在此截下）
            # 【第 33 轮】走 _user_message：把"模式已切换"的提示拼成第二个内容块
            self.add_message(self._user_message(user_input))  # 存进历史
            return True  # 【第 8 轮】交给外层 while 再转一圈：带着新问题再问模型

    def _print_context_window_and_total_cost(self):
        # 打印一行状态："上下文窗口用了 12.3%，一共花了 0.45 美元"
        # 【第 5 轮】按上下文水位给状态行变色：过半发黄，超过 75% 发红，快满了自己会"跳"出来
        used_text = self._history_manager.current_context_window
        try:
            used = float(used_text)  # 这里拿到的是字符串形式的百分比，转成数字才能比较
        except ValueError:
            used = 0.0
        if used >= 75:
            level = "err"
        elif used >= 50:
            level = "warn"
        else:
            level = "info"
        cache_part = ""  # 【第 6 轮】有缓存命中就显示出来，方便判断缓存到底有没有生效
        if self._api_client.cached_tokens:
            # 【2026-11-06 第 8.2 轮】从"命中 8640 个 token"改成百分比。
            #   原因：绝对数没有参照系，8640 可能是 20 万输入的 4%（很差），
            #   也可能是 1 万输入的 86%（很好），用户每次都得自己心算。
            cache_part = f" {DOT} 缓存命中 {self._api_client.cache_hit_rate:.0f}%"
        # 【2026-11-13 第 33.4 轮】子 agent 期间标明这是谁的账本。
        #   为什么必须标：子 agent 会 start_new_chat() 压一页新历史，
        #   用量账本也跟着压入一条 0，于是这行百分比从 48.5% 直接跳到 1.0%——
        #   数字本身没错（那确实是子 agent 刚起步的占用），但和主对话那一行
        #   长得一模一样，用户看到的就是"我的上下文被清空了"。
        #   主对话的数字并没有丢，只是被压在栈底；子 agent 交差后会自动跳回来。
        #   代价只有一个词，换来的是这条路不再需要解释。
        label = "子 agent 上下文" if self.is_subagent else "上下文"
        self._ui_manager.print_status(
            f"{label} {used_text}% {DOT} 花费 ${self._api_client.total_cost}{cache_part}", level
        )

    # -------------------------------------------------------------------------
    # 【2026-11-06 第 2 轮新增】摘要式压缩相关
    # -------------------------------------------------------------------------
    def _write_compaction(self, keep_count: int, summary: str, stats: dict) -> None:
        """把"压缩到哪儿了"记进会话文件（2026-11-13 第 34 轮新增）

        【为什么需要这一步】
          压缩只改内存里的 messages_history，而会话文件是 append-only、从不重写。
          于是 resume 每次都拿回压缩前的完整历史：估算必然超标 →
          每次都重新压一次 → 每次都真花一次摘要调用，而且反复把同一段历史
          摘要来摘要去（第二次开始就是在摘要"上一次的摘要"）。

          实测过的现场：一个 796 条 / 36.8 万 token 的会话，窗口 20 万，
          resume 后占用 180%，第一个请求前必然触发一次 L5。

        【参数 keep_count 是"保留了几条"，不是文件行号】
          文件行号要现读文件才知道。不能拿内存坐标代替：resume 之后内存会
          前面多一条新生成的 system，两边永远差一条，用内存坐标会整体错位——
          症状是"恢复出来少了一条/多了一条"，很难往坐标上想。
          所以这里现算：文件当前条数 - 保留条数 = 保留区在文件里的起点。

        【落盘失败只影响下次 resume】
          最坏结果是"下次 resume 多压一次"，不会影响当前这次对话，
          所以异常在 history_manager 那一侧已经被吞掉了（见 _compress_by_boundary）。
        """
        if self._session is None:
            return  # 没有会话文件（测试环境 / 还没建会话），跳过

        # 【2026-11-17 补】子 agent 绝不能写压缩记录（原来漏了这个判断，会写坏主会话）
        #
        #   为什么不只是"没必要"，而是"必须拦住"：
        #     子 agent 走 start_task() → start_new_chat()，换的是**内存里那一页**历史，
        #     但 self._session 仍然指向主会话文件（第 404/418 行也明确"子 agent 不落盘"）。
        #     而 keep_count 是那个子 agent 页保留的条数（比如 10），
        #     total 却是主文件的条数（比如 200）——
        #     于是这里算出 keep_from = 190 并写进主文件。
        #
        #     下次 /resume 由 session.py 的 _apply_compaction 执行 messages[190:]，
        #     主对话的 200 条历史瞬间只剩 10 条，而且**全程不报错**；
        #     "最后一条压缩记录生效"的取法还会让这条坏记录一直盖住合法记录，
        #     直到主 agent 自己再压一次。用户看到的是"我接着上次聊，它全忘了"。
        #
        #   边界：子 agent 本来就不落盘，压缩结果自然也不需要持久化 ——
        #   直接返回，和 add_message 里 is_subagent 的处理保持一致。
        if self.is_subagent:
            return

        total = self._session.count_messages()
        keep_from = max(0, total - int(keep_count))
        self._session.append_compaction(
            keep_from=keep_from,
            summary=summary,
            before=stats.get("before_count", 0),
            after=stats.get("after_count", 0),
        )

    async def _summarize_messages(self, messages) -> str:
        """把一批旧消息压缩成一段摘要（交给大模型做）

        这个方法是"摘要生成器"，在 __init__ 里交给 HistoryManager。
        上下文快满时，HistoryManager 会调用它，用返回的摘要替换掉被删掉的旧消息。
        调模型失败时由 HistoryManager 保留原历史。
        """
        model = self._api_client.summary_model
        if self.context.job is not None and getattr(self._api_client, "_summary_inherits", False):
            model = self.context.model
        window = resolve_window_size(model)
        system = {"role": "system", "content": [{"type": "text", "text": SUMMARY_SYSTEM_PROMPT}]}
        limit = window - output_reserve(window) - message_cost([system]) - 16
        if limit <= 0:
            return ""
        transcript = self._messages_to_transcript(messages, max_chars=min(24000, limit))
        if not transcript.strip():
            return ""
        request = {"messages": [
            system,
            {"role": "user", "content": [{"type": "text", "text": transcript}]},
        ]}
        RequestBudget(window, 0).check(request["messages"], "摘要输入过大")

        # 只缓存当前任务最近一次成功的摘要。同一前缀在发送重试时只付一次费用。
        key = (model, hashlib.sha256(transcript.encode("utf-8")).digest())
        cached = self.context.last_summary
        if cached and cached[0] == key:
            return cached[1]

        if self.context.job is not None:
            message, _ = await self.context.job.request(
                lambda: self._api_client.get_completion(request, model)
            )
        else:
            message, _ = await asyncio.to_thread(self._api_client.get_completion, request, model)
        # APIClient 已经计费，摘要用量保留在摘要请求一侧。
        summary = (message.content or "").strip()
        if summary:
            self.context.last_summary = (key, summary)
        return summary

    def _messages_to_transcript(self, messages, max_chars: int = 24000) -> str:
        """把消息列表拼成一段"人能看懂"的文字，用来喂给摘要模型（第 2 轮新增）

        格式大概是：
            user: 帮我把 xxx 改成 yyy
            assistant: 好的，我先看一下文件
            assistant -> tool cmd_runner({"command": "ls"})
            tool: a.py b.py
        """
        lines = []  # 存每一行
        for message in messages:  # 逐条消息
            role = message.get("role") if isinstance(message, dict) else getattr(message, "role", "")
            # 取角色（字典 / 对象两种形态都兼容）

            text = message_text(message).strip()  # 取出这条消息的文字内容
            if text:  # 有文字才记
                lines.append(f"{role}: {text}")

            tool_calls = message.get("tool_calls") if isinstance(message, dict) else getattr(message, "tool_calls", None)
            # 取出这条消息里的"工具调用"（可能没有）
            if tool_calls:  # 有就逐条记下来——这些"改了什么文件"的信息对摘要很关键
                for call in tool_calls:
                    function = getattr(call, "function", None)  # 正常是对象形态
                    name = getattr(function, "name", None)  # 工具名
                    arguments = getattr(function, "arguments", None)  # 参数（JSON 字符串）
                    if name is None and isinstance(call, dict):  # 万一是字典形态
                        name = call.get("function", {}).get("name", "")
                        arguments = call.get("function", {}).get("arguments", "")
                    lines.append(f"assistant -> tool {name}({arguments})")

        transcript = "\n".join(lines)  # 拼成整段

        return clip_transcript(transcript, max_chars)

    def _cancel_background(self):
        from core.background import cancel_all

        cancel_all(self.context)
        scheduler = getattr(self, "_foreground_scheduler", None)
        if scheduler is not None:
            scheduler.retire_session(self.context.scheduler_key)

    async def shutdown(self):
        """程序退出前收尾（2026-11-06 第 2 轮新增）

        主要是关掉 MCP 那些外部服务器进程。不关的话它们会变成孤儿进程留在后台，
        而且退出时还会打一段 cancel scope 的报错。
        """
        # 【第 32 轮】SessionEnd 放在关 MCP 之前：清理脚本可能还要用外部工具，
        #   先拆连接再跑 hook，脚本看到的就是一个半拆掉的环境。
        #   _run_session_end_hooks 内部自己兜异常，这里不必再包 try。
        self._cancel_background()
        scheduler = getattr(self, "_foreground_scheduler", None)
        if scheduler is not None:
            await scheduler.drain()
        await self._run_session_end_hooks()
        await self._tool_manager.shutdown()

    async def _prepare_messages(self, tools):
        """按本次实际工具定义、当前历史页和模型窗口估算，不改 API 费用。"""
        history = self._history_manager
        budget = RequestBudget.for_tools(history.model_window, tools)
        messages = self._get_messages_with_cache_mark()
        tokens = message_cost(messages) + budget.tools
        if tokens <= budget.input_limit:
            # 常规压力沿用原有层级。先拿到真实回执再做判断。
            action = await history.auto_messages_compression(request_tokens=tokens)
            if action == "projection":
                messages = self._mark_request(history.get_projection())
            elif action == "refresh":
                messages = self._get_messages_with_cache_mark()
            else:
                return messages
        elif sum(m["role"] == "user" for m in messages) > 3:
            messages = self._mark_request(history.get_projection())
        return await fit_messages(history, messages, budget)

    def _get_messages_with_cache_mark(self):
        return self._mark_request(self._history_manager.get_current_messages())

    def _mark_request(self, messages):
        """修复工具配对并标记缓存断点，只修改待发送的副本。"""
        # 【2026-12-26 第 37 轮】发请求前兜底补齐悬空 tool_call：
        #   恢复场景已在 load_messages_for_resume 里修过；这里再兜一次，是为了覆盖
        #   "运行中工具执行被打断、但 assistant(tool_calls) 已进了内存历史"的情况。
        #   get_current_messages/get_projection 返回的都是副本，在这里修不会改坏存储。
        messages = repair_dangling_tool_calls(messages)
        if not messages:  # 空列表没什么好标的
            return messages
        if not self._api_client.prompt_cache_enabled:  # 当前接口不支持缓存
            return messages  # 一个字段都不加，避免请求被拒

        breakpoints = []  # 记录要打标记的消息下标
        for index, message in enumerate(messages):  # 找第一个系统消息
            if message.get("role") == "system":
                breakpoints.append(index)
                break

        last_index = len(messages) - 1
        if messages[last_index].get("role") != "system":  # 最后一条不是系统消息才单独标一次
            breakpoints.append(last_index)

        for index in breakpoints[:4]:  # Anthropic 最多接受 4 个断点
            self._mark_cache_breakpoint(messages[index])
        return messages

    @staticmethod
    def _mark_cache_breakpoint(message):
        """把一条消息的最后一个内容块标记为缓存断点（2026-11-06 第 6 轮新增）

        缓存断点的含义是"从开头到这里为止的内容都可以缓存"。
        所以标记必须落在"内容块的最后一个"上——标在中间不会生效。
        """
        content = message.get("content")
        if isinstance(content, str):  # 有些消息的 content 直接是字符串
            content = [{"type": "text", "text": content}]  # 统一包装成内容块列表
            message["content"] = content
        if isinstance(content, list) and content:  # 最后一个块是字典才能加字段
            last_block = content[-1]
            if isinstance(last_block, dict):
                last_block["cache_control"] = {"type": "ephemeral"}

    async def _get_available_tools(self):
        """
        Tool schemas to send with this request.（这次请求要带上的工具清单）

        主会话使用全部工具。子任务隐藏 task、skill 和 todo_write，再按
        AgentSpec.tools 缩小允许范围。执行时由 _is_tool_allowed 独立复核。

        【第 33 轮】曾在这里按模式剪过清单（plan 下只发只读工具）。
        【第 33.5 轮撤掉那一层】改成 Claude Code 的方向：**工具照常下发，
          由权限层在执行前裁决**。撤掉的两个理由都是实测出来的：
            · 模型看不到 file_write，写方案时就说不出"用哪个工具改哪一处"，
              方案粒度只到"改这里"，落地时还得再猜一遍；
            · cmd_runner 被白名单卡死，`node --check`、`Get-ChildItem` 这类只读命令
              全被挡，计划模式几乎没法调研。
          安全边界没变松：classify() 的 plan 分支仍然会 deny 写工具与写命令，
          只是"看不到"变成了"看得见、动不了"，模型知道该往哪个方向写方案。
        """
        # 子任务不管理主会话待办，也不递归派发任务或调用主会话技能。
        exclude = _MAIN_AGENT_ONLY if self.is_subagent else None
        agent = self.current_agent
        allow = None
        if agent is not None and agent.tools is not None:
            allow = set(agent.tools) - _MAIN_AGENT_ONLY
        return await self._tool_manager.get_tools_description(exclude=exclude, allow=allow)  # 向工具管理器要清单

    @staticmethod
    def _needs_user_approval(tool_name: str, args: dict) -> bool:
        """判断这次工具调用要不要弹确认（2026-11-06 第 8 轮新增，第 9 轮改成规则判定）

        第 8 轮的写法是"模型显式写了就听它的"。这个设计有个致命问题：
        被判断的人自己当裁判——模型给 `del /s /q` 标个 false，命令就静默执行了。

        第 9 轮把判定搬到 core/permissions.py，三条规则：
          1. 命中危险模式 → 必须问（模型的 false 也不放行，回车默认拒绝）
          2. 只读工具 / 只读命令 → 不问
          3. 其余一切 → 必须问

        这个方法只是薄薄一层转手，保留它是因为测试和别处还在调它。
        想看完整规则请读 core/permissions.py 的 classify()。
        """
        return classify(tool_name, args).need_approval

    async def _handle_tool_calls(self, tool_calls):
        with self.context.activate():
            return await self._dispatch_tool_calls(tool_calls)

    async def _dispatch_tool_calls(self, tool_calls):
        """按连续的安全批次调度。单项和合批共享执行函数，只有这里按原序写回执。"""
        parsed = [ToolManager.parse_arguments(getattr(call.function, "arguments", None)) for call in tool_calls]
        results = []
        total = len(tool_calls)
        while len(results) < total:
            start = len(results)
            tasks = collect_tasks(self, tool_calls, parsed, start)
            if tasks:
                foreground = ForegroundBatch(self)
                try:
                    outputs = await foreground.run(tasks)
                except asyncio.CancelledError:
                    outputs = foreground.outputs()
                    for index in range(start, total):
                        offset = index - start
                        output = outputs[offset] if offset < len(outputs) else asyncio.CancelledError()
                        self._finish_tool_call(tool_calls[index], parsed[index], output, index == total - 1)
                    raise
                for (call, args), output in zip(tasks, outputs):
                    results.append(self._finish_tool_call(call, args, output, len(results) == total - 1))
                if foreground.interrupted:
                    # 用户在前台按 Esc 后，本轮后面的串行写操作也不能再启动。
                    for index in range(len(results), total):
                        results.append(self._finish_tool_call(tool_calls[index], parsed[index],
                                                              asyncio.CancelledError(), index == total - 1))
                    self._batch_interrupted = True
                    break
                continue
            batch, _ = self._collect_parallel_batch(tool_calls, parsed, start)
            if batch:
                # 来自外部的同名条目不能继承内置文件查询的合批资格。
                for position, (call, args) in enumerate(batch):
                    try:
                        entry = self._tool_manager.resolve_tool(call.function.name)
                    except KeyError:
                        batch = batch[:position]
                        break
                    if not trusted_reader(entry):
                        batch = batch[:position]
                        break
            if not batch:
                batch = [(tool_calls[start], parsed[start])]

            jobs = [asyncio.create_task(self._execute_tool(call, args)) for call, args in batch]
            try:
                # 单个工具取消或抛错，不影响同批其他工具。
                outputs = await asyncio.gather(*jobs, return_exceptions=True)
            except asyncio.CancelledError:
                # 整轮取消时 gather 已取消在途任务。保留已完成的结果，补齐尚未启动的 ID。
                for index in range(start, total):
                    offset = index - start
                    output = asyncio.CancelledError()
                    if offset < len(jobs):
                        job = jobs[offset]
                        if job.done() and not job.cancelled():
                            output = job.exception() or job.result()
                    self._finish_tool_call(tool_calls[index], parsed[index], output, index == total - 1)
                raise

            for (call, args), output in zip(batch, outputs):
                result = self._finish_tool_call(call, args, output, len(results) == total - 1)
                results.append(result)
        return results

    @staticmethod
    def _collect_parallel_batch(tool_calls, parsed_args, start):
        """只合并连续的文件查询。审批提示和额外命令参数均单独处理。"""
        batch = []
        index = start
        while index < len(tool_calls):
            call, args = tool_calls[index], parsed_args[index]
            if call.function.name not in PARALLEL_TOOLS or not isinstance(args, dict):
                break
            if args.get("need_user_approve") or "command" in args:
                break
            batch.append((call, args))
            index += 1
        return batch, index

    def _finish_tool_call(self, call, args, output, is_last):
        """把异常和取消转成明确的回执，界面和模型使用相同的状态。"""
        if isinstance(output, asyncio.CancelledError):
            result = ToolResult("工具调用已取消。", "cancelled")
        elif isinstance(output, Exception):
            result = ToolFailure(str(output) or type(output).__name__)
        else:
            result = output

        text = str(result)
        if getattr(result, "logs", ()):
            text = self._command_preview(result)
        if result.status == "cancelled":
            self._ui_manager.print_warning(text)
        elif isinstance(args, ToolFailure):
            self._ui_manager.print_error(f"Tool parameter parsing failed: {text}")
        elif result.status in ("success", "failed"):
            self._ui_manager.show_tool_execution(
                call.function.name, args, success=result.status == "success", result=text,
            )
        if result.status == "failed":
            text = f"工具调用失败，原因：{text}"
        self._add_tool_response(call, text, is_last)
        return result

    def _command_preview(self, result):
        text = str(result)
        # 给历史保留两条管道各自的头尾；避免第 37 轮把预览另存成“完整输出”。
        refs = "\n".join(log.reference() for log in result.logs)
        preview = text.replace(refs, "", 1)
        budget = max(0, MAX_TOOL_OUTPUT_CHARS - len(refs) - 96)
        if len(preview) > budget:
            left, divider, right = preview.partition("标准错误：\n")
            if divider:
                half = budget // 2
                preview = self._stream_preview(left, half) + divider + self._stream_preview(right, half)
            else:
                preview = self._stream_preview(preview, budget)
        return refs + "\n" + preview

    @staticmethod
    def _stream_preview(text, budget):
        if len(text) <= budget:
            return text
        cut = budget // 2
        return text[:cut] + "\n… [命令预览] …\n" + text[len(text)-cut:]

    def _is_tool_allowed(self, tool_name: str) -> bool:
        """即使模型绕过了工具清单，执行时也要独立检查子任务权限。"""
        agent = self.current_agent
        if not self.is_subagent:
            return True
        if tool_name in _MAIN_AGENT_ONLY:
            return False
        return agent is None or agent.tools is None or tool_name in agent.tools

    async def _execute_tool(self, tool_call, args, *, foreground=None) -> ToolResult:
        """在执行前检查授权，对排队或等待确认的前台调用再次核对来源及当前模式。"""
        if isinstance(args, ToolFailure):
            return args
        name = tool_call.function.name
        ui = foreground[-1] if foreground is not None else self._ui_manager
        if name == "task" and "background" in args:
            from core.background import start

            options = dict(args)
            background = options.pop("background")
            if background is True:
                return start(self, tool_call, options)
            if background is not False:
                return ToolFailure("background 必须为布尔值。")
            args = options
        if self.context.background_guard:
            self.context.background_guard()
            if name in ("file_glob", "file_grep"):
                self.context.background_observer.search = True
        if self.context.job is not None:
            if not self._is_tool_allowed(name):
                return ToolResult(f"只读子任务禁止使用 {name}", "denied")
            entry = self._tool_manager.resolve_tool(name)
            if not trusted_reader(entry) or self._reader_bindings.get(name) is not entry or has_hooks(self, name):
                return ToolResult(f"只读工具 {name} 的来源已经变化", "denied")
        if foreground is not None:
            entry, spec, handle, events = foreground
            if self._tool_manager.resolve_tool(name) is not entry:
                return ToolResult("任务登记已变更，已停止执行。", "denied")
        if name == "file_write":
            # 只有本地的二次确认才能生成这个凭据。
            args.pop("_approved_read", None)
        hook_reason = await self._pre_tool_hooks(name, args.copy())
        if hook_reason:
            ui.show_preparing_tool(name, args)
            ui.print_warning(f"被 hook 拦下：{hook_reason}")
            return ToolResult(f"这次调用被 PreToolUse hook 拒绝，工具没有执行。\n原因：{hook_reason}", "denied")

        if not self._is_tool_allowed(name):
            agent = self.current_agent
            reason = f"工具 '{name}' 对当前子 agent（{getattr(agent, 'name', '未知类型')}）不可用。"
            if callable(getattr(agent, "tools_text", None)):
                reason += f"\n当前可用的工具：{agent.tools_text()}。"
            ui.print_warning(reason)
            return ToolResult(reason, "denied")

        entry = self._tool_manager.resolve_tool(name)
        decision = classify(entry.name, args, self.mode, entry.readonly_hint, is_mcp=entry.is_mcp)
        if foreground is not None and decision.need_approval:
            return ToolResult("计划发生变化，需要人工审批，请单独发起。", "denied")
        if decision.is_denied:
            shown = ui.format_tool_call(name, args)
            ui.print_warning(f"已拦截（计划模式）：{shown}")
            return ToolResult(f"这次调用被拦截，工具没有执行。\n{decision.reason}", "denied")

        requested = args.pop("need_user_approve", None)
        require_confirmation = decision.need_approval or (self.context.job is not None and requested)
        if self.context.background_guard and require_confirmation:
            return ToolResult("后台读取需要人工确认，请改为前台发起。", "denied")
        ui.show_preparing_tool(name, args)
        if decision.is_high_risk and decision.need_approval:
            ui.print_warning(f"高危操作（{decision.reason}）：回车将默认拒绝，确认执行请输入 y。")
        elif decision.is_high_risk:
            ui.print_warning(f"自动模式执行高危操作（{decision.reason}）")

        if require_confirmation:
            approved, reason = await ui.wait_for_user_approval(default_yes=not decision.is_high_risk)
            if not approved:
                ui.show_tool_denied(reason)
                return ToolResult(f"用户拒绝执行这个工具。用户的说明：{reason}", "denied")

        execution_args = args
        if name == "file_write":
            partial = partial_read_for(args.get("path"))
            if partial is not None:
                ui.print_warning(
                    f"只看过 {args['path']} 的部分内容，整体覆盖会替换未展示的内容。"
                    "回车默认拒绝，确认覆盖请输入 y。"
                )
                approved, reason = await ui.wait_for_user_approval(default_yes=False)
                if not approved:
                    ui.show_tool_denied(reason)
                    return ToolResult(f"用户拒绝覆盖未完整读取的文件。{reason}", "denied")
                execution_args = dict(args, _approved_read=partial)

        if self.context.job is not None:
            current = self._tool_manager.resolve_tool(name)
            if self.context.background_guard:
                self.context.background_guard()
            if current is not entry or not trusted_reader(current) or has_hooks(self, name):
                return ToolResult("只读工具已变更，已取消调用。", "denied")
            fresh = classify(entry.name, args, self.mode, entry.readonly_hint, is_mcp=entry.is_mcp)
            if fresh.is_denied or (fresh.need_approval and not require_confirmation):
                return ToolResult(f"当前模式已收紧，已停止 {name}。", "denied")
        if foreground is not None:
            latest = eligible(self, tool_call, args)
            if not latest or latest[0] is not entry or latest[1] is not spec:
                return ToolResult("审批期间模式或工具登记已改变。", "denied")
            result = await run_child(self, spec, args["prompt"], handle, events)
        else:
            session = getattr(self, "_output_namespace", None) or session_key_from_store(getattr(self, "_session", None))
            token = output_scope.set((session, getattr(tool_call, "id", "call")))
            try:
                result = ToolResult.from_output(await self._tool_manager.run_tool(entry, **execution_args))
            finally:
                output_scope.reset(token)
        if result.status != "success":
            return result
        try:
            extra = await self._post_tool_hooks(name, args, result)
        except Exception as exc:
            # 工具可能已经写盘。后置脚本异常不能让模型误以为需要重试写入。
            ui.print_warning(f"PostToolUse 执行异常：{exc}")
            return result
        return result.with_note(extra) if extra else result

    def _add_tool_response(self, tool_call, content, is_last_tool=False):
        """Add tool response to message history through history manager.（把工具结果存进历史）

        【2026-11-06 第 6 轮】在写进历史前先截断。原因是：
          界面上的截断只影响"你看到什么"，模型收到的还是全文。
          一条 `dir /s` 或 `npm install` 的输出动辄几万字，直接吃满上下文。
        """
        tool_content = [{"type": "text", "text": self._externalize_tool_output(content, tool_call)}]  # 包成标准的"内容块"（长输出先落盘，见方法注释）

        # Add reminder after the last tool call in each iteration
        if is_last_tool:  # 只有最后一个工具结果后面才加提醒
            # 【第 33 轮】把当前模式传给 reminder：模式说明每轮附在最后，
            #   模型对最近内容的注意力最强，适合放"这一轮按什么规矩来"。
            reminder_content = get_reminder(self.mode)
            tool_content.append({"type": "text", "text": reminder_content})
            # 为什么加在工具结果里而不是单独发一条消息？因为这样模型一定会读到，不占额外消息位

        tool_message = {
            "role": "tool",  # 角色是"工具结果"
            "tool_call_id": tool_call.id,  # 对应哪次申请
            "name": tool_call.function.name,  # 工具名
            "content": tool_content  # 内容（可能有一段结果 + 一段提醒）
        }
        self.add_message(tool_message)  # 存进历史

    def _externalize_tool_output(self, content, tool_call) -> str:
        """把过长的工具输出落盘，返回"预览 + 文件路径"（2026-12-26 第 37 轮新增）

        参数：
          content  ：工具返回的原始结果（通常 str，也可能被转成 str）。
          tool_call：本次调用对象，用来拿 id 命名落盘文件。
        返回：
          不超过上限的原文；超限时返回「头 + 尾 + 省略说明 + 落盘路径」。

        为什么要落盘（而不是继续用 _truncate_tool_output 丢掉中间）：
          旧逻辑把中间整段永久丢掉，模型想查中间某条日志只能重新执行命令；
          如果命令有副作用或很慢，代价很大。现在完整原文写到
          ~/.thinker/tool-results/<会话id>/<调用id>.txt，模型需要时用
          file_read（支持 offset / limit）就能取回；不需要新工具、也不加依赖。

        为什么写盘失败要退回旧截断而不是抛异常：
          工具调用结果必须写回历史，否则 assistant(tool_calls) 和 tool 结果
          配不上对，下一次请求直接 400。外置只是"锦上添花"的便利，
          不能因为磁盘满/权限问题把整轮对话弄崩；因此失败时打印告警后用旧的
          截断文本继续（信息少了点，但对话能用）。
        """
        if getattr(content, "logs", ()):
            return self._command_preview(content)
        text = content if isinstance(content, str) else str(content)  # 和旧函数保持同样的文本化口径
        if len(text) <= MAX_TOOL_OUTPUT_CHARS:  # 没超限，原样返回——短输出不需要落盘
            return text

        call_id = (
            tool_call.get("id") if isinstance(tool_call, dict) else getattr(tool_call, "id", "")
        ) or "call"
        session_key = getattr(self, "_output_namespace", None) or session_key_from_store(getattr(self, "_session", None))
        try:
            path = save_tool_output(text, session_key, str(call_id))
        except Exception as exc:  # 磁盘满/目录只读/权限等：告警后退回旧截断，绝不打断对话
            detail = f"工具输出保存失败（{type(exc).__name__}），已使用截断结果。"
            if self.context.job is not None:
                self._ui_manager.print_warning(detail)
            else:
                print(detail, file=sys.stderr)
            return self._truncate_tool_output(text)

        head_length = int(MAX_TOOL_OUTPUT_CHARS * 0.7)  # 开头保留 70%（通常能看出命令在干什么）
        tail_length = MAX_TOOL_OUTPUT_CHARS - head_length  # 结尾保留 30%（通常是最终结果/报错）
        omitted = len(text) - MAX_TOOL_OUTPUT_CHARS  # 中间被 preview 跳过的字符数
        return (
            text[:head_length]
            + f"\n\n... [输出过长，中间省略了 {omitted} 个字符。完整输出已保存到：{path}（共 {len(text)} 字符）。"
            + "如需查看中间内容：用 file_read 的 offset / limit 分段读取该文件；"
            + "查命令输出也可以把命令写得越窄越好（例如加 include 过滤、或用 file_grep 精确定位）。] ...\n\n"
            + text[-tail_length:]
        )

    def _truncate_tool_output(self, content) -> str:
        """把过长的工具输出掐头去尾（2026-11-06 第 6 轮新增，第 9 轮改了提示语）

        策略：保留开头 70% + 结尾 30%，中间替换成一句说明。
        为什么留头尾？
          开头通常是"命令在干什么、有没有报错"，结尾通常是"最终结果"，
          中间的大段重复日志恰恰是最没用的部分。

        【2026-12-26 第 37 轮】现在这是**降级路径**：
          正常工具结果走 `_externalize_tool_output`（先落盘、留路径）；
          只有磁盘写失败/裸对象没有会话时才退回这里。
          保留原函数和原提示语，是为了不破坏既有调用方/测试对"纯截断"的预期；
          两者共用同一套头尾比例，保证兜底时行为一致。
        为什么要在说明里教它怎么取全文？
          否则模型以为数据只有这么多，会基于残缺信息做判断。

        【第 9 轮】提示语原来教模型用 `sed -n` / `grep` 分段取——那是 Linux 命令，
        这个项目跑在 Windows 的 cmd.exe 上，照着执行只会失败。现在改成教它用
        file_read 的 offset / limit，或者给 cmd_runner 换一条更窄的命令。
        """
        text = content if isinstance(content, str) else str(content)  # 统一成字符串
        if len(text) <= MAX_TOOL_OUTPUT_CHARS:  # 没超限，原样返回
            return text
        head_length = int(MAX_TOOL_OUTPUT_CHARS * 0.7)  # 开头保留多少
        tail_length = MAX_TOOL_OUTPUT_CHARS - head_length  # 结尾保留多少
        omitted = len(text) - MAX_TOOL_OUTPUT_CHARS  # 中间省略了多少
        return (
            text[:head_length]
            + f"\n\n... [输出过长，中间省略了 {omitted} 个字符。"
            + "如需完整内容：读文件请用 file_read 的 offset / limit 分段；"
            + "查命令输出请把命令写得更窄（例如加 include 过滤、或用 file_grep 精确定位）。] ...\n\n"
            + text[-tail_length:]
        )

    def print_streaming_content(self, content):
        """Delegate streaming content printing to UI manager (for compatibility).（转交给界面管理器显示）"""
        self._ui_manager.print_streaming_content(content)  # 纯粹转手，为了保留旧接口

# =============================================================================
# 备注（读代码时可以先跳过，了解大概后回来看）：
#
# 1. 【2026-11-06 已修复】start_task 出错时原来用 sys.exit(1) 把整个程序干掉。
#    现在改成返回 "Task failed: ..." 交给主 agent，同时用 _discard_current_chat()
#    把出错的那一页消息收掉，避免历史栈错位。
#
# 2. _get_messages_with_cache_mark 只给"最后一条消息"打缓存标记。
#    但最后一条每轮都在变，所以实际上很难命中缓存。
#    真正有效的位置是 system 提示词和 tools 清单（它们每轮都一样）。
#
# 3. 整个类是单例，子 agent 复用的是同一个对象，靠 AgentContext 和
#    临时历史页来隔离。当前只支持串行派发。
#
# 4. 【第 8 轮已部分处理】权限判断主要还是"模型说什么就是什么"，
#    本轮只加了"只读工具免确认"的过渡规则（见 _needs_user_approval）。
#    真正的权限规则（命令白名单、危险命令黑名单、
#    以及"不再询问"的记忆）放在第 9 轮做。
#    【第 15.2 轮注】原来这里还列了"工作区路径边界"，它当时做在
#    file_tools._resolve_path 里，后来整条删了（只拦 file_*、拦不住 cmd_runner，
#    等于逼模型绕路）。真要重做，位置应该在 core/permissions.py 的 classify。
#
# 5. 【第 8 轮已完成】主循环原来是递归，已改成 while + 单层迭代
#    （_recursive_message_handling → _run_one_iteration），栈深度不再随轮数增长。
# =============================================================================
