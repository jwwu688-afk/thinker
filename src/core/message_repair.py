# =============================================================================
# 文件：src/core/message_repair.py
# 作用：在把历史消息发回模型之前，补齐"有请求、没结果"的工具调用。
#
# 【一、为什么需要这个文件】（2026-12-26 第 37 轮）
#   OpenAI / Anthropic 的消息格式有一条硬规矩：
#     只要 assistant 消息里带了 tool_calls，后面就必须跟齐同样数量的
#     tool 消息（用 tool_call_id 一一对应）。少一条，接口直接返回 400。
#
#   而 thinker 的会话文件是"每来一条消息就追加一行"（core/session.py）。
#   如果进程在"工具正在执行"时被杀掉 / 断电 / 强制关窗口，磁盘上可能是：
#     {"role":"assistant","tool_calls":[call_1, call_2]}   ← 已经写进去了
#     （进程在这里没了；call_1 的结果还没写、call_2 的结果更没写）
#   然后用户第二天用 `--continue` 或 `/resume` 恢复这个会话：
#     历史里只有 assistant 的请求，没有对应的 tool 结果。
#   第一次请求就会被接口 400 拒掉，而且因为会话文件只追加、不重写，
#   这个会话看似"永久坏了"，只能 /clear 丢掉上下文。
#
# 【二、修法：不是删请求，而是补一条"失败的回执"】
#   为什么不能把 assistant 那条带 tool_calls 的消息删掉：
#     1. 那等于凭空删除模型说过的话，前面/后面的对话关系可能变得不自然地断掉；
#     2. 更关键的是，该轮工具其实可能已经执行了一半（例如已经改了文件），
#        删掉记录会让模型完全不知道"刚才发生过什么"。
#   补一条合成的 tool 消息告诉模型"这次调用被中断了、没有拿到结果"：
#     · 接口格式立刻合法；
#     · 模型能看到"上次某工具没结果"，从而决定是重试还是先检查现场。
#
# 【三、为什么只在"读历史/发请求"时修，而不改会话文件】
#   会话文件是 append-only 的事实记录：当时确实中断了，不该被悄悄涂改。
#   修复只作用于"发出去的那份消息副本"：
#     · load_messages_for_resume 的返回值（恢复后内存里的历史）
#     · _get_messages_with_cache_mark 返回的请求副本（兜底，防运行时中断）
#   同一个文件下次再恢复，再修一遍即可，结果完全一样（幂等）。
# =============================================================================

from typing import Any, List  # 类型标注：兼容项目现有的写法

# 合成回执的文字。写清"被中断、没有结果"就够，不教模型具体怎么做——
# 它看到工具没返回结果，结合上下文自己判断重试还是换方法更可靠。
_INTERRUPTED_TOOL_TEXT = (
    "[工具调用被中断：上一轮没有返回该工具的执行结果。"
    "如果你仍需要这个结果，请重新调用；否则请基于已有信息继续。]"
)


def _get_field(message: Any, key: str, default: Any = None) -> Any:
    """从一条消息里取字段，字典和对象两种形态都支持

    为什么需要两条分支：
      会话文件里读回来的是 dict；运行时 SDK/测试里可能是带属性的对象。
      消息修复会在恢复路径和请求路径都被调用，两种形态都会遇到。
    """
    if isinstance(message, dict):
        return message.get(key, default)
    return getattr(message, key, default)


def _role_of(message: Any) -> str:
    """取消息的 role，统一成纯字符串

    为什么要 getattr(role, 'value', role)：
      history_manager 里定义了 `class Role(str, Enum)`，枚举成员虽然本质上
      是字符串，但 str(Role.ASSISTANT) 在不同 Python 版本里可能给出
      "Role.ASSISTANT" 而不是 "assistant"；取 .value 才稳。
    """
    role = _get_field(message, "role", "")
    return getattr(role, "value", role) or ""


def _call_info(call: Any) -> tuple:
    """从一次 tool_call 里取出 (id, name)，取不到就用安全默认值

    兼容两种常见结构（会话文件里的 normalize_message 产物，和 SDK 原始对象）：
      {"id": "call_1", "function": {"name": "file_read", ...}}
      {"id": "call_1", "name": "file_read", ...}
    返回 ("", "") 表示这条调用连 id 都没有——没有 id 就没法配对，
    跳过它比硬塞一条可能对不上的回执安全。
    """
    if isinstance(call, dict):
        call_id = call.get("id") or ""
        name = call.get("name") or ""
        function = call.get("function")
    else:
        call_id = getattr(call, "id", "") or ""
        name = getattr(call, "name", "") or ""
        function = getattr(call, "function", None)

    if not name and function is not None:
        if isinstance(function, dict):
            name = function.get("name") or ""
        else:
            name = getattr(function, "name", "") or ""
    return str(call_id), str(name or "unknown")


