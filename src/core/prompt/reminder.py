# =============================================================================
# 文件：src/core/prompt/reminder.py
# 作用：生成一小段"提醒文字"，塞在工具执行结果后面，提醒模型去看看待办清单。
#
# 为什么需要提醒？
#   模型干着干着就容易忘了"我还有个清单要更新"。
#   每次工具执行完就附一句"顺便看看你的 todo 吧"，
#   相当于给它一个小闹钟，能明显提高它主动更新清单的概率。
#
# 这是一种很实用的小技巧：与其在系统提示词里说十遍，
# 不如在实际使用的地方反复提一句——因为最近的内容模型记得最牢。
#
# 【2026-11-06 第 3 轮】整段提醒文字已改成中文。
# =============================================================================

from core.agent_context import current_context
from tools.todo_write import todo_status
from core.modes import mode_reminder  # 【第 33 轮】当前工作模式那一段


def get_reminder(mode: str = None) -> str:
    if current_context().is_subagent:
        # 子任务不能调用 todo_write，也不应看到主会话的计划。
        return mode_reminder(mode) if mode else ""

    reminder = f"""
<reminder>
## 当前待办状态
{todo_status()}
记得经常用 todo_write 工具检查并更新待办清单，保持条理和效率。
</reminder>
""".strip()

    # 【2026-11-12 第 33 轮】模式说明作为**独立的一块**接在待办提醒后面。
    #
    # 为什么不塞进上面的 <reminder> 里：
    #   <reminder> 的语义是"顺带提醒你看看待办"，而模式是"这一轮的硬约束"。
    #   两者语气和优先级都不同，混在一个标签里，模型容易把模式也当成"可选建议"。
    #
    # 为什么放在工具结果里、而不是每轮单独发一条 system 消息：
    #   · 工具结果每一轮都会出现，位置天然合适；
    #   · 单独插一条 system 消息会让历史多出一堆重复内容，且部分接口对
    #     "中途插入 system"的处理不一致（有的直接报 400）。
    #
    # 为什么允许 mode 为 None：
    #   子 agent、测试、以及第 33 轮之前就存在的调用方都可能不传。
    #   不传就保持原样（只给待办提醒），兼容性最好。
    if mode:
        reminder = reminder + "\n\n" + mode_reminder(mode)
    return reminder
    # 上面把状态嵌进一段固定模板里。
    # 用 <reminder> 这种标签包起来，是让模型能清楚区分"这是系统提醒"和"这是工具结果"
