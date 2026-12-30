# =============================================================================
# 文件：src/core/tool_output_store.py
# 作用：把过长的工具输出原文落盘保存，供模型按需用 file_read 取回。
#
# 【一、改前哪里疼】（2026-12-26 第 37 轮）
#   第 9 轮起，工具输出超过 MAX_TOOL_OUTPUT_CHARS（默认 30000 字符）时，
#   Conversation._truncate_tool_output 只保留"开头 70% + 结尾 30%"，
#   中间整段丢弃。结果是**不可逆**的：
#     · 模型想查中间某段报错 → 历史里已经没了
#     · 只能重新跑一遍命令（如果命令有副作用/很慢，代价更大）
#   而实际场景里，长输出往往恰好是"中间某一段最关键"（比如构建日志里
#   某一行警告、测试输出中间那个失败用例）。
#
# 【二、改后怎么存】
#   完整原文写到用户目录下：
#     ~/.thinker/tool-results/<会话id>/<工具调用id>.txt
#   消息历史里只放"头 + 尾 + 省略说明 + 文件绝对路径"。
#   模型如果需要中间内容，用已有的 file_read 工具读这个路径（支持
#   offset / limit 分段），不需要新工具、也不增加依赖。
#
#   为什么按会话分子目录：
#     · tool_call_id 只保证"同一会话内"唯一，不同会话理论上可能撞；
#     · 用户想手动翻/删某次会话的产物时，按会话目录一找一个准。
#   为什么目录放在 ~/.thinker 下而不是项目目录：
#     · 不污染用户的 git 工作区（.thinker/ 下可能已有技能文件，别混进来）；
#     · 和会话存档 ~/.thinker/sessions 同属"本机运行时数据"。
#
# 【三、失败时怎么办（不能为了省 token 把对话弄崩）】
#   写盘失败（磁盘满、目录只读）时，save_tool_output 抛 OSError，
#   由调用方（Conversation）接住并退回旧的截断文本；对话继续，只是丢掉了
#   "可回读全文"这份便利。绝不能因为"保存失败"导致工具调用消息都写不进去——
#   那会直接让 tool_call 配对断裂、整轮对话 400。
# =============================================================================

import hashlib  # 文件名被清洗/截断后可能撞名，用短哈希兜底唯一性
import os  # 临时文件 + os.replace 做原子替换
import re  # 清洗文件名里不安全的字符
from contextvars import ContextVar
from threading import Lock
from uuid import uuid4
from pathlib import Path  # 路径操作
from typing import Optional  # 类型标注

# 所有外置工具结果的根目录（可用测试里替换成临时目录，避免写用户家目录）
TOOL_RESULTS_DIR = Path("~/.thinker/tool-results")

# 文件名主体最长保留多少字符。
# 为什么限长：Windows 单段文件名上限 255 个字符，某些 API 生成的 tool_call_id
# 又臭又长（带时间戳/请求 id）；留出目录路径和 .txt 后缀的余量，取 100 足够。
_MAX_NAME_LEN = 100

# 清洗后只保留 ASCII 字母、数字、点、下划线、连字符。
# 为什么不用中文/其他字符：id 本身是接口生成的 ASCII；保留中文没有收益，
# 反而在跨平台/终端转义时多出麻烦。中文文件名不是这里的需求。
_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_component(raw: Optional[str], fallback: str) -> str:
    """把一个任意字符串清洗成安全的"单层路径名"

    参数 raw：原始字符串（会话 id / 工具调用 id）。
    参数 fallback：清洗后为空时用的兜底名。
    返回：不含路径分隔符、不是 "."/".."、长度受限的文件名片段。

    为什么清洗完还要拼哈希：
      不同 id 可能在清洗后变成同一个名字（比如 "a/b" 和 "a?b" 都成 "a_b"），
      直接覆盖会互相踩。在被截断/被改动过时拼上原串的 8 位 sha1，
      既保证唯一，又对普通正常 id（无需改动）保持人类可读的原名。
    """
    original = raw or ""  # None 统一成空串
    cleaned = _SAFE_RE.sub("_", original).strip("._")
    # strip("._")：去掉首尾的点和下划线，避免产生隐藏文件（.xyz）
    # 以及 Windows 不喜欢的结尾点号。
    if not cleaned:  # 空串 / 全是特殊字符
        cleaned = fallback

    changed = cleaned != original  # 记录是否发生过清洗/截断
    original_len = len(cleaned)
    if original_len > _MAX_NAME_LEN:  # 太长：截断
        cleaned = cleaned[:_MAX_NAME_LEN]
        changed = True

    if changed:  # 被改过就可能撞名，拼 8 位哈希保证唯一
        digest = hashlib.sha1(original.encode("utf-8", errors="ignore")).hexdigest()[:8]
        cleaned = f"{cleaned}-{digest}"
    return cleaned


def session_key_from_store(session: object) -> str:
    """从当前会话句柄里取出会话 id（用作外置结果的子目录名）

    参数 session：Conversation._session（SessionStore）或 None。
    返回：会话 id 字符串；取不到时返回 "detached"。

    为什么用 Path(session.path).stem 而不是别的：
      SessionStore 没有单独的 id 字段，但约定"文件名就是 id"
      （见 SessionStore.create：session_id = new_session_id()，文件名 f"{id}.jsonl"）。
      取 .stem 就能拿到同一串 id；裸测试对象没有 _session 时走 detached 兜底，
      不影响主流程。
    """
    path = getattr(session, "path", None)  # SessionStore 一定有个 path 属性
    if path is None:
        return "detached"
    return session_key_from_path(path)


