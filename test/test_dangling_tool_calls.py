#!/usr/bin/env python3
# =============================================================================
# 文件：test/test_dangling_tool_calls.py
# 作用：验证"悬空工具调用修复"（2026-12-26 第 37 轮新增）
#
# 【为什么必须单独一个测试】
#   这个 bug 只在"工具执行到一半进程被杀、之后又恢复"时出现；
#   平时测试和正常聊天都碰不到。而一旦发生，恢复的会话会永久 400。
#   所以要锁住三件事：
#     1. 缺哪个回执就补哪个，插在 assistant 请求紧后面；
#     2. 原本已配对的回执不能被改/不能重复补（幂等）；
#     3. 恢复到内存时修，但会话文件原样不动（append-only 事实记录）。
#
# 全程离线：只操作内存消息和临时会话文件。
# =============================================================================

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

os.environ.setdefault("OPENAI_API_KEY", "test-key-for-unit-test")
os.environ.setdefault("OPENAI_BASE_URL", "http://127.0.0.1:1/v1")
os.environ.setdefault("OPENAI_MODEL", "test-model")

import core.session as session_module  # noqa: E402
from core.conversation import Conversation  # noqa: E402
from core.message_repair import repair_dangling_tool_calls  # noqa: E402
from core.session import load_messages_for_resume  # noqa: E402

passed = 0
total = 0


def check(name, condition, detail=""):
    global passed, total
    total += 1
    if condition:
        passed += 1
        print(f"  ✓ {name}" + (f"：{detail}" if detail else ""))
    else:
        print(f"  ✗ {name}" + (f"：{detail}" if detail else ""))


def assistant_with_calls(*pairs):
    """pairs: (call_id, tool_name) → 造一条带 tool_calls 的 assistant 消息"""
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": "{}"},
            }
            for call_id, name in pairs
        ],
    }


def tool_reply(call_id, name="file_read", text="ok"):
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "name": name,
        "content": [{"type": "text", "text": text}],
    }


def text_of(message):
    content = message.get("content") if isinstance(message, dict) else ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(block.get("text", "") for block in content if isinstance(block, dict))
    return str(content)


def test_no_dangling_unchanged():
    print("测试: 配对完整时原样返回")
    messages = [
        {"role": "user", "content": "hi"},
        assistant_with_calls(("call_1", "file_read")),
        tool_reply("call_1"),
        {"role": "assistant", "content": "done"},
    ]
    repaired = repair_dangling_tool_calls(messages)
    check("条数不变", len(repaired) == len(messages), f"{len(repaired)} vs {len(messages)}")
    check("顺序不变", repaired == messages)


def test_partial_missing_gets_synthetic_reply():
    print("测试: 多个调用只回了一个，补缺失的那个")
    messages = [
        {"role": "user", "content": "读两个文件"},
        assistant_with_calls(("call_1", "file_read"), ("call_2", "file_grep")),
        tool_reply("call_1", "file_read"),
        {"role": "user", "content": "继续"},
    ]
    repaired = repair_dangling_tool_calls(messages)

    check("多了一条合成回执", len(repaired) == len(messages) + 1)
    check("原列表未被修改", len(messages) == 4)
    synthetic = repaired[3]  # user, assistant, tool(call_1), **synthetic**, user
    check("插在已有 tool 块之后、下一条 user 之前", synthetic.get("role") == "tool" and
          synthetic.get("tool_call_id") == "call_2", str(synthetic))
    check("名字对上", synthetic.get("name") == "file_grep")
    check("内容说明被中断", "被中断" in text_of(synthetic), text_of(synthetic))
    check("call_1 没被重复补", sum(1 for m in repaired if m.get("tool_call_id") == "call_1" and m.get("role") == "tool") == 1)


def test_none_answered_inserts_before_next_message():
    print("测试: 一个回执都没有，补在 assistant 和下一条消息之间")
    messages = [
        {"role": "user", "content": "跑个命令"},
        assistant_with_calls(("call_x", "cmd_runner")),
        {"role": "user", "content": "算了换个问题"},
    ]
    repaired = repair_dangling_tool_calls(messages)

    check("补了一条", len(repaired) == 4)
    check("位置紧跟 assistant", repaired[2].get("role") == "tool" and
          repaired[2].get("tool_call_id") == "call_x")
    check("下一条 user 仍在后面", repaired[3].get("role") == "user" and
          repaired[3].get("content") == "算了换个问题")
    check("合成回执带工具名", repaired[2].get("name") == "cmd_runner")


