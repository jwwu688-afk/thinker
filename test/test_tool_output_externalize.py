#!/usr/bin/env python3
# =============================================================================
# 文件：test/test_tool_output_externalize.py
# 作用：验证"长工具输出写盘 + 预览 + 路径"（2026-12-26 第 37 轮新增）
#
# 【这个文件最该盯住的三件事】
#   1. 完整原文必须一字不差地落盘，模型用路径能读回来；
#   2. 写进历史的预览仍受上限约束，头尾和路径提示都要在；
#   3. 写盘失败只能降级回旧截断，绝不能让工具结果写不进历史（否则配对断裂 → 400）。
#
# 全程离线：只写临时目录，不碰真实 ~/.thinker。
# =============================================================================

import contextlib
import io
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

import core.tool_output_store as store_module  # noqa: E402
import core.conversation as conversation_module  # noqa: E402
from core.conversation import Conversation  # noqa: E402
from core.limits import MAX_TOOL_OUTPUT_CHARS  # noqa: E402
from core.tool_output_store import (  # noqa: E402
    save_tool_output,
    session_key_from_store,
)

passed = 0
total = 0


def check(name, condition, detail=""):
    """记一次断言（沿用项目里其他测试脚本的输出风格）"""
    global passed, total
    total += 1
    if condition:
        passed += 1
        print(f"  ✓ {name}" + (f"：{detail}" if detail else ""))
    else:
        print(f"  ✗ {name}" + (f"：{detail}" if detail else ""))


def fresh_base_dir() -> Path:
    """建临时根目录，把外置存储指过去，测试结束统一删除"""
    directory = Path(tempfile.mkdtemp(prefix="thinker_tool_results_"))
    store_module.TOOL_RESULTS_DIR = directory
    return directory


def make_conversation(session_path: Path = None) -> Conversation:
    """造一个只带 _session 的裸 Conversation（不走 __init__，避免连 MCP/读密钥）"""
    conversation = object.__new__(Conversation)
    conversation._session = SimpleNamespace(path=session_path) if session_path else None
    return conversation


def test_short_output_untouched():
    print("测试: 短输出原样返回、不落盘")
    base = fresh_base_dir()
    session_path = base / "sessions" / "20261226-120000-aaaa.jsonl"
    conversation = make_conversation(session_path)

    text = "hello world" * 10
    result = conversation._externalize_tool_output(text, SimpleNamespace(id="call_short"))
    check("短文本原样返回", result == text)
    check("没创建外置目录", not (base / "20261226-120000-aaaa").exists())


def test_boundary_not_externalized():
    print("测试: 恰好等于上限不落盘")
    base = fresh_base_dir()
    conversation = make_conversation(base / "20261226-120000-bbbb.jsonl")
    text = "a" * MAX_TOOL_OUTPUT_CHARS

    result = conversation._externalize_tool_output(text, SimpleNamespace(id="call_edge"))
    check("恰好等于上限未被改写", result == text)
    check("上限文件不存在", not (base / "20261226-120000-bbbb").exists())


def test_long_output_saved_with_preview():
    print("测试: 超长输出写盘 + 预览 + 路径")
    base = fresh_base_dir()
    session_path = base / "sessions" / "20261226-120000-cccc.jsonl"
    conversation = make_conversation(session_path)

    head = "HEAD_MARKER_" + "h" * 200
    # 把唯一标记放在明显超出"头 70%"的位置，确保它确实被省略而非留在预览头里
    middle = "m" * MAX_TOOL_OUTPUT_CHARS + "MIDDLE_UNIQUE_MARKER_" + "z" * MAX_TOOL_OUTPUT_CHARS
    tail = "t" * 200 + "_TAIL_MARKER"
    text = head + middle + tail

    result = conversation._externalize_tool_output(text, SimpleNamespace(id="call_long_1"))

    saved_files = list((base / "20261226-120000-cccc").glob("*.txt"))
    check("生成了 1 个外置文件", len(saved_files) == 1, str(saved_files))
    saved_text = saved_files[0].read_text(encoding="utf-8") if saved_files else ""
    check("完整原文一字不差", saved_text == text, f"长度 {len(saved_text)}")

    check("预览比原文短", len(result) < len(text), f"{len(result)} < {len(text)}")
    check("开头保留", result.startswith("HEAD_MARKER_"))
    check("结尾保留", result.endswith("_TAIL_MARKER"))
    check("省略说明在", "中间省略了" in result)
    check("包含绝对路径", str(saved_files[0].resolve()) in result if saved_files else False)
    check("包含 file_read 指引", "file_read 的 offset / limit" in result)
    check("中间关键内容不在预览里（确实被省略）", "MIDDLE_UNIQUE_MARKER" not in result)


