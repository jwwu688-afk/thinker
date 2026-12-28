#!/usr/bin/env python3
# =============================================================================
# 文件：test/test_model_window.py
# 作用：验证"按当前模型动态解析上下文窗口"（2026-12-26 第 37 轮新增）
#
# 【这个文件最该盯住的三件事】
#   1. 前缀匹配必须"最长优先"：gpt-4o 不能被 gpt-4 误伤成 8k；
#   2. 优先级正确：显式 MODEL_MAX_TOKENS / 显式构造参数 > 模型名自动解析；
#   3. /model 切换后窗口要立刻变，依赖它的百分比/压缩阈值同步跟着变；
#      而显式固定的窗口不能被 /model 偷偷改掉。
#
# 全程离线：只算字符串/改内存字段，不发请求。
# =============================================================================

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from core.commands import _apply_model_switch  # noqa: E402
from core.history.history_manager import HistoryManager  # noqa: E402
from core.model_window import (  # noqa: E402
    DEFAULT_WINDOW_TOKENS,
    normalize_model_name,
    resolve_window_size,
)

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


def fresh_history(model_env=None, max_tokens_k=None, env_window=None):
    """重置 HistoryManager 单例并设定环境，拿一个干净的实例"""
    os.environ.pop("MODEL_MAX_TOKENS", None)
    if model_env is not None:
        os.environ["OPENAI_MODEL"] = model_env
    if env_window is not None:
        os.environ["MODEL_MAX_TOKENS"] = env_window
    HistoryManager._instance = None
    HistoryManager._initialized = False
    if max_tokens_k is None:
        return HistoryManager()
    return HistoryManager(model_max_tokens=max_tokens_k)


def test_resolve_common_models():
    print("测试: 常见模型窗口解析")
    check("gpt-4o", resolve_window_size("gpt-4o") == 128_000)
    check("gpt-4o-mini", resolve_window_size("gpt-4o-mini") == 128_000)
    check("最长前缀优先：gpt-4 仍是 8k", resolve_window_size("gpt-4") == 8_192)
    check("带日期后缀的 claude", resolve_window_size("claude-sonnet-4-20250514") == 200_000)
    check("claude 3.5", resolve_window_size("claude-3-5-sonnet-20241022") == 200_000)
    check("deepseek-chat", resolve_window_size("deepseek-chat") == 64_000)
    check("deepseek-v4-flash", resolve_window_size("deepseek-v4-flash") == 200_000)
    check("qwen-plus", resolve_window_size("qwen-plus") == 131_072)
    check("gemini-2.5-pro", resolve_window_size("gemini-2.5-pro") == 2_000_000)
    check("大小写不敏感", resolve_window_size("GPT-4O-MINI") == 128_000)
    check("提供方前缀被忽略", resolve_window_size("openrouter/openai/gpt-4o") == 128_000)
    check("未知模型回退默认值", resolve_window_size("my-private-model") == DEFAULT_WINDOW_TOKENS)
    check("空模型名回退默认值", resolve_window_size("") == DEFAULT_WINDOW_TOKENS)


def test_normalize():
    print("测试: 模型名归一化")
    check("去空格转小写", normalize_model_name("  Claude-Sonnet-4  ") == "claude-sonnet-4")
    check("取最后一段", normalize_model_name("openrouter/anthropic/claude-sonnet-4") == "claude-sonnet-4")
    check("None 兜空串", normalize_model_name(None) == "")


def test_history_manager_auto_and_switch():
    print("测试: 自动解析 + 切换模型后窗口/百分比同步变化")
    manager = fresh_history(model_env="deepseek-chat")
    check("初始化按 deepseek-chat 解析为 64k", manager._model_max_tokens == 64_000,
          str(manager._model_max_tokens))

    # 32k / 64k = 50.0%；后面切到 200k 后应变成 16.0%，证明所有计算都读同一个字段
    manager.update_token_usage(SimpleNamespace(prompt_tokens=32_000, completion_tokens=0, total_tokens=32_000))
    check("切换前占比 50%", manager.current_context_window == "50.0", manager.current_context_window)

    old, new, is_auto = manager.update_window_for_model("claude-sonnet-4")
    check("返回旧/新窗口", (old, new) == (64_000, 200_000), f"{(old, new)}")
    check("自动模式标记为 True", is_auto is True)
    check("内部窗口已更新", manager._model_max_tokens == 200_000)
    check("占比随窗口更新为 16%", manager.current_context_window == "16.0", manager.current_context_window)


