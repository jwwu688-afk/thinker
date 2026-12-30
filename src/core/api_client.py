# =============================================================================
# 文件：src/core/api_client.py
# 作用：整个程序里唯一真正"跟大模型说话"的地方。
#       它把一堆消息打包，通过 HTTP 发给 OpenAI 兼容的接口，再把回复一点点收回来。
#
# 你需要知道的 3 个概念：
#   1. 流式（stream）：模型不是一次性把话说完，而是一两个字一两个字地吐出来，
#      所以这里用 yield 一点点交出去，界面上就能看到"逐字打印"的效果。
#   2. tool_calls（工具调用）：模型不会自己去执行命令，它只会"提出申请"——
#      说"我想调用叫 cmd_runner 的工具，参数是 ls"。真正的执行在别的文件里。
#   3. 单例（Singleton）：整个程序只允许存在一个 APIClient 实例，
#      这样累计花费（total_cost）才不会各算各的。
# =============================================================================

from openai import APIConnectionError, APIStatusError, OpenAI  # 导入 OpenAI 官方 SDK，用它来发请求（兼容任何 OpenAI 格式的接口）
from typing import Dict, Any, Optional, Generator, List, Tuple  # 导入类型标注工具，只为让代码更易读
import threading
from core.agent_context import current_context
import json  # 导入 json 库，用来处理 JSON 格式的数据（大模型返回的东西就是 JSON）
import os  # 导入 os 库，用来读取环境变量（比如 API 密钥）
import time  # 【第 30 轮】给"工具参数生成"心跳做节流计时，见 ToolCallChunk
import httpx  # 【第 27 轮】自建 HTTP 客户端，用来关掉"读取系统代理"这个默认行为
from dotenv import load_dotenv  # 导入工具函数：把 .env 文件里的配置读进环境变量
from openai.types.chat import ChatCompletionMessage, ChatCompletionMessageFunctionToolCall
# 上面这行导入两个"类型"：前者代表"模型的一条完整回复"，后者代表"一次工具调用申请"


# Load environment variables
load_dotenv()  # 立刻执行：把项目根目录 .env 文件里的 OPENAI_API_KEY 等配置加载到内存


class StreamReadError(Exception):
    """区分连接、拒绝和解析失败，只有建流阶段明确拒绝流参数才能回退。"""

    def __init__(self, message, *, allow_fallback=False):
        super().__init__(message)
        self.allow_fallback = allow_fallback


def _stream_failure(exc, *, opening):
    if isinstance(exc, APIStatusError):
        body = exc.body if isinstance(exc.body, dict) else {}
        error = body.get("error", body)
        if not isinstance(error, dict):
            error = {}
        detail = str(error.get("message", "")).lower()
        unsupported = (error.get("code") in ("unsupported_parameter", "unsupported_value", "unknown_parameter")
                       or any(t in detail for t in ("unsupported", "not supported", "does not support", "不支持")))
        fallback = (opening and exc.status_code in (400, 422) and unsupported
                    and error.get("param") in ("stream", "stream_options", "stream_options.include_usage"))
        return StreamReadError(f"服务拒绝请求（HTTP {exc.status_code}）", allow_fallback=fallback)
    if isinstance(exc, (APIConnectionError, httpx.TransportError)):
        phase = "连接失败" if opening else "读取中断"
        return StreamReadError(f"传输失败（{phase}，{type(exc).__name__}）")
    return StreamReadError(f"本地响应处理异常（{type(exc).__name__}）")


def _finish_message(message, reason, *, saw_calls=False):
    """仅明确完成的整批函数调用可交给执行层。"""
    message.finish_reason = reason
    calls = message.tool_calls or []
    if reason == "tool_calls":
        ids = set()
        for call in calls:
            if not call.id or call.id in ids or not call.function.name:
                reason = "incomplete_tool_calls"
                break
            ids.add(call.id)
            try:
                arguments = json.loads(call.function.arguments)
            except (ValueError, TypeError, RecursionError):
                arguments = None
            if not isinstance(arguments, dict):
                reason = "incomplete_tool_calls"
                break
        if not calls:
            reason = "incomplete_tool_calls"
    elif reason == "stop" and (calls or saw_calls):
        reason = "incomplete_tool_calls"
    if reason != "tool_calls":
        message.tool_calls = None
    message.completion_status = reason or "missing_finish_reason"
    return message


