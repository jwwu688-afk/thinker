"""第 43 轮：只对本次请求的副本做兜底，保留原始工具历史。"""
import json
import re
from dataclasses import dataclass

from core.history.history_manager import (
    align_top_cut, estimate_messages_tokens, estimate_tokens, message_text,
)


class ContextLimitError(ValueError):
    """请求无法在保护用户目标和最近调用的前提下发送。"""


def output_reserve(window):
    return min(4096, max(1, window // 8))


def message_cost(messages):
    # 正文和调用参数由原估算器处理，额外计入工具名、ID 和回执关联字段。
    total = estimate_messages_tokens(messages)
    for message in messages:
        total += estimate_tokens(message.get("tool_call_id") or "")
        total += estimate_tokens(message.get("name") or "")
        for call in message.get("tool_calls") or []:
            if isinstance(call, dict):
                name = call.get("function", {}).get("name", "")
                key = call.get("id")
            else:
                name = getattr(getattr(call, "function", None), "name", "")
                key = getattr(call, "id", "")
            total += 8 + estimate_tokens(name) + estimate_tokens(key or "")
    return total


@dataclass(frozen=True)
class RequestBudget:
    window: int
    tools: int

    @classmethod
    def for_tools(cls, window, tools):
        schema = json.dumps(tools, ensure_ascii=False) if tools else ""
        return cls(window, estimate_tokens(schema))

    @property
    def input_limit(self):
        return self.window - output_reserve(self.window)

    @property
    def available(self):
        return self.input_limit - self.tools

    def check(self, messages, reason):
        used = message_cost(messages)
        if used > self.available:
            raise ContextLimitError(
                f"上下文超限，已停止发送。{reason}。消息约 {used:,}，工具定义约 {self.tools:,}，"
                f"预留输出 {output_reserve(self.window):,}，窗口 {self.window:,} token。"
                "请缩短输入、精简工具或切换到窗口更大的模型。"
            )


def _protected_tail(messages, goal, groups):
    """从最后一条用户指令之后按 assistant 调用组倒数，整批保留并行回执。"""
    calls = [i for i, m in enumerate(messages)
             if i > goal and m["role"] == "assistant" and m.get("tool_calls")]
    if not calls:
        return len(messages)
    return calls[-groups] if len(calls) >= groups else calls[0]


async def fit_messages(history, messages, budget):
    """输入已经修复并打好缓存标记。所有替换仅作用于发送副本。"""
    used = message_cost(messages)
    if used <= budget.available:
        return messages

    # 先保护三组，再按需要缩到最后一整组。每次只修改回执正文。
    goal = next((i for i in reversed(range(len(messages))) if messages[i]["role"] == "user"), -1)
    originals = {}
    start = 0
    for groups in (3, 1):
        stop = _protected_tail(messages, goal, groups)
        for index in range(start, stop):
            m = messages[index]
            if m["role"] != "tool" or not m.get("name") or not history._is_repeatable_tool(m["name"]):
                continue
            text = message_text(m)
            if len(text) <= 160:
                continue
            before = message_cost([m])
            short = text[:64] + "\n[早期工具结果已折叠，完整内容保留在历史中]\n" + text[-48:]
            candidate = dict(m, content=[{"type": "text", "text": short}])
            saved = before - message_cost([candidate])
            if saved > 0:
                originals[index] = m["content"]
                m["content"] = candidate["content"]
                used -= saved
                if used <= budget.available:
                    return messages
        start = stop

    if goal < 0:
        budget.check(messages, "缺少可安全划分的用户任务")
        return messages
    # 切点与最后一整组调用的起点对齐。
    cut = align_top_cut(messages, stop if stop < len(messages) else goal + 1)
    head = [m for m in messages[:cut] if m["role"] == "system"]
    target = messages[goal]
    tail = messages[cut:]
    budget.check(head + [target] + tail, "系统消息、用户目标或最近调用组过大")
    # 从原文提取决定和引用，摘要输入再按摘要模型的窗口裁剪。
    source = []
    for i, m in enumerate(messages[:cut]):
        if i == goal or m["role"] == "system":
            continue
        source.append(dict(m, content=originals[i]) if i in originals else m)
    if not source or all(history._is_compression_notice(m) for m in source):
        budget.check(messages, "缺少可摘要的早期步骤")
        return messages
    summary = await history._summarize_if_possible(source)
    if not summary:
        budget.check(messages, "早期步骤摘要失败")
        return messages
    notice = history._create_compression_notice(messages, summary)
    # 把用户目标放回原有时间顺序，避免把旧会话的决定当作新指令。
    if any(m["role"] == "user" for m in source):
        result = head + notice + [target] + tail
    else:
        result = head + [target] + notice + tail
    budget.check(result, "摘要后仍超出预算")
    return result


_REFERENCE = re.compile(r"[\w./\\-]{1,160}\.[a-zA-Z0-9]{1,12}\b")
_DECISION = re.compile(r"决定|决策|确定采用|已选择|必须|禁止|约束|结论|decision|decided|must\b", re.I)


def clip_transcript(text, limit):
    """在首尾之间留出独立空间，摘录中段的决定和文件引用。"""
    if len(text) <= limit:
        return text
    marker = "\n... [中段节选] ...\n"
    if limit < 100:
        return text[:max(0, limit)]
    space = limit - len(marker)
    head = space // 2
    tail = space // 4
    middle = text[head:-tail]
    notes = []
    paths = []
    for line in middle.splitlines():
        if len(notes) >= 24 and len(paths) >= 32:
            break
        match = _DECISION.search(line)
        if match and len(notes) < 24:
            notes.append(line[max(0, match.start() - 40):match.end() + 140])
        if len(paths) < 32:
            for ref in _REFERENCE.finditer(line):
                path = ref.group()[-160:]
                if path not in paths:
                    paths.append(path)
                if len(paths) == 32:
                    break
    room = space - head - tail
    refs = "\n".join(paths)[:room // 2] if paths else ""
    excerpt = (refs + "\n" + "\n".join(notes))[:room]
    head += room - len(excerpt)
    return text[:head] + marker + excerpt + text[-tail:]