def test_env_override_stays_fixed():
    print("测试: 显式 MODEL_MAX_TOKENS 优先级最高且不被切换改动")
    manager = fresh_history(model_env="deepseek-chat", env_window="100")
    check("env 值 100k → 102400", manager._model_max_tokens == 100 * 1024,
          str(manager._model_max_tokens))
    old, new, is_auto = manager.update_window_for_model("claude-sonnet-4")
    check("固定模式不跟随切换", old == new == 100 * 1024 and is_auto is False, f"{(old, new, is_auto)}")


def test_constructor_override_stays_fixed():
    print("测试: 显式构造参数保持旧的 k 语义且优先级高于模型解析")
    manager = fresh_history(model_env="deepseek-chat", max_tokens_k=50)
    check("50k → 51200", manager._model_max_tokens == 50 * 1024, str(manager._model_max_tokens))
    old, new, is_auto = manager.update_window_for_model("claude-sonnet-4")
    check("构造指定窗口不随模型变", old == new == 50 * 1024 and is_auto is False)


def test_invalid_env_falls_back_to_auto():
    print("测试: MODEL_MAX_TOKENS 填错时退化为自动解析（不崩）")
    manager = fresh_history(model_env="gpt-4o-mini", env_window="abc")
    check("gpt-4o-mini 解析为 128k", manager._model_max_tokens == 128_000, str(manager._model_max_tokens))
    old, new, is_auto = manager.update_window_for_model("deepseek-chat")
    check("仍是自动模式", is_auto is True and new == 64_000, f"{(old, new, is_auto)}")


class FakeUI:
    def __init__(self):
        self.infos = []
        self.successes = []
        self.warnings = []
        self.errors = []

    def print_info(self, text):
        self.infos.append(text)

    def print_success(self, text):
        self.successes.append(text)

    def print_warning(self, text):
        self.warnings.append(text)

    def print_error(self, text):
        self.errors.append(text)


class FakeAPI:
    def __init__(self, model="gpt-4o"):
        self.model = model
        self.summary_model = model
        self.prompt_cache_enabled = False

    def switch_model(self, name):
        previous = self.model
        self.model = name
        self.summary_model = name
        return previous, True, False


def test_model_switch_command_updates_window():
    print("测试: /model 切换后窗口更新并给出提示")
    history = fresh_history(model_env="gpt-4o")
    check("初始 gpt-4o → 128k", history._model_max_tokens == 128_000, str(history._model_max_tokens))
    ui = FakeUI()
    api = FakeAPI("gpt-4o")
    conversation = SimpleNamespace(_ui_manager=ui, _api_client=api, _history_manager=history)

    _apply_model_switch(conversation, "deepseek-chat")
    check("切换后窗口变成 64k", history._model_max_tokens == 64_000, str(history._model_max_tokens))
    check("有窗口调整提示", any("上下文窗口已按新模型调整" in m and "64,000" in m for m in ui.infos),
          str(ui.infos))


def test_model_switch_warns_when_window_is_fixed():
    print("测试: 窗口被显式固定时，切换只提示不修改")
    history = fresh_history(model_env="gpt-4o", env_window="100")
    ui = FakeUI()
    api = FakeAPI("gpt-4o")
    conversation = SimpleNamespace(_ui_manager=ui, _api_client=api, _history_manager=history)

    _apply_model_switch(conversation, "deepseek-chat")
    check("固定窗口保持 102400", history._model_max_tokens == 102_400, str(history._model_max_tokens))
    check("有固定窗口提示", any("固定" in m and "MODEL_MAX_TOKENS" in m for m in ui.infos), str(ui.infos))


if __name__ == "__main__":
    print("🧪 模型上下文窗口动态解析（离线）\n")
    try:
        test_resolve_common_models()
        print()
        test_normalize()
        print()
        test_history_manager_auto_and_switch()
        print()
        test_env_override_stays_fixed()
        print()
        test_constructor_override_stays_fixed()
        print()
        test_invalid_env_falls_back_to_auto()
        print()
        test_model_switch_command_updates_window()
        print()
        test_model_switch_warns_when_window_is_fixed()
        print()
    finally:
        os.environ.pop("MODEL_MAX_TOKENS", None)

    if passed == total:
        print(f"🎉 所有测试通过（{passed}/{total}）")
        sys.exit(0)
    print(f"❌ 有 {total - passed} 项失败（{passed}/{total}）")
    sys.exit(1)