class ThinkingChunk:
    """模型"思考"阶段的一小段（reasoning_content）（2026-11-11 第 28 轮新增）

    为什么要单独定一个类型，而不是当普通字符串 yield：
      1. **思考内容绝不能拼进 full_content**。拼进去的话下一次请求会把模型的内心
         独白当成"它自己说过的话"发回去——上下文暴涨，模型还会被自己的思考带偏。
      2. **但它必须让界面知道"网络还在动、模型还在想"**。推理模型（spark-x2.6、
         GLM、DeepSeek-R1 这类）一次思考可能几分钟，这期间一个正文字都没有；
         界面如果只等正文，屏幕上就只剩一个光标在闪，用户只能判断为死机。
    所以用类型区分：调用方看到它就知道"这是心跳，不是要说的话"。

    chars 只带长度、不带内容：界面只需要"想了多少字"，不需要原文；
    不把原文传上去，也就没有"哪天不小心把它打进历史"的风险。
    """

    __slots__ = ("chars",)

    def __init__(self, chars: int):
        self.chars = chars


# 【第 30 轮】工具参数心跳的最小间隔（秒）。
#   为什么需要节流：tool_call 的 arguments 是按字符分片发的，一段长参数能拆成
#   几百个 delta；每片都 yield 一次的话，界面每片都要重画一行，反而制造闪烁，
#   还会把 StreamPump 的队列塞满心跳（真正有用的正文被挤在后面）。
#   0.4s 是"看得见在动"和"不打扰"的折中：比人眼确认"没死机"所需的节奏略快，
#   又远低于正文的刷新频率。注意它只是【上限】，分片来得慢时是"来一片就发一次"，
#   不会因为等满 0.4s 反而让屏幕更空。
TOOL_HEARTBEAT_INTERVAL = 0.4


class ToolCallChunk:
    """模型正在生成工具调用参数时的一小段心跳（2026-11-11 第 30 轮新增）

    为什么要单独定一个类型：
      流式协议里 tool_calls 的 arguments 是分片到达的，可能连续好几秒只有
      delta.tool_calls、一个正文字都没有。改前这段逻辑只往本地列表里拼参数、
      一个 chunk 都不 yield，于是界面在"模型说完一句话"到"打出 ⏺ 工具名"之间
      彻底静止（实测 6 秒），用户只能判断为卡死。而此时等待用的 spinner 早已在
      第一个正文字到达时被 _stop_spinner() 停掉、且不会重启，所以必须另给一个信号。

    为什么不带参数内容、只带字数：
      参数里可能有文件内容、路径甚至密钥，打上屏幕既不安全也没必要；
      界面要的只是"它还在动"。和 ThinkingChunk 一样，它绝不能拼进 full_content，
      否则下一轮请求会把工具参数当成"模型说过的话"发回去。

    chars 是这 0.4 秒里累积到的参数字符数，只用于显示一个递增的数字。

    已知边界：心跳只在「收到分片」时产生。若上游把整段参数攒成一块一次性发回，
    那之前几秒仍然没有帧——要兜住这种情况得让 StreamPump 在队列空转时产出
    idle tick，那会改动流的产出契约，留给后续轮次；本次只解决"分片被静默吞掉"
    这个真实成因（实测 6 秒静止）。
    """

    __slots__ = ("chars",)

    def __init__(self, chars: int):
        self.chars = chars