def session_key_from_path(path):
    name = Path(path).name
    # 兼容归档后缀（.jsonl.gz）和正常后缀（.jsonl）：按最长后缀先剥
    if name.endswith(".jsonl.gz"):
        return name[: -len(".jsonl.gz")] or "detached"
    return Path(name).stem or "detached"


def save_tool_output(text: str, session_key: str, tool_call_id: str) -> Path:
    """把一段工具输出原文写到磁盘，返回它的绝对路径

    参数 text：完整原文（UTF-8 文本）。
    参数 session_key：会话 id（来自 session_key_from_store）。
    参数 tool_call_id：这次工具调用的 id（用来命名文件、避免互相覆盖）。
    返回：写入文件的绝对路径（Path，已 resolve）。
    异常：目录创建/写入失败时抛 OSError，由调用方兜底成旧式截断。

    为什么先写 .tmp 再 os.replace：
      写到一半崩溃（断电/进程被杀）时，原始 .txt 不会变成半截文件；
      下次同一 id 重新保存会覆盖成完整版，而不是留下"看似存在、其实截断"
      的坏外置文件误导模型。
    """
    base = Path(TOOL_RESULTS_DIR).expanduser()
    session_component = _safe_component(session_key, "detached")
    call_component = _safe_component(tool_call_id, "call")
    directory = base / session_component
    directory.mkdir(parents=True, exist_ok=True)  # 首次外置时自动建目录

    target = directory / f"{call_component}.txt"
    tmp = directory / f".{call_component}.txt.tmp"
    # 用 newline="\n" 统一换行：模型用 file_read 读时行号/字节数更稳定，
    # 不会因 Windows 的 \r\n 让用户对着两个平台的偏移量困惑。
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(tmp, target)  # 原子替换（Windows 上同盘符覆盖也成立）
    return target.resolve()


# 跟随当前协程，工具参数里不接受模型指定的存储目录。
output_scope = ContextVar("output_scope", default=("detached", "call"))
MAX_STREAM_BYTES = 16 * 1024 * 1024
MAX_SESSION_BYTES = 64 * 1024 * 1024
_publish_lock = Lock()
_stream_name = re.compile(r".+\.[0-9a-f]{32}\.(stdout|stderr)\.log")


def _directory(session_key):
    base = Path(TOOL_RESULTS_DIR).expanduser().resolve()
    folder = base / _safe_component(session_key, "detached")
    if folder.is_symlink() or folder.resolve() != folder:
        raise OSError("无效的会话目录")
    return folder


def clean_command_logs(session_key):
    """用户确认删除旧会话后，清理对应命令日志及异常退出遗留的暂存文件。"""
    folder = _directory(session_key)
    freed = 0
    with _publish_lock:
        if folder.is_dir():
            for path in folder.iterdir():
                name = path.name.removesuffix(".tmp")
                if _stream_name.fullmatch(name) and not path.is_symlink() and path.is_file():
                    size = path.stat().st_size
                    path.unlink()
                    freed += size
    return freed


class CommandLog:
    """每条管道一个写入器。写入失败后仍持续排空管道，由调用方维护预览。"""

    def __init__(self, name):
        if name not in ("stdout", "stderr"):
            raise ValueError("未知的命令输出流")
        self.name = name
        self.total = 0
        self.path = None
        self.error = ""
        self._handle = None
        self._tmp = None

    def write(self, data):
        if self.error:
            return
        if self.total > MAX_STREAM_BYTES:
            self.error = "超过单流容量上限"
            self.abort()
            return
        try:
            if self._handle is None:
                session, call = output_scope.get()
                folder = _directory(session)
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                name = f"{_safe_component(call, 'call')}.{uuid4().hex}.{self.name}.log"
                tmp = folder / (name + ".tmp")
                flags = os.O_EXCL | os.O_CREAT | os.O_WRONLY | getattr(os, "O_BINARY", 0)
                descriptor = os.open(tmp, flags, 0o600)
                self._tmp = tmp
                try:
                    self._handle = os.fdopen(descriptor, "wb")
                except OSError:
                    os.close(descriptor)
                    raise
            if self._handle.write(data) != len(data):
                raise OSError("写入不完整")
        except OSError as exc:
            self.error = f"保存失败（{type(exc).__name__}）"
            self.abort()

    def publish(self, head, tail):
        if not self._handle and not self.error:
            if len(head) + len(tail) != self.total:
                self.error = "缺少原始字节"
                return
            self.write(head + tail)
        if self.error or not self._handle:
            return
        try:
            self._handle.close()
            if self._tmp.stat().st_size != self.total:
                self.error = "落盘字节数不符"
                return
            target = self._tmp.with_suffix("")
            with _publish_lock:
                used = sum(p.stat().st_size for p in target.parent.iterdir()
                           if _stream_name.fullmatch(p.name) and not p.is_symlink())
                if used + self.total > MAX_SESSION_BYTES:
                    self.error = "超过会话容量上限"
                    return
                os.replace(self._tmp, target)
                self.path = target
        except OSError as exc:
            self.error = f"保存失败（{type(exc).__name__}）"
        finally:
            self.abort()

    def abort(self):
        if self._handle is not None:
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None
        if self._tmp is not None:
            try:
                self._tmp.unlink(missing_ok=True)
                self._tmp = None
            except OSError:
                self.error = "临时文件清理失败"

    def reference(self):
        label = f"{self.name}（{self.total} 字节）"
        if self.path:
            return f"{label} 完整原文已保存到：{self.path}"
        return f"{label} 原文不完整，仅有预览：{self.error}"