def test_idempotent():
    print("测试: 修两次结果一样（幂等）")
    messages = [
        {"role": "user", "content": "x"},
        assistant_with_calls(("call_1", "file_read"), ("call_2", "file_read")),
        tool_reply("call_1"),
    ]
    once = repair_dangling_tool_calls(messages)
    twice = repair_dangling_tool_calls(once)
    check("第二次不再增条", len(twice) == len(once), f"{len(twice)} vs {len(once)}")
    check("id 集合相同", [m.get("tool_call_id") for m in twice if m.get("role") == "tool"] ==
          [m.get("tool_call_id") for m in once if m.get("role") == "tool"])


def test_object_style_tool_calls_supported():
    print("测试: SDK 对象形态的 tool_calls 也能修")
    call = SimpleNamespace(id="call_obj", function=SimpleNamespace(name="file_read"))
    messages = [
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "user", "content": "next"},
    ]
    repaired = repair_dangling_tool_calls(messages)
    check("补出工具消息", len(repaired) == 3 and repaired[1].get("tool_call_id") == "call_obj")
    check("名称取到", repaired[1].get("name") == "file_read")


def test_load_messages_for_resume_repairs_but_file_untouched():
    print("测试: 从会话文件恢复时修复，但文件原文不变")
    directory = Path(tempfile.mkdtemp(prefix="thinker_dangling_"))
    session_module.SESSIONS_DIR = directory
    path = directory / "20261226-120000-eeee.jsonl"
    header = {
        "type": "header",
        "v": 1,
        "id": "20261226-120000-eeee",
        "started_at": "2026-12-26T12:00:00",
        "cwd": str(Path.cwd()),
        "model": "test-model",
    }
    raw_messages = [
        {"role": "system", "content": [{"type": "text", "text": "sys"}]},
        {"role": "user", "content": "hi"},
        assistant_with_calls(("call_lost", "cmd_runner")),
    ]
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(header, ensure_ascii=False) + "\n")
        for message in raw_messages:
            handle.write(json.dumps({"type": "message", "message": message}, ensure_ascii=False) + "\n")

    restored = load_messages_for_resume(path)
    check("system 被丢掉", all(m.get("role") != "system" for m in restored))
    check("补了一条中断回执", any(m.get("role") == "tool" and m.get("tool_call_id") == "call_lost" for m in restored),
          str([m.get("role") for m in restored]))

    # 文件本身保持原样（append-only 的事实记录）
    lines = path.read_text(encoding="utf-8").splitlines()
    check("会话文件行数没变（仍是 header + 3 条）", len(lines) == 4, f"{len(lines)} 行")

    # 排查模式 keep_system=True 要保留原始现场，不应注入合成消息
    raw_view = load_messages_for_resume(path, keep_system=True)
    check("keep_system=True 原样返回、不修复", len(raw_view) == 3 and all(m.get("role") != "tool" for m in raw_view))
    shutil.rmtree(directory, ignore_errors=True)


def test_request_path_repairs_even_without_prompt_cache():
    print("测试: 发请求前兜底修复（即使缓存标记关闭也生效）")
    messages = [
        {"role": "system", "content": [{"type": "text", "text": "sys"}]},
        {"role": "user", "content": "hi"},
        assistant_with_calls(("call_runtime", "file_read")),
    ]

    class FakeHistory:
        def should_use_projection(self):
            return False

        def get_current_messages(self):
            # 返回深拷贝的替身（和真实实现口径一致）
            import copy
            return copy.deepcopy(messages)

    conversation = object.__new__(Conversation)
    conversation._history_manager = FakeHistory()
    conversation._api_client = SimpleNamespace(prompt_cache_enabled=False)

    sent = conversation._get_messages_with_cache_mark()
    check("发送副本里已补回执", any(m.get("role") == "tool" and m.get("tool_call_id") == "call_runtime" for m in sent),
          str([m.get("role") for m in sent]))
    check("原始存储没被改", len(messages) == 3)


if __name__ == "__main__":
    print("🧪 悬空工具调用修复（离线）\n")
    try:
        test_no_dangling_unchanged()
        print()
        test_partial_missing_gets_synthetic_reply()
        print()
        test_none_answered_inserts_before_next_message()
        print()
        test_idempotent()
        print()
        test_object_style_tool_calls_supported()
        print()
        test_load_messages_for_resume_repairs_but_file_untouched()
        print()
        test_request_path_repairs_even_without_prompt_cache()
        print()
    finally:
        # 恢复模块级路径，避免影响同进程里后续可能复用的事物
        pass

    if passed == total:
        print(f"🎉 所有测试通过（{passed}/{total}）")
        sys.exit(0)
    print(f"❌ 有 {total - passed} 项失败（{passed}/{total}）")
    sys.exit(1)