class APIClient:
    # 定义"接口客户端"这个类。类可以理解成一张"图纸"，实例才是按图纸造出来的东西
    _instance = None  # 类属性：用来存放"唯一的那一个实例"，一开始是空的
    _initialized = False  # 类属性：记录"是否已经初始化过"，防止重复初始化
    _total_cost = 0  # 类属性：累计花了多少钱，所有请求共用这一个数字
    _cached_tokens = 0  # 【第 6 轮】累计"命中缓存"的 token 数（只有支持的接口才不为 0）
    _prompt_tokens = 0  # 【第 8.2 轮】累计"输入 token"总数，专门当命中率的分母

    @property
    def total_cost(self):
        # @property 装饰器：让这个方法可以像"属性"一样访问，写 client.total_cost 就行，不用加括号
        return round(self._total_cost, 2)  # 返回累计花费，保留 2 位小数

    @property
    def cached_tokens(self):
        """累计命中缓存的 token 数（第 6 轮新增）

        为什么值得看这个数字？
          命中缓存的那部分输入，价格通常只有正常输入的一成左右。
          如果它一直是 0，说明缓存压根没生效，你正在按原价重复付费。
        """
        return self._cached_tokens

    @property
    def prompt_tokens(self):
        """累计输入的 token 总数（2026-11-06 第 8.2 轮新增）

        它是"缓存命中率"的分母。为什么不能直接用最后一条消息的 prompt_tokens？
          因为状态行显示的是"这一整段会话的成本表现"，
          单次数字会随着你输入的长短剧烈跳动，看不出趋势。
        """
        return self._prompt_tokens

    @property
    def cache_hit_rate(self) -> float:
        """缓存命中率，百分比（2026-11-06 第 8.2 轮新增）

        为什么把"命中 8640 个 token"换成百分比？
          8640 这个数字本身没有参照系：它可能是 20 万输入里的 4%（很差），
          也可能是 1 万输入里的 86%（很好）。用户每次都要自己心算，
          等于没显示。百分比一眼就知道"缓存到底有没有在替我省钱"。

        口径说明见 _record_usage 里的注释：不同厂商对"输入 token"的定义不一样，
        这里统一折算成"命中缓存的部分 ÷ 全部输入"。
        """
        if not self._prompt_tokens:  # 还没发过请求，或者接口不返回用量
            return 0.0
        return 100.0 * self._cached_tokens / self._prompt_tokens

    def __new__(cls):
        # __new__ 是"造对象"的第一步（比 __init__ 更早），单例模式就是在这里做手脚
        if cls._instance is None:  # 如果还没有造过实例
            cls._instance = super().__new__(cls)  # 那就正常造一个，并存到 _instance 里
        return cls._instance  # 如果已经造过了，直接返回老的——保证永远只有一个

    def __init__(self):
        # __init__ 是"给对象填内容"的第二步，每次 APIClient() 都会被调用
        if not self._initialized:  # 只有第一次才真正做初始化，后面都跳过
            # Read configuration from environment variables
            self.api_key = os.getenv("OPENAI_API_KEY")  # 从环境变量里取密钥
            self.base_url = os.getenv("OPENAI_BASE_URL")  # 从环境变量里取接口地址（比如 openrouter）
            self.model = os.getenv("OPENAI_MODEL")  # 从环境变量里取要用的模型名字
            # 【第 6 轮】生成摘要单独用一个模型：摘要不需要太聪明，用小模型能省不少钱。
            #   没配 OPENAI_SUMMARY_MODEL 就退回主模型，行为和以前一样。
            self.summary_model = os.getenv("OPENAI_SUMMARY_MODEL") or self.model
            # 【第 22 轮】记下摘要模型到底是"自己配的"还是"跟着主模型走的"。
            #   为什么必须记：/model 切换主模型时，两者要区别对待——
            #     继承来的摘要模型应该跟着换（否则主模型换了、摘要还在用旧的，
            #     用户会看到"压缩用的是另一个模型"，而且旧模型可能已经不可用）；
            #     用户在 .env 里显式配的那个必须原样保留（他配它是为了省钱，
            #     切换主模型不该把他的省钱配置悄悄改掉）。
            #   判断依据只能是"启动时 OPENAI_SUMMARY_MODEL 是不是空的"：
            #   一旦合并成 self.summary_model，就再也分不出它来自哪里了。
            self._summary_inherits = not (os.getenv("OPENAI_SUMMARY_MODEL") or "").strip()
            # 【第 6 轮】是否给消息打"提示词缓存"标记。见 _detect_prompt_cache()。
            self.prompt_cache_enabled = self._detect_prompt_cache()

            # Check if required environment variables exist
            if not self.api_key:  # 如果密钥是空的
                raise ValueError("OPENAI_API_KEY environment variable not set")  # 直接报错，不许继续
            if not self.base_url:  # 如果接口地址是空的
                raise ValueError("OPENAI_BASE_URL environment variable not set")  # 报错
            if not self.model:  # 如果模型名是空的
                raise ValueError("OPENAI_MODEL environment variable not set")  # 报错

            self.client = OpenAI(
                max_retries=1,  # 初次发送后，SDK 最多再尝试一次。
                # 创建真正的 HTTP 客户端对象，后面的请求都靠它发
                api_key=self.api_key,  # 把密钥传进去
                base_url=self.base_url,  # 把接口地址传进去（换成 openrouter 之类的中转站）
                http_client=self._build_http_client(),  # 【第 27 轮】自己造 HTTP 层，见方法说明
            )
            self._initialized = True  # 标记"已经初始化完成"，下次再创建就跳过这一段

    def _build_http_client(self) -> "httpx.Client":
        """造一个"默认不走系统代理"的 HTTP 客户端（2026-11-11 第 27 轮新增）

        【为什么必须自己造一个】
          用户环境里开着本地代理（Windows 注册表 ProxyServer = 127.0.0.1:65532），
          而 httpx 的 `trust_env=True`（openai SDK 的默认值）在 Windows 上会通过
          `urllib.request.getproxies()` **直接读注册表**——不是只读环境变量。
          实测：把 HTTP_PROXY 等环境变量全部清空后，
          `getproxies()` 仍然返回 {'https': 'http://127.0.0.1:65532'}，
          httpx 也就照样把请求塞进这个代理。

          结果就是：所有发往国内大模型接口（讯飞 MaaS 等）的请求都绕了一层本地代理，
          而流式响应的连接寿命很长（模型边想边吐，可能几十秒），
          代理在转发这种长 chunked 响应时提前关闭连接，客户端读到的就是
          httpx.RemoteProtocolError: peer closed connection without sending
          complete message body (incomplete chunked read)。
          非流式请求是一次性返回、不会长时间开着，所以同一个代理下它反而能成功——
          "流式必挂、非流式正常"这个特征就是这么来的。

        【默认直连，需要代理时显式打开】
          在 .env 里设 OPENAI_USE_PROXY=1 就回到旧行为（trust_env=True，走系统/环境代理）。
          什么时候需要它：接口在墙外（api.openai.com、openrouter 等），
          必须靠代理才能连通。国内接口一律建议直连——多绕一层只会更慢更容易断。

        【为什么不干脆改环境变量】
          改 os.environ 只影响本进程，但用户可能是从任何终端启动的，
          而且 urllib 读注册表这条路根本不受 NO_PROXY 之外的环境变量控制；
          传一个 trust_env=False 的 Client 是最精确、最难被外部环境翻掉的做法。
        """
        use_proxy = (os.getenv("OPENAI_USE_PROXY") or "").strip().lower() in ("1", "true", "yes", "on")
        # trust_env=False：不去读 HTTP_PROXY / HTTPS_PROXY / ALL_PROXY，也不读注册表代理
        return httpx.Client(trust_env=use_proxy)

    def _detect_prompt_cache(self) -> bool:
        """判断当前接口要不要打提示词缓存标记（2026-11-06 第 6 轮新增）

        为什么要判断？
          cache_control 是 Anthropic 的私有字段。发给 OpenAI 官方接口会被拒绝
          （400 Unrecognized request argument），发给别的中转站也可能报错。
          所以默认只在"看起来像 Anthropic"时才开。

        判断顺序：
          1. 环境变量 ENABLE_PROMPT_CACHE 明确写了 1/0 → 听它的
          2. 地址里含 anthropic → 开
          3. 模型名里含 claude → 开
          4. 其他情况 → 关（宁可不缓存，也不要请求报错）
        """
        flag = os.getenv("ENABLE_PROMPT_CACHE")
        if flag is not None and flag.strip() != "":
            return flag.strip().lower() in ("1", "true", "yes", "on")
        base = (self.base_url or "").lower()
        model = (self.model or "").lower()
        return "anthropic" in base or "claude" in model

    # -------------------------------------------------------------------------
    # 运行时切换模型（2026-11-11 第 22 轮，配合 /model 命令）
    # -------------------------------------------------------------------------
    def switch_model(self, name: str) -> Tuple[str, bool, bool]:
        """把主模型换成 name，返回 (换之前的模型名, 摘要模型是否跟着换, 缓存标记是否变化)

        【为什么不让命令层直接写 self.model = xxx】
          切模型不是改一个字段，有三件连带的事必须同时做，漏一件都会变成"看起来切了、其实没切"：
            1. 摘要模型可能跟着换（见 _summary_inherits 的说明）；
            2. prompt_cache_enabled 要重算——它是按"地址 / 模型名里有没有 anthropic/claude"
               推出来的，从 claude 切到 gpt 之后还打着 cache_control 标记，
               OpenAI 官方接口会直接 400；
            3. 得把换之前的名字告诉用户，否则他看不到自己是从哪个切过来的。
          这些规则放在这里，命令层就只是"调一下、打印结果"，不会各写一遍。

        参数 name：新的模型名。允许带首尾空格（用户从文档里复制常带），这里统一 strip。
                  不做"模型是否存在"的校验——那要联网查一次 /models，而很多中转站的
                  列表并不全（返回 200 但只列了几十个），校验反而会挡住能用的模型。
                  名字真写错，代价是下一次请求返回 400，界面上说清楚就行。

        边界：空串直接抛 ValueError。为什么不在命令层拦：这里是最后一道门，
              任何调用方（以后可能有 /model 之外的地方）传空串都应该立刻炸，而不是
              把 self.model 悄悄设成 "" ——那会让后面每个请求都 400，且看不出原因。
        """
        name = (name or "").strip()
        if not name:
            raise ValueError("模型名不能为空")

        previous = self.model
        cache_before = self.prompt_cache_enabled

        self.model = name
        summary_changed = False
        if self._summary_inherits:
            # 只有"继承"的才跟着换；显式配置的摘要模型保持不动
            self.summary_model = name
            summary_changed = True

        # 必须在改完 self.model 之后重算：_detect_prompt_cache() 读的就是 self.model
        self.prompt_cache_enabled = self._detect_prompt_cache()

        return previous, summary_changed, cache_before != self.prompt_cache_enabled

    def list_models(self, timeout: float = 10.0) -> Tuple[List[str], str, Optional[str]]:
        """问接口"你支持哪些模型"，返回 (模型名列表, 来源, 出错原因)

        参数 timeout：这次查询最多等几秒，默认 10 秒。
          为什么要显式限时：SDK 默认超时是 10 分钟，某些中转站的 /models
          会长时间挂住不返回。用户只是敲了个 /model，界面卡十分钟，他只会以为程序死了。
          用 with_options(timeout=...) 临时覆盖，不改全局 client（改全局会影响对话请求）。

        三个返回值：
          models：排好序、去重后的模型名。为空表示"接口没给、也没配兜底"。
          source：这批名字从哪来的，直接显示给用户——
                  "接口 /v1/models" 还是 "环境变量 OPENAI_MODELS"。
                  用户需要知道这份清单可不可信（兜底清单可能是他自己手写的旧名字）。
          error ：接口失败的原因（成功时为 None）。不吞掉它，是因为"列表是兜底来的"
                  这件事必须让用户知道，否则他会以为接口真的只支持这几个模型。

        为什么失败要静默降级到 OPENAI_MODELS，而不是直接报错：
          /v1/models 不是 OpenAI 兼容接口的强制项，不少中转站根本没有这个路由。
          切模型这件事不能因为"列不出清单"就完全用不了——至少要让手写清单的人能切。
        """
        error: Optional[str] = None
        try:
            page = self.client.with_options(timeout=timeout).models.list()
            # 用 set 去重：部分中转站会把同一个模型以不同 owner 重复列好几遍，
            # 列表里出现两行一样的名字，用户会以为是 bug。
            names = sorted({
                str(getattr(item, "id", "") or "").strip()
                for item in (getattr(page, "data", None) or [])
            } - {""})
            if names:
                return names, "接口 /v1/models", None
            # 返回 200 但一条都没有：当失败处理，继续往下走兜底清单
            error = "接口返回了空列表"
        except Exception as exc:  # 网络、鉴权、404、超时……一律走兜底，不让 /model 崩掉
            # 带上异常类型：只打 str(exc) 时，超时之类的异常消息可能是空的，
            # 界面上会显示成"读取失败："，什么线索都没有。
            error = f"{type(exc).__name__}: {exc}"

        raw = os.getenv("OPENAI_MODELS") or ""
        # 中文逗号也当分隔符：用户手写 .env 时混进全角逗号太常见，
        # 而那种情况下的表现是"整个字符串被当成一个模型名"，极难自查。
        fallback = [piece.strip() for piece in raw.replace("，", ",").split(",") if piece.strip()]
        if fallback:
            return sorted(set(fallback)), "环境变量 OPENAI_MODELS", error

        return [], "（没有可用的模型清单）", error

    _usage_lock = threading.Lock()

    def _record_usage(self, token_usage):
        # 多个模型流在不同执行器线程完成，共用总账的读改写需要一次完成。
        with self._usage_lock:
            self._accumulate_usage(token_usage)

    def _accumulate_usage(self, token_usage):
        """把一次请求的用量记到总账上（2026-11-06 第 6 轮新增；第 8.2 轮补了分母）

        记三样东西：
          - 花费：有些中转站会返回 cost 字段，没有就算 0
          - 缓存命中量：Anthropic 返回 cache_read_input_tokens，
            OpenAI 返回 prompt_tokens_details.cached_tokens，两种都试一下
          - 输入总量：命中率的分母

        为什么分母要分情况算（第 8.2 轮）？
          两家对 "prompt_tokens" 的定义不一样，
          混着算会得出超过 100% 的命中率，那个数字一眼就是错的：

            OpenAI 系：prompt_tokens 已经把缓存命中部分算进去了，
                      所以分母就是 prompt_tokens。
            Anthropic 系：input_tokens 不含缓存读写，
                      真正喂进去的是 input + cache_read + cache_creation，
                      三个加起来才是分母。

        怎么区分？OpenAI 一定带 prompt_tokens_details 这个对象，
        Anthropic 系则会出现 cache_read_input_tokens 字段。
        """
        if token_usage is None:  # 没用量就没什么可记的
            return
        extra = getattr(token_usage, "model_extra", {}) or {}
        if isinstance(extra, dict):
            self._total_cost += extra.get("cost", 0) or 0

        prompt_tokens = getattr(token_usage, "prompt_tokens", 0) or 0  # 输入 token（口径随厂商变）
        details = getattr(token_usage, "prompt_tokens_details", None)

        cached = 0
        if details is not None:  # OpenAI 口径
            cached = getattr(details, "cached_tokens", 0) or 0

        cache_read = getattr(token_usage, "cache_read_input_tokens", 0) or 0  # Anthropic 口径
        cache_creation = getattr(token_usage, "cache_creation_input_tokens", 0) or 0
        if not cached:  # OpenAI 没给，就试 Anthropic 的字段名
            cached = cache_read

        if details is not None:  # OpenAI：prompt_tokens 已包含缓存部分
            total_input = prompt_tokens
        elif cache_read or cache_creation:  # Anthropic：input 不含缓存，要把两块加回来
            total_input = prompt_tokens + cache_read + cache_creation
        else:  # 什么缓存字段都没有：分母就是普通输入
            total_input = prompt_tokens

        # 兜底：万一只拿到 cached、没拿到 prompt_tokens（部分中转站会这样），
        # 至少别让分母小于分子，否则命中率会算出 300% 这种笑话。
        total_input = max(total_input, cached)

        self._cached_tokens += cached or 0
        self._prompt_tokens += total_input or 0

    def get_completion(self, request_params: Dict[str, Any], model: Optional[str] = None, *, fallback=False) -> Tuple[Any, Any]:
        """
        发一次"普通"请求（非流式）：等模型把话全部说完，一次性拿到结果。

        参数 request_params：一个字典，里面装着 messages（消息列表）、tools（工具清单）等
        返回：一个元组 (模型回复对象, token 用量)
        """
        # 主请求和兼容回退共用同一份输入，修改副本以免污染原请求。
        request_params = dict(request_params)

        # 本函数的契约是"一次性拿到完整结果"，所以即使上游残留了流式参数也必须清掉。
        request_params["stream"] = False
        # stream_options 只在 stream=True 时有意义；孤零零留着，OpenAI 官方接口会直接 400。
        request_params.pop("stream_options", None)

        # 【第 18 轮】允许调用方在 request 里指定模型（子 agent 的 model 字段走这条路）。
        #   优先级：显式传参 > request 里已有的 model > 全局 self.model。
        #   为什么要读 request_params 里已有的值：改前这里是无条件覆盖，
        #   调用方就算在 request 里塞了 model 也会被抹掉，子 agent 的模型覆盖就永远不生效。
        request_params["model"] = model or request_params.get("model") or self.model
        # 明确拒绝流参数时切换一次，关闭回退请求自身的重试。
        client = self.client.with_options(max_retries=0) if fallback else self.client
        response = client.chat.completions.create(**request_params)
        self._record_usage(response.usage)
        choice = response.choices[0]
        message = _finish_message(choice.message, choice.finish_reason)
        if not fallback and message.completion_status != "stop":
            raise ValueError(f"普通回复未完成（{message.completion_status}）")
        return message, response.usage

    def get_completion_stream(self, request_params: Dict[str, Any]) -> Generator[Any, None, None]:
        """
        发一次"流式"请求：模型说一点，我们就收一点。

        这是个"生成器函数"（函数体里有 yield），调用它不会立刻执行，
        而是返回一个可以一段段取值的对象，用 for 循环去取。
        """
        # 先复制参数，保留任务指定的模型。流选项仅在副本中生效。
        request_params = dict(request_params)
        request_params["model"] = request_params.get("model") or self.model  # 填模型名（子 agent 可覆盖）
        request_params["stream"] = True  # 告诉接口：我要流式返回，别憋到最后才给我
        request_params["stream_options"] = {"include_usage": True}
        # 额外要求：最后也要告诉我用了多少 token（不加这句，流式模式下往往拿不到用量）

        # 建连期间也可能收到 Esc。保留本次控制器，让迟到的响应一建立就关闭。
        control = current_context().stream_control
        try:
            stream = self.client.chat.completions.create(**request_params)
        except Exception as exc:
            raise _stream_failure(exc, opening=True) from exc

        token_usage = None
        finish_reason = None
        try:
            if control is not None and not control.bind(stream):
                return
            full_content = ""  # 攒文字用的字符串，最后拼成完整的回复
            # 并行分片允许交错到达，末尾按 index 排序后再验证是否缺项。
            tool_calls = {}
            # 【第 30 轮】工具参数心跳的累积字数与上次发送时刻。
            #   用 time.monotonic() 而不是 time.time()：前者不受系统时钟被用户/校时
            #   服务回拨影响，节流窗口不会突然变成负数或好几秒。
            tool_pending_chars = 0
            last_tool_heartbeat = time.monotonic()

            for chunk in stream:  # 一段一段地读数据流，每个 chunk 就是一小片
                # usage 可能独占尾包，也可能与正文、结束标志同包。
                if getattr(chunk, "usage", None) is not None:
                    token_usage = chunk.usage
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                if finish_reason is not None:
                    raise ValueError("结束标志后又收到模型输出")
                finish_reason = getattr(choice, "finish_reason", None)
                delta = choice.delta
                if delta is None:
                    continue

                # 【第 28 轮】推理模型的思考过程在 reasoning_content 里。
                #   它不是 OpenAI 标准字段，SDK 不认，会被塞进 model_extra；
                #   拿不到就是普通模型（gpt-4o 等），走原来的逻辑。
                #   只把"字数"交给界面当心跳，内容一个字都不向上传（见 ThinkingChunk）。
                extra = getattr(delta, "model_extra", None) or {}
                reasoning = extra.get("reasoning_content") or ""
                if reasoning:
                    yield ThinkingChunk(len(reasoning))

                if delta.content:
                    # delta 是"增量"的意思：这一片里新增的那点文字
                    # 如果这篇有文字，才进这个分支
                    content_chunk = delta.content  # 取出这一小段文字
                    full_content += content_chunk  # 拼到大字符串上
                    yield content_chunk  # 立刻把它交出去（界面收到就能马上显示出来）

                # Handle tool calls
                if hasattr(delta, 'tool_calls') and delta.tool_calls:
                    # 如果这一片里带着"工具调用申请"（申请也是一点一点传过来的）
                    for tool_call_delta in delta.tool_calls:  # 一次可能有多个申请
                        # 先收集心跳，再按工具序号拼接同一批参数。
                        fn_delta = getattr(tool_call_delta, "function", None)
                        if fn_delta:
                            tool_pending_chars += len(fn_delta.name or "") + len(fn_delta.arguments or "")
                        index = tool_call_delta.index
                        if index is None or index < 0:
                            raise ValueError("工具分片缺少有效序号")
                        if index not in tool_calls:
                            tool_calls[index] = {
                                "id": None, "type": "function",
                                "function": {"name": None, "arguments": ""},
                            }
                        call = tool_calls[index]
                        if tool_call_delta.id:
                            if call["id"] not in (None, tool_call_delta.id):
                                raise ValueError("同一工具调用的 ID 发生变化")
                            call["id"] = tool_call_delta.id
                        if fn_delta:
                            function = call["function"]
                            if fn_delta.name:
                                if function["name"] not in (None, fn_delta.name):
                                    raise ValueError("同一工具调用的名称发生变化")
                                function["name"] = fn_delta.name
                            function["arguments"] += fn_delta.arguments or ""

                    # 【第 30 轮】按时间节流把心跳交出去，让界面知道这段静默不是死机。
                    #   判断放在"一个 chunk 收完"而不是"每片 delta"，是为了把同一 chunk
                    #   里的多片合并成一个心跳；按时间不按字数，是因为参数生成速度不稳定，
                    #   按字数会出现"半天不亮、忽然连闪几下"。
                    #   流结束时若还剩下不足一个窗口的字符，不必补发：紧接着就要 yield
                    #   完整的 ChatCompletionMessage，界面马上会打出工具调用头。
                    if tool_pending_chars and (time.monotonic() - last_tool_heartbeat) >= TOOL_HEARTBEAT_INTERVAL:
                        yield ToolCallChunk(tool_pending_chars)
                        tool_pending_chars = 0
                        last_tool_heartbeat = time.monotonic()

            # 并行批次中缺一项就整组停止，避免只执行前半批。
            formatted_tool_calls = None
            if finish_reason == "tool_calls" and tool_calls:
                ordered = [tool_calls[i] for i in sorted(tool_calls)]
                contiguous = max(tool_calls) == len(tool_calls) - 1
                if contiguous and all(tc["id"] and tc["function"]["name"] for tc in ordered):
                    formatted_tool_calls = [ChatCompletionMessageFunctionToolCall(**tc) for tc in ordered]

            # Return standard ChatCompletionMessage object
            message = ChatCompletionMessage(
                # 把攒好的内容，包装成一个"标准回复对象"，让上层代码不用区分流式和非流式
                content=full_content,  # 完整文字
                role="assistant",  # 角色是"助手"（模型）
                tool_calls=formatted_tool_calls,  # 工具申请
                refusal=None,  # 拒答信息，这里没有
                annotations=None,  # 注释信息，这里没有
                audio=None,  # 语音信息，这里没有
                function_call=None,  # 旧的函数调用字段，这里不用
                reasoning=None  # 推理过程字段，这里不用
            )

            message.usage = token_usage
            _finish_message(message, finish_reason, saw_calls=bool(tool_calls))
        except Exception as exc:
            raise _stream_failure(exc, opening=False) from exc
        finally:
            # 以本次请求最后收到的累计快照记一次。断流和关闭生成器也走这里。
            try:
                if control is not None:
                    control.release()
                else:
                    close = getattr(stream, "close", None)
                    if close is not None:
                        close()
            finally:
                if token_usage is not None:
                    self._record_usage(token_usage)

        yield message