def _tool_calls_of(message: Any) -> List[Any]:
    """取 assistant 消息里的 tool_calls 列表；没有/类型不对返回空列表

    为什么要判断类型：坏消息或测试数据里 tool_calls 可能是 None、字典甚至字符串；
    直接迭代一个非列表可能把字符/键当成调用，或在 None 上抛 TypeError。
    这里统一返回空列表/列表，让调用方不用到处 try。
    """
    if _role_of(message) != "assistant":  # 只有 assistant 才会发起工具调用
        return []
    calls = _get_field(message, "tool_calls")
    if isinstance(calls, (list, tuple)):
        return list(calls)
    return []


def _make_synthetic_tool_message(call_id: str, name: str) -> dict:
    """造一条"工具调用被中断"的合成 tool 结果

    为什么用内容块列表而不是纯字符串：
      项目里 tool 消息的 content 统一是 [{"type":"text","text":...}]，
      和 Conversation._add_tool_response 生成的结构保持一致；
      下游做缓存标记/估算文本时也按这个结构读，避免出现两种格式。
    """
    return {
        "role": "tool",  # 必须是 tool 角色，才能回应 assistant 的 tool_calls
        "tool_call_id": call_id,  # 和缺失的那次请求配对（缺它接口必 400）
        "name": name,  # 辅助展示；有些接口不要求，但带上更完整
        "content": [{"type": "text", "text": _INTERRUPTED_TOOL_TEXT}],
    }


def repair_dangling_tool_calls(messages: List[Any]) -> List[Any]:
    """补齐所有"只有 assistant 请求、没有 tool 结果"的调用（幂等）

    参数 messages：按时间顺序排列的消息列表（可以是 dict 或消息对象）。
    返回：一个新的列表；有缺失时在**对应 assistant 消息之后**插入合成 tool
          消息，其余消息原样保留（不修改原列表里的消息对象）。

    算法：
      1. 从左到右扫描；
      2. 遇到带 tool_calls 的 assistant 消息，就把紧随其后、连续的 tool 消息
         当作它的"已收到回执"（标准格式里 tool 结果必须紧跟请求）；
      3. 对每个有 id 但没回执的调用，按调用顺序补一条合成回执；
      4. 如果 assistant 后面紧跟的已经不是 tool 消息（比如进程中断后用户又发了
         新消息），缺失的回执就插在 assistant 之后、下一条消息之前——保证
         tool 结果永远紧跟在它的请求后面，不会跑到 user 消息后面去。

    为什么用"紧随其后的连续 tool 消息"来判断已配对，而不是扫全列表：
      同一会话里可能有很多轮工具调用，查全列表容易把后面某轮恰好同 id 的
      结果算到这一轮头上；按"紧跟"判断和接口的格式要求一致。
    """
    repaired: List[Any] = []  # 攒结果，不原地改入参
    index = 0
    total = len(messages)

    while index < total:
        message = messages[index]
        repaired.append(message)

        calls = _tool_calls_of(message)
        if not calls:
            index += 1
            continue

        # ① 先把它后面连续存在的 tool 消息原样搬过来，并记下已有哪些回执。
        #    为什么要连续扫描：正常一轮工具调用就是 assistant → tool → tool → ...
        #    一旦遇到非 tool 消息（新的 user / assistant），这一轮就结束了。
        answered_ids = set()
        cursor = index + 1
        while cursor < total and _role_of(messages[cursor]) == "tool":
            tool_message = messages[cursor]
            replied_id = _get_field(tool_message, "tool_call_id")
            if replied_id:
                answered_ids.add(str(replied_id))  # 转 str 是为了和 call_id 口径统一
            repaired.append(tool_message)
            cursor += 1

        # ② 对缺失的回执，按 assistant 里列出的调用顺序补在 tool 块末尾。
        for call in calls:
            call_id, name = _call_info(call)
            if not call_id or call_id in answered_ids:
                continue  # 没 id 无法合法配对；已有回执的不重复补
            repaired.append(_make_synthetic_tool_message(call_id, name))
            answered_ids.add(call_id)  # 同一 assistant 里重复列同一个 id 也只补一次

        # ③ 跳过已经处理过的那段 tool 消息，继续扫后面的对话
        index = cursor

    return repaired