def test_save_failure_falls_back_to_legacy_truncate():
    print("测试: 写盘失败退回旧截断并告警")
    base = fresh_base_dir()
    conversation = make_conversation(base / "20261226-120000-dddd.jsonl")
    text = "x" * (MAX_TOOL_OUTPUT_CHARS + 5000)

    original_save = conversation_module.save_tool_output

    def broken_save(*args, **kwargs):
        raise OSError("disk full")

    captured = io.StringIO()
    conversation_module.save_tool_output = broken_save
    try:
        with contextlib.redirect_stderr(captured):
            result = conversation._externalize_tool_output(text, SimpleNamespace(id="call_fail"))
    finally:
        conversation_module.save_tool_output = original_save

    check("没有抛异常", isinstance(result, str))
    check("退回旧截断提示", "中间省略了" in result and "file_read 的 offset / limit" in result)
    check("stderr 有告警", "保存失败" in captured.getvalue(), captured.getvalue().strip())


def test_add_tool_response_wires_externalization():
    print("测试: _add_tool_response 真正走到外置（端到端接线）")
    base = fresh_base_dir()
    session_path = base / "sessions" / "20261226-120000-eeee.jsonl"
    conversation = make_conversation(session_path)

    captured = []
    conversation.add_message = lambda message: captured.append(message)
    tool_call = SimpleNamespace(id="call_e2e", function=SimpleNamespace(name="cmd_runner"))
    text = "BEGIN_" + "x" * (MAX_TOOL_OUTPUT_CHARS + 1000) + "_END"

    conversation._add_tool_response(tool_call, text, is_last_tool=False)

    check("只写入一条 tool 消息", len(captured) == 1, str(len(captured)))
    message = captured[0]
    sent_text = message["content"][0]["text"]
    saved = list((base / "20261226-120000-eeee").glob("*.txt"))
    check("消息带了外置路径", len(saved) == 1 and str(saved[0].resolve()) in sent_text)
    check("tool_call_id 对上", message.get("tool_call_id") == "call_e2e")
    check("落盘文件是完整原文", bool(saved) and saved[0].read_text(encoding="utf-8") == text)


def test_sanitize_keeps_files_inside_session_dir():
    print("测试: 特殊字符的会话/调用 id 不会逃出存储目录")
    base = fresh_base_dir()
    path = save_tool_output("data", "sess/../evil", "call/../../x")
    resolved = path.resolve()

    check("文件路径还在存储根目录下", base.resolve() in resolved.parents, str(resolved))
    check("文件名以 .txt 结尾", path.suffix == ".txt")
    check("内容正确", path.read_text(encoding="utf-8") == "data")
    check("目录只有一层（没有路径穿越）", resolved.parent.parent == base.resolve())


def test_session_key_from_store():
    print("测试: 会话 id 提取（普通文件 / 归档文件 / 没有会话）")
    check(
        "普通 .jsonl",
        session_key_from_store(SimpleNamespace(path=Path("x/20261226-120000-aaaa.jsonl")))
        == "20261226-120000-aaaa",
    )
    check(
        "归档 .jsonl.gz",
        session_key_from_store(SimpleNamespace(path=Path("x/20261226-120000-bbbb.jsonl.gz")))
        == "20261226-120000-bbbb",
    )
    check("没有会话", session_key_from_store(None) == "detached")


if __name__ == "__main__":
    print("🧪 工具输出外置（离线）\n")
    base_dir = None
    try:
        test_short_output_untouched()
        print()
        test_boundary_not_externalized()
        print()
        test_long_output_saved_with_preview()
        print()
        test_save_failure_falls_back_to_legacy_truncate()
        print()
        test_add_tool_response_wires_externalization()
        print()
        test_sanitize_keeps_files_inside_session_dir()
        print()
        test_session_key_from_store()
        print()
    finally:
        shutil.rmtree(store_module.TOOL_RESULTS_DIR, ignore_errors=True)

    if passed == total:
        print(f"🎉 所有测试通过（{passed}/{total}）")
        sys.exit(0)
    print(f"❌ 有 {total - passed} 项失败（{passed}/{total}）")
    sys.exit(1)
