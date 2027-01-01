# =============================================================================
# 文件：src/core/commands.py
# 作用：斜杠命令的注册表与处理函数（2026-11-07 第 14 轮新增）
#
# 【一、为什么需要这一层：有些事根本不该问模型】
#   下面这几句话，发给模型是纯浪费：
#     "/cost"        → 模型不知道你花了多少钱，说了也是编
#     "/resume"      → 要切会话，那是本地文件操作
#     "/memory"      → 问"你记了我什么"，答案在磁盘上的几个 .md 里
#     "/init"        → 生成骨架文件，是写盘，不是对话
#   把它们当普通消息发出去，会连付三次代价：
#     1. 多一次输入 token；
#     2. 换来一个编造的答案；
#     3. 这条命令本身留在上下文里，以后每一轮都在为它付费。
#   所以必须在"消息进历史之前"截下来，本地处理完直接回到输入提示。
#
#   反过来说，只有"本地百分之百能答"的才配当命令。
#   "帮我重构这一段"这类必须交给模型——命令系统不该变成第二套意图路由，
#   那等于用 if/elif 重新实现一遍模型的判断，而且一定更差。
#
# 【二、一次 /cost 的完整时间线（这就是整个机制）】
#   23:41:02  用户敲 "/cost"
#   23:41:02  Conversation._read_user_input() 拿到字符串 "/cost"
#   23:41:02  is_command() → True（行首是 /）
#   23:41:02  handle_command() 被调用：
#               parse("/cost") → ("cost", "")
#               REGISTRY["cost"] → CommandSpec
#   23:41:02  cmd_cost() 读 APIClient / HistoryManager，打印五行
#   23:41:02  回到 _read_user_input 的 while 顶部，**继续等下一句**
#   23:41:30  用户敲 "这个函数什么意思"
#   23:41:30  不是命令 → 原样返回
#   23:41:30  start_conversation 才把这句话 add_message 并发给模型
#
#   注意 23:41:02 那一步"继续等"，而不是"返回空串"：
#   如果返回空串当用户消息，模型会收到一条空消息，还要为它付一次输入费用——
#   而这条命令问的偏偏是"我花了多少钱"。
#
# 【三、改前 vs 改后（为什么要新加一个 _read_user_input）】
#   改前：主 agent 有三处各自 await ui.get_user_input()——
#         开场、Esc 中断之后、一轮说完之后。三处各写一遍判断，加第四处必然漏。
#   改后：三处都调 _read_user_input()，命令的拦截点只有一个。
#         "命令对所有用户输入都生效"变成结构上保证的，不靠人记得。
#
# 【四、为什么用一张表，而不是 if / elif 链】
#   和 ToolManager 登记工具是同一个理由：加命令时只加一条 register()，
#   分发、/help 列表、未知命令提示三处会自动跟着变。
#   第 8.1 轮踩过一个反向的坑：task 工具的说明书里手写了三种 agent 类型，
#   其中两种根本没登记，模型照着示例派活，一直报"类型不存在"。
#   那次之后，凡是"有几项、分别是什么"的东西，都改成从登记表里取。
#
# 【五、边界：分三批落地】
#   第一批（第 14 轮）只做"纯读"：/memory /resume /init /cost。
#   第二批（第 14.5 轮）加了会**改上下文**的两条：
#     /compact 手动压缩 —— 会把旧对话换成摘要；
#     /clear   清空上下文 —— 会换一个新的会话文件。
#   为什么必须分两批：前四条的失败最多是"某个数字不对"，
#   这两条的失败是"历史被改坏，后面每轮请求都 400"。
#   风险等级不一样，混在一批里做，回归挂了没法二分定位是哪一条引起的。
#
#   第三批（第 21 轮）是"技能登记成命令"：
#     磁盘上每有一个技能（.thinker/skills/ 下的 SKILL.md），就登记一条 /技能名。
#     它的 handler 不打印正文、也不直接调模型，只把渲染好的正文放进
#     Conversation 的"待发消息"槽位——斜杠命令"不进历史、不计费"的老规矩
#     （第 14 轮）因此一字不动，而技能正文走的正是普通用户消息那条路。
#
# 【六、为什么技能必须有真命令，不能在 handle_command 里兜底查】
#   /help 和 Tab 补全都遍历 REGISTRY。如果技能只在"未知命令"分支里被兜住，
#   它们既不会出现在 /help 里、也不会被 Tab 补全——用户永远发现不了。
#   第 8.1 轮的教训是"有几项、分别是什么"必须从登记表取；
#   这次要保证"技能也是登记表里的"，就只能真的登记进去。
# =============================================================================

import os  # /resume 按 cwd 过滤"本项目的会话"；/init 要拼 THINKER.md 的路径
import time  # 【第 36 轮】/resume 显示"最后修改时间"，要把它格式化成 "YYYY-MM-DD HH:MM"
from dataclasses import dataclass  # 用一个"只装字段"的小类描述命令，省掉手写 __init__
from typing import Awaitable, Callable, Dict  # handler 是"异步函数"，注册表是字典

from core.session import SessionRestoreError, SessionStore, inspect_session  # /resume 要列会话、读会话


@dataclass(frozen=True)
class CommandSpec:
    """一条斜杠命令的说明书（一条命令 = 一个实例）

    frozen=True 的理由：
      注册表是全模块共享的，一旦某处手滑改掉 usage 或 summary，
      /help 的显示就会在运行中悄悄变样，而且极难查。
      冻结之后，改它的唯一方式就是重新 register 一条，意图明确。

    字段含义：
      name    ：不带斜杠的命令名，比如 "memory"。它是注册表的键，也是分发依据。
                必须是纯 ASCII 小写——用户可能开着中文输入法敲 / ，
                全角斜杠会被 is_command 与 parse 一致地挡在命令系统之外
                （宁可当成普通消息，也不要把 "/cost" 认成命令）。
      usage   ：给人看的用法，比如 "/memory [文件名]"。方括号表示可选，
                和 man page、git 的写法一致，不用另发明一套约定。
      summary ：一句话说明。/help 直接拿它拼列表，所以它必须能独立成句，
                不能写"见上文"这种依赖上下文的表述。
      handler ：真正干活的异步函数，签名 (conversation, args) -> None。
                为什么把 conversation 传进去、而不是让 handler 自己去 Conversation()：
                  命令要在测试里跑（test_commands.py 用的是 FakeConv），
                  写死单例就没法替身；参数传进来，测试才能塞假对象。
    """

    name: str
    usage: str
    summary: str
    handler: Callable[["object", str], Awaitable[None]]


# 注册表：键是命令名（小写），值是说明书。
# 用模块级字典而不是类，是因为它完全无状态——
# 不像 ToolManager 要持有工具实例，这里只有"名字 → 函数"，没有实例可管。
# 也正因为是模块级，import 一次就全局可用，不需要谁去初始化。
REGISTRY: Dict[str, CommandSpec] = {}


def register(spec: CommandSpec) -> None:
    """把一条命令登记进表里

    重复登记会直接覆盖，不做冲突检查。理由：
      调试时经常要临时替换某个命令（比如把 /resume 换成只打印、不真切会话），
      每次先 unregister 再 register 太啰嗦。
      真出问题时，"后注册的赢"也是最好理解的规则。
    """
    REGISTRY[spec.name] = spec


# 【第 24 轮】技能不再登记成斜杠命令。
#   第 21 轮曾把每个技能变成一条 /名字 命令，用户可以在输入框里直接敲。
#   现在取消了：技能只由模型按需调用（skill 工具），命令表只留内置的那些。
#
#   为什么取消——两条口径混在一张表里，会让人对"花不花钱"判断错：
#     · 斜杠命令的定义是"本地百分之百能答、不发给模型、不占上下文"（第 14 轮）；
#     · 而技能恰恰相反，它是"把一段正文当成你说的话发出去"，按输入计费。
#   两者在 /help 里并排列着，用户自然以为敲 /pdf 是本地操作。
#   与其在列表底下补一句"技能命令例外"，不如干脆不让它出现在这里：
#   技能看清单位置是 /skills，模型自己判断何时加载。
#
#   顺带删掉的两样东西：
#     · _skill_command_names（登记台账）：没有登记，就不需要撤销；
#     · builtin_command_names()（给技能查重名用的）：技能不再占用命令名，
#       一个叫 cost 的技能不会和 /cost 冲突，这条限制没有存在意义了。


def is_command(text: str) -> bool:
    """判断这一行是不是命令（True = 该由本地处理，别发给模型）

    参数 text：用户刚敲的那一行，可能带前导空格（从别处复制粘贴过来时很常见）。

    为什么要求"第一个非空白字符就是 /"：
      正文里出现 / 太多了——
        · Windows 路径：D:/code/thinker
        · 除法：3/4
        · 日期：2026/11/08
        · 网址：https://example.com
      如果按"含 /"判断，上面这些会被误当成命令吞掉，
      用户会觉得"我打个路径它就没反应"。
      只认行首，和 shell、Claude Code 的习惯一致：命令必须在开头。

    边界：
      · 空串 → False（用户直接回车）
      · "/" → True（交给 handle_command，它会打印帮助）
        为什么不让它判 False：那样用户打一个斜杠回车，这行会被当成普通消息
        发给模型，模型只能回"我不明白"。打印帮助更有用。
    """
    return bool(text) and text.lstrip().startswith("/")


def parse(text: str):
    """把 "/memory  foo.md" 拆成 ("memory", "foo.md")

    返回 (命令名, 参数串)；拆不出命令名时返回 (None, "")。

    三个细节：
      1. 命令名转小写：/COST 和 /cost 应该等价，用户不会记得大小写。
         参数**不动**：/memory 后面可能是 README.md，转小写就找不到文件了。
      2. split(None, 1) 只切一刀：命令名之后再出现的空格，全部算参数。
         这样 /init --global --force 的 args 是 "--global --force" 一整串，
         由 handler 自己按空格再切——不同命令的开关规则不一样，
         在这里统一切成列表只会限制它们。
      3. 只有一个 "/" 时返回 (None, "")：让上层走"打印帮助"那条路，
         而不是报"未知命令 /"，那样没有任何信息量。

    边界：
      · "/ "（斜杠加空格）→ body 是 " "，strip 后为空 → (None, "")
      · "/cost "（尾部空格）→ args 是 ""，不是 " "
    """
    body = text.lstrip()[1:]  # 去掉行首空白，再砍掉那个斜杠
    if not body.strip():  # 只有斜杠，或者斜杠加空白
        return None, ""

    parts = body.strip().split(None, 1)  # 最多切一刀：命令名 + 其余全部
    name = parts[0].lower()  # 只有命令名转小写，参数保持原样（见上面第 1 点）
    args = parts[1].strip() if len(parts) > 1 else ""
    return name, args


async def handle_command(text: str, conversation) -> None:
    """执行一条命令；调用方负责保证 text 确实以 / 开头

    为什么返回 None 而不是 bool：
      不管成功、失败、未知命令，对调用方来说结果都一样——
      "这一行已经被消费掉了，不要发给模型"。
      返回 True/False 反而会诱惑调用方在 False 时把命令发给模型，
      那就绕回了我们想避免的路径。

    未知命令为什么不往模型发，而是就地给清单：
      用户打错一个字母（/memroy），发给模型只会得到"我无法执行斜杠命令"，
      然后他还要自己猜正确拼写。直接列出可用命令，一次就能改对。
      这个教训来自第 8.1 轮：task 工具当时抛异常，异常被上层吞成
      "运行工具时出错"，模型看不到"正确的有哪些"，于是再猜一个继续撞。

    参数：
      text         ：用户输入的整行，形如 "/cost" 或 "/memory foo.md"
      conversation ：对话总管。命令要读它的 api_client / history_manager /
                     _session 等实时状态，所以必须传进来，不能自己去 new 单例。
    """
    name, args = parse(text)
    ui = conversation._ui_manager  # 所有输出都走这个门面，不直接 print

    if not name:  # 用户只打了一个 "/"
        _print_help(conversation)
        return

    spec = REGISTRY.get(name)
    if spec is None:  # 打错了，或者这条命令还没实现
        ui.print_error(f"未知命令：/{name}")
        # sorted 是为了让每次提示的顺序一致：注册顺序取决于 import 次序，
        # 用户看到的清单不该因为改代码而重排。
        names = "、".join("/" + n for n in sorted(REGISTRY))
        ui.print_info(f"可用命令：{names}（/help 看详细说明）")
        return

    try:
        await spec.handler(conversation, args)
    except Exception as e:
        # 命令出错绝不能把整个对话带崩。
        # 注意它和工具执行是两种处理：工具失败要变成一条消息交给模型自我纠正，
        # 命令失败只影响用户自己这一下，跟模型无关，所以就地报错即可。
        # 带上异常类型：只打 {e} 的话，遇到消息为空的异常（比如被取消）
        # 会打印成"执行失败：:"，什么线索都没有。
        ui.print_error(f"/{name} 执行失败：{type(e).__name__}: {e}")


# =============================================================================
# 一、/help
# =============================================================================

def _display_width(text: str) -> int:
    """算一段文字在等宽终端里占几列（中文按 2 列算）

    为什么不能直接用 len()：
      终端里中文是双宽字符。"/memory [文件名]" 是 15 个字符，但显示占 18 列。
      按 len() 补空格的话，含中文的那几行会明显比别的行短一截，
      看起来像"漏了个空格"——明明是对齐代码，却让人以为坏了。

    三个区间分别是：
      0x4E00-0x9FFF  CJK 统一表意文字（汉字主体）
      0x3000-0x303F  中文标点（、。「」之类）
      0xFF00-0xFFEF  全角符号（，：（））
    这三段覆盖了中文正文的绝大部分。用区间判断比引入 unicodedata 快得多，
    也不需要额外依赖——项目明确不加新依赖。
    """
    width = 0
    for ch in text:
        code = ord(ch)
        if 0x4E00 <= code <= 0x9FFF or 0x3000 <= code <= 0x303F or 0xFF00 <= code <= 0xFFEF:
            width += 2  # 双宽
        else:
            width += 1  # 半宽（ASCII、数字、符号）
    return width


def _print_help(conversation) -> None:
    """列出所有命令

    列宽按最长的那条 usage 动态算，而不是写死一个数字：
      `/init [--global] [--force]` 比 `/cost` 长一倍多。
      写死小值，长命令会把摘要顶到紧贴，看起来像"少了个分隔符"；
      写死大值，短命令后面又会拖一大段空白。
      动态取最大值，两头都不难看。

    排序：按命令名排，不按注册顺序。
      注册顺序取决于 import 时的执行次序，是实现的偶然结果；
      用户看到的顺序必须稳定，否则每次改代码 help 列表就重排一遍。
    """
    ui = conversation._ui_manager
    specs = sorted(REGISTRY.values(), key=lambda s: s.name)
    width = max(_display_width(spec.usage) for spec in specs)

    # 【第 21.12 轮】摘要的截断挪到显示层、按「列数」算：
    #   CommandSpec.summary 存的是压平后的全文（可能在注册时是英文长描述），
    #   这里按终端实际宽度算出每行摘要的预算，超宽补省略号。
    #   为什么不在注册时截：终端宽度是显示期才知道的事，注册期截死了，
    #   换个宽度的终端要么浪费要么照旧折行（21.11 在 /skills 上付过的学费）。
    #
    # 【第 21.13 轮】预算里必须算上 **print_info 自带的圆点前缀（● + 空格 = 2 列）**
    #   和 4 列安全边距。21.12 首版漏了圆点：行宽正好顶满 rich 的换行阈值，
    #   rich 在"用法列和摘要之间的空格"处断行 → 整段摘要被挤到第二行顶格，
    #   这就是用户截图里"摘要跑到第二行"的机制。上一轮 /skills 的偶发折行同理——
    #   差的那 2 列让一部分行恰好越界，看起来像随机发生。
    #   4 列边距：全角引号、表情符号这类"显示宽度难以精确预测"的字符兜底。
    from ui.theme import console  # 局部导入：命令层其余部分不依赖 rich

    summary_cols = max(20, console.width - 2 - 2 - width - 2 - 4)

    ui.print_info("可用命令：")
    for spec in specs:
        padding = " " * (width - _display_width(spec.usage))  # 按显示宽度补，不按字符数补
        summary = _truncate_by_width(spec.summary, summary_cols)
        ui.print_info(f"  {spec.usage}{padding}  {summary}")

    ui.print_info("")
    # 这句不是装饰：用户第一次看到斜杠命令，最想知道的是
    # "它会不会也被记进对话、也被计费"。直接说清楚，省得他去试探。
    # 【第 24 轮】去掉"技能命令例外"那句：技能已经不在这张表里了（见前面
    # _skill_command_names 删除处的说明），现在这句话对表里每一条都成立。
    ui.print_info("斜杠命令在本地处理，不会发给模型，也不占上下文。")
    # 【第 16 轮】Tab 补全是个"隐形的功能"：不写在任何地方，用户永远不会发现。
    # 而 help 恰好是他会主动打开的地方，放在这里最省事。
    ui.print_info("输入 / 开头之后按 Tab，可以补全命令名（唯一匹配会直接补上）。")
    # 技能从命令表里消失之后，用户唯一的困惑会是"那我怎么用技能"。
    # 与其让他去猜，不如在这里直接说明入口在模型那边。
    ui.print_info("技能不占用斜杠命令：直接说要做什么，模型会自己判断要不要加载（清单见 /skills）。")


async def cmd_help(conversation, args: str) -> None:
    """/help —— 列出所有命令（忽略参数）

    为什么不支持 "/help memory" 看单条详细说明：
      单条的"详细说明"目前只有一行摘要，拆开也没有更多内容可看。
      等哪条命令的参数复杂到一行写不下（比如以后的 /compact [比例]）再加。
      现在做，只会多一个没人用的分支。
    """
    _print_help(conversation)


# =============================================================================
# 二、/memory —— 我现在记了你什么（兑现 ROADMAP 的 A1）
# =============================================================================

async def cmd_memory(conversation, args: str) -> None:
    """查看自动记忆：目录、条目、索引；带参数可看某条的正文

    为什么这条最该先做：
      第 12 轮上了自动记忆之后，模型一直在往
      ~/.thinker/projects/<项目>/memory/ 里写文件，但用户**完全看不到**。
      记错了、记重复了、记了不该记的，只能自己开资源管理器一层层翻。
      一个"只写不读"的记忆系统，用户没法信任它——
      他不知道自己上次纠正过的事有没有被记住，也就不会再认真纠正。

    两种模式：
      不带参数：目录 + 条目数 + 条目清单 + 索引全文（回答"你记了什么"）
      带参数  ：某一条的正文（回答"那一条具体写了啥"）

    参数 args：记忆文件名，扩展名可省。
      为什么允许省：目录里全是 .md，让用户每次多打四个字符没有信息量。
      但如果他真打了（/memory a.md），也不能变成 a.md.md——所以先判断再拼。

    边界：
      · 记忆目录不存在 → 提示"还没有"，不报错。全新项目本来就没有，这是正常状态。
      · 文件不存在 → 报错 + 列出已有条目，让用户直接照着打。
      · 路径越界 → 拒绝。理由见下面那段。
    """
    # 放在函数内 import 而不是文件头：auto_memory 会读路径、建目录，
    # 和本模块的"纯注册"职责无关；而且这样导入失败只影响这一条命令，
    # 不会让整个命令系统在启动时就连不上。
    from core.auto_memory import is_memory_path, list_entries, load_index, memory_root

    ui = conversation._ui_manager
    root = memory_root()  # ~/.thinker/projects/<cwd 转成的 slug>/memory

    if not root.is_dir():
        # 目录不存在不是错误：第一次用的人本来就没有记忆。
        # 但要说清"它什么时候会出现"，否则用户会以为功能没做。
        ui.print_warning(f"还没有记忆目录：{root}")
        ui.print_info("等模型第一次记东西时会自动创建。")
        return

    if args:  # 带参数：看某一条的正文
        name = args if args.endswith(".md") else args + ".md"
        target = root / name

        # 越界检查。为什么命令也要查一遍：
        #   命令是用户手打的，理论上他不会害自己；但这条路径最终会喂给 open()，
        #   "/memory ../../.ssh/id_rsa" 是一秒钟就能打出来的。
        #   记忆目录在 ~/.thinker 下，和项目目录完全无关；
        #   混进一个能读任意文件的入口，以后想收紧都没机会。
        #   is_memory_path() 会先 resolve 再按路径段比较，.. 和软链接都绕不过。
        if not is_memory_path(target):
            ui.print_error(f"拒绝访问：{args} 不在记忆目录里。")
            return

        if not target.is_file():
            ui.print_error(f"没有这条记忆：{target.name}")
            available = list_entries()
            if available:  # 空的时候不打"现有条目："，那行会孤零零挂着
                ui.print_info("现有条目：" + "、".join(available))
            return

        # errors="replace"：文件被别的程序写坏、或者不是 UTF-8 时，
        # 用 � 代替非法字节，而不是抛 UnicodeDecodeError 让整条命令失败。
        # 查看记忆是只读操作，读不全比读不出来强。
        text = target.read_text(encoding="utf-8", errors="replace")
        ui.print_info(f"— {target.name} —")
        # 单条记忆正常只有一两百字。超过 4000 基本是把整份文档贴进来了，
        # 截断并明说，免得刷满一屏让人以为程序卡住。
        if len(text) > 4000:
            text = text[:4000] + f"\n…（已截断，完整内容 {len(text)} 字符）"
        ui.print_info(text.rstrip())  # rstrip：文件末尾的换行会多留一个空白行
        return

    entries = list_entries()  # 只数 .md，且排除索引自己，见 auto_memory.list_entries
    index = load_index()  # 超长会被截断并注明，这里不用再处理

    ui.print_info(f"记忆目录：{root}")
    ui.print_info(f"条目数量：{len(entries)}")
    if entries:
        ui.print_info("")
        ui.print_info("条目：")
        for name in entries:  # list_entries 已经排好序，不用再 sort
            ui.print_info(f"  · {name}")
    ui.print_info("")
    ui.print_info("索引（MEMORY.md）：")
    # 没有索引时不显示"（空）"就结束，而是明确说"还没有任何记忆"——
    # 前者像出错了，后者是正常状态。
    ui.print_info(index if index else "  （空。还没有任何记忆。）")
    ui.print_info("")
    ui.print_info("看某一条的正文：/memory <文件名>（扩展名可省）")


# =============================================================================
# 三、/resume —— 在多个历史会话里选一个（兑现 ROADMAP 的 I3）
# =============================================================================

async def cmd_resume(conversation, args: str) -> None:
    """列出本项目的会话，选一个接着聊

    和第 13 轮的 `--continue` 什么关系：
      `--continue` 只能接"最近一次"，而且只能在启动时用。
      这条命令补两个场景：
        1. 这个项目有好几个会话，我想挑其中一个（不是最近那个）；
        2. 聊到一半发现聊岔了，想回到上午那次重新开始。

    为什么只列本项目（按 cwd 过滤）：
      在 A 项目里 /resume 却接上 B 项目的话题，模型会拿着一堆无关上下文，
      反而更糊涂。这个判断和 --continue 一致，两处行为不该有分歧。

    参数 args：暂时不使用。留着是因为以后可能要 "/resume 3" 直接选第三项；
      现在只做交互式选择，少一条没人验证的代码路径。
    """
    ui = conversation._ui_manager

    # 子 agent 也可能被误调到这里（虽然主循环不会给它们读输入的机会）。
    # 明确拒绝，比让它去改主对话的历史安全——那会把主 agent 的上下文搞乱。
    if getattr(conversation, "is_subagent", False):
        ui.print_error("子 agent 里不能用 /resume。")
        return

    # 【2026-11-14 第 36 轮】按"最后修改时间"倒序，不再按文件名（=创建时间）。
    #   用户的说法是"距离我最后修改时间越短的越放前面"，这也符合挑会话时的直觉：
    #   想知道的是"我最近在聊哪个"，而不是"哪个文件先被创建"。
    #   一个典型的坏情况（改前）：上午新建的会话只问了一句就丢下，
    #   下午一直在用的那个是三天前建的 —— 按创建排，下午在用的那个排在下面。
    #   注意这里只是**本命令**的口径，list_sessions 的默认顺序没动
    #   （--continue 依赖它，理由见 list_sessions 的文档字符串）。
    sessions = SessionStore.list_sessions(_cwd(), order="modified")
    if not sessions:
        ui.print_warning("这个目录下还没有任何历史会话。")
        return

    current_path = getattr(getattr(conversation, "_session", None), "path", None)
    # 为什么是两层 getattr：Conversation.__new__ 出来的对象（测试、子 agent）
    # 可能没有 _session，直接 .path 会 AttributeError。

    # 只列最近 10 个。为什么是 10：
    #   终端一屏大约 20~30 行，10 行会话 + 标题 + 提示符刚好不滚动。
    #   要列更多就得翻页，而翻页需要接管键盘——那是 prompt_toolkit 的活，
    #   项目明确不加依赖（见 THINKER.md「不要做的事」）。
    picked = sessions[:10]

    labels = []
    for path in picked:
        # 每个文件都要读一遍才能拿到 header 和消息数。
        # 为什么敢这么干：会话一般几十个、每个几十 KB，实测无感。
        # 真要优化就把 cwd 编进文件名，但那样名字会变得很难看，不值得。
        # 【2026-11-13 第 34 轮】改用 inspect_session：一次读盘同时拿到
        #   "原始消息"（用于取预览）和"压缩后的有效消息"（用于显示条数）。
        #   以前这里用 SessionStore.load() 数文件里的行数，于是列表显示 803 条、
        #   选中后却只恢复 12 条——用户第一反应是"压缩没生效/数据丢了"。
        info = inspect_session(path)
        messages, header = info["raw"], info["header"]

        # 【第 36 轮】时间列跟着排序口径走：按修改时间排，就显示修改时间。
        #   不跟着改的话，列表会出现"上面的时间比下面的还早"这种自相矛盾的画面，
        #   用户只会觉得排序坏了——明明排对了，却看不出排对了。
        modified = SessionStore.modified_time(path)
        if modified:
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(modified))
        else:
            # 取不到 mtime（文件刚被删、网络盘断开）时退回创建时间。
            # 宁可显示一个略旧但真实的时间，也不要显示空字符串或 "1970-01-01"。
            stamp = str(header.get("started_at", ""))[:16].replace("T", " ")
        # "2026-11-07T23:47:12" → "2026-11-07 23:47"。
        # 去掉秒和 T：列表里不需要精确到秒，短一点更好扫。

        preview = _first_user_text(messages)
        mark = "  ← 当前" if current_path and path == current_path else ""
        # 标出"当前"是必要的：用户很可能不知道自己正在哪个会话里，
        # 选了当前这个会看起来"什么都没发生"，然后以为命令坏了。
        # 条数用"恢复后实际多少条"，和用户选中后看到的那句"已恢复 N 条"保持一致。
        # 压缩过的加个后缀，免得他以为 803 条凭空消失了（原始记录仍在文件里）。
        count = len(info["effective"])
        suffix = "（压缩后）" if info["compacted"] else ""
        labels.append(f"{stamp}  {count:>3} 条{suffix}  {preview}{mark}")
        # {len(messages):>3} 右对齐到 3 位：条数会从个位变到三位，
        # 不补齐的话后面的预览会参差不齐。

    idx = await ui.get_numbered_choice("选择要恢复的会话：", labels)
    if idx is None:  # 回车 / 非数字 / 越界，统一当取消
        ui.print_info("已取消。")
        return

    raw_target = picked[idx]
    try:
        count, estimated = conversation._load_session_into_history(raw_target)
    except SessionRestoreError as exc:
        ui.print_error(f"会话恢复失败，仍在当前对话中：{exc}")
        return
    target = getattr(getattr(conversation, "_session", None), "path", raw_target)
    if target != raw_target:
        ui.print_info(f"这个会话是归档状态，已解压为 {target.name}。")

    ui.print_success(f"已切换到：{target.name}")
    ui.print_info(f"共 {count} 条消息，按字符估算上下文约 {estimated:,} token")
    # 只报数量，不把历史内容打出来：接上一个 100 条的会话，
    # 全打出来会刷掉整屏，而用户想要的只是"我回来了"。
    ui.print_info("直接说下一句，就接着这个会话聊。")


_CLEAN_OLD_DAYS = 30
# `/clean` 认为"多久没动过算旧"（2026-11-13 第 35 轮）。
# 为什么是 30 天：
#   比它短（7 天）会误伤"上个项目收尾、隔两周又捡起来"的会话——那种正好是
#   用户最想留的；比它长（90 天）基本等于不清，攒一年能到几百 MB。
#   要改就改这一个数，判定和文案都跟着它走。


def _human_size(num_bytes: int) -> str:
    """把字节数写成 1.5 MB / 320 KB 这种（第 35 轮）

    为什么不用第三方库：为一个数字引入 humanize 不值得，四行够了。
    为什么到 MB 就停：会话文件不会有 GB 级，多一档 GB 是没人验证过的代码。
    """
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{num_bytes} B"


async def cmd_clean(conversation, args: str) -> None:
    """清理会话存档：默认压缩归档，删除要二次确认（2026-11-13 第 35 轮）

    【为什么需要这条命令】
      `~/.thinker/sessions` 原来只增不减（ROADMAP 遗留 I4）。一个长会话能到
      1.5 MB，攒一年就是几百 MB。用户唯一的办法是手动去删目录——既要记得
      路径，又要自己判断"哪个能删"，很容易把正在聊的那个也删了。

    【为什么默认压缩，删除排在第二】
      会话记录是这个工具唯一的外部记忆：过两个月想翻回来看"上次那个报错
      怎么解决的"，靠的就是它。JSONL 是纯文本，gzip 之后通常只剩 8%~15%，
      用这点空间换"一条都不丢"明显划算。
      删除能力当然保留——有些人就是不想留——但要他主动选，还要再点一次确认。

    【为什么按"文件最后修改时间"判新旧】
      见 SessionStore.usage_report 的说明：按文件名里的创建时间判，会把
      "开了三天还在用"的会话当成旧会话，那恰好是最不该动的。

    【为什么统计之后还要再问一次】
      清理是不可逆的。先让用户看到"共几个、多大、要动哪几个"，再让他选动作，
      比"敲一条命令然后少一批文件"安全得多。这也是项目一贯的口径：
      凡是可能丢东西的操作，屏幕上必须先说清楚。

    参数 args：暂时不用。将来可能支持 `/clean --days 7` 或 `--all`，
      现在只做交互式——少一条没人验证的路径。
    """
    ui = conversation._ui_manager

    # 子 agent 不该改主会话的存档。和 /resume 同一个口径，明确拒绝。
    if getattr(conversation, "is_subagent", False):
        ui.print_error("子 agent 里不能用 /clean。")
        return

    def active_path():
        return getattr(getattr(conversation, "_session", None), "path", None)

    report = SessionStore.usage_report(_CLEAN_OLD_DAYS, active=active_path())

    if report["count"] == 0:
        ui.print_warning("还没有任何会话文件，不用清理。")
        return

    summary = f"会话目录：共 {report['count']} 个文件，占 {_human_size(report['total_bytes'])}"
    if report["archived_count"]:
        summary += f"（其中 {report['archived_count']} 个已归档）"
    ui.print_info(summary)

    if not report["old_count"]:
        ui.print_info(f"排除当前会话后，没有超过 {_CLEAN_OLD_DAYS} 天没动过的待清理会话，暂时不用清理。")
        return

    ui.print_warning(
        f"{report['old_count']} 个会话超过 {_CLEAN_OLD_DAYS} 天没动过，"
        f"会话文件共 {_human_size(report['old_bytes'])}，"
        f"可确认的工具原文另占 {_human_size(report.get('output_bytes', 0))}。"
    )

    # 用编号选择而不是 y/n：两个动作都是"要动手"，y/n 表达不了区别。
    choice = await ui.get_numbered_choice(
        "要怎么处理这些旧会话？",
        [
            "压缩归档（数据不丢，/resume 里仍然看得到）",
            "删除会话、命令日志及可确认的工具原文（不可恢复）",
        ],
    )

    if choice is None:
        ui.print_info("已取消。")
        return

    if choice == 0:
        result = SessionStore.compress_sessions(
            report["old_paths"], versions=report["versions"], active=active_path()
        )
        saved = max(0, result["before_bytes"] - result["after_bytes"])
        if result["count"]:
            ui.print_success(
                f"已归档 {result['count']} 个会话："
                f"{_human_size(result['before_bytes'])} → {_human_size(result['after_bytes'])}，"
                f"省下 {_human_size(saved)}。"
            )
            ui.print_info("归档的会话仍会出现在 /resume 列表里，选中它就会自动解压回来。")
            if result["skipped"]:
                # 小会话压了反而更大（gzip 头部开销），那些原样留下了。
                # 不说一声的话，用户会奇怪"为什么还有几个没变成 .gz"。
                ui.print_info(
                    f"另有 {result['skipped']} 个会话太小，压了省不下空间，已原样保留。"
                )
        elif result["skipped"]:
            ui.print_info(
                f"{result['skipped']} 个会话都太小，压了省不下空间，已原样保留。"
            )
        else:
            ui.print_warning("一个都没压成。")
        # 失败的不静默：用户得知道哪几个没动、为什么。
        for line in result["failed"][:5]:
            ui.print_warning(f"未处理：{line}")
        if len(result["failed"]) > 5:
            ui.print_warning(f"……还有 {len(result['failed']) - 5} 个没处理。")
        return

    # ---- 删除分支：这里必须二次确认 ----
    # 为什么不用 wait_for_user_approval：那句提示是给"执行工具"用的
    # （"是否执行？"），放在"删历史"上语义不对，用户容易顺手回车。
    # 用编号确认，让他明确说出"确认删除"。
    ui.print_warning(
        f"即将删除 {report['old_count']} 个会话文件（{_human_size(report['old_bytes'])}），"
        f"另有 {_human_size(report.get('output_bytes', 0))} 工具原文及对应命令日志，删除后无法恢复。"
    )
    confirm = await ui.get_numbered_choice(
        "确认删除吗？",
        ["确认删除", "算了，取消"],
    )
    if confirm != 0:
        ui.print_info("已取消。")
        return

    result = SessionStore.delete_sessions(
        report["old_paths"], versions=report["versions"], active=active_path()
    )
    if result["count"]:
        ui.print_success(
            f"已删除 {result['count']} 个会话，释放 {_human_size(result['freed_bytes'])}。"
        )
    else:
        ui.print_warning("一个都没删成。")
    for line in result["failed"][:5]:
        ui.print_warning(f"没删掉：{line}")


def _cwd():
    """当前工作目录

    为什么单独包一层函数，而不是各处直接 os.getcwd()：
      /resume 要按 cwd 过滤会话，而测试需要在临时目录里造几个假会话，
      又不能真的 chdir（会污染同一进程里的其他测试）。
      留一个可替换的接缝，测试把它换成固定路径就行。
      生产代码里它就是个转发，没有额外逻辑，多这一层几乎零成本。
    """
    return os.getcwd()


def _first_user_text(messages) -> str:
    """从一段消息里找第一句用户说的话，压成一行当预览

    为什么用"第一句"而不是"最后一句"：
      会话列表按时间倒序，第一句最能说明"这次聊的是什么"。
      最后一句往往是"嗯"、"继续"、"好的"，看不出任何主题。

    为什么要兼容 str 和 list 两种 content：
      历史里 content 是"内容块列表"（[{"type":"text","text":...}]），
      但测试里、以及早期版本写下的会话文件里可能是纯字符串。
      两种都读，不至于因为一条老数据就让整份列表显示不出来。

    截断到 36 个字符：
      一行要塞下"时间 + 条数 + 预览"，终端宽度减去前面那些只剩这么多。
      中文 36 字已经足够表达一个主题了。
    """
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue  # 只看用户说的；system 是提示词，assistant 是模型的回答

        content = message.get("content")
        if isinstance(content, str):  # 老格式 / 测试数据
            text = content
        elif isinstance(content, list):  # 标准格式：内容块列表
            text = " ".join(
                block.get("text", "") for block in content
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
            )
        else:
            continue  # None 或其他奇怪结构，跳过这一条继续找

        text = " ".join(text.split())  # 换行、连续空格压成单个空格，否则列表会错行
        if text:
            return text[:36] + ("…" if len(text) > 36 else "")
    return "（没有用户消息）"  # 只说了一句 /cost 就退出的会话会是这种


# =============================================================================
# 四、/init —— 生成项目记忆骨架（兑现 ROADMAP 的 M2）
# =============================================================================

async def cmd_init(conversation, args: str) -> None:
    """生成 THINKER.md 骨架（会话内唯一的入口）

    【为什么做成斜杠命令，而不是命令行参数】
      原来的 `thinker --init` 必须**启动前**敲。而人往往是聊到一半才发现
      "这个项目的约定该写进 THINKER.md"，这时候退出重开再进来，上下文就断了——
      为了写一份记忆文件把正在进行的对话丢掉，很不划算。
      2026-11-08 清理时把 CLI 那条路删掉了：两个入口意味着主目录守卫、提示文案、
      测试都要维护两份，而"必须先退出"本身就是个没必要的限制。

    参数（按空格切成开关，顺序无关）：
      --global  写全局记忆（~/.thinker/THINKER.md），对所有项目生效
      --force   覆盖已存在的文件
      --here    允许在用户主目录里生成（默认拒绝，见下）

    为什么在主目录里默认拒绝（2026-11-08 第 14.1 轮补）：
      有用户从 `PS C:\\Users\\Jarvis>` 启动了 thinker，再执行 /init，
      于是生成了 `C:\\Users\\Jarvis\\THINKER.md`——一份写着
      "（没检测到常见的项目标志文件）"的骨架，却会成为**所有从主目录启动的
      会话**的项目记忆。它描述的不是任何项目，只是把一条错误的小知识
      反复喂给模型。
      这类错误在终端里看不出来：命令回的是"已生成项目记忆"，看着完全正常。
      所以默认拒绝 + 明确告诉用户"请先 cd 到项目目录"；
      真要写在这儿（少数人确实拿主目录当工作区），加 --here 就行。

    为什么默认不覆盖：
      用户可能已经在里面手写了几百字的项目约定，一条命令全毁掉的代价
      远大于"多打一次 --force"的便利。
      这类"不可逆 + 高价值"的默认值，一律选保守的那边。

    边界：
      文件已存在且没给 --force → 提示"没有覆盖"并返回，不改动任何内容。
    """
    # 同样放函数内 import：只有真的执行 /init 时才需要写盘相关的东西。
    from core.prompt.memory import (
        GLOBAL_MEMORY_PATH,
        MEMORY_FILENAME,
        is_user_home,
        write_init_file,
    )

    ui = conversation._ui_manager
    flags = args.split()  # 开关按空格切；和 parse() 保留整串不同，这里就是要逐项判断
    scope = "global" if "--global" in flags else "project"
    force = "--force" in flags

    # 主目录守卫：只拦"项目"这一档。
    #   --global 写的是 ~/.thinker/THINKER.md，那本来就是跟人走、不跟项目走的，
    #   在主目录里执行它完全正当，不该拦。
    if scope == "project" and is_user_home() and "--here" not in flags:
        ui.print_error(f"当前目录是用户主目录：{os.getcwd()}")
        ui.print_info("在这里生成的 THINKER.md 会成为所有「从主目录启动」的会话的项目记忆，")
        ui.print_info("而它描述的不是任何具体项目。请先 cd 到项目目录再执行 /init。")
        ui.print_info("确实要写在这里，请加 --here。")
        return

    if scope == "global":
        target = GLOBAL_MEMORY_PATH.expanduser()  # ~ 不展开的话 exists() 永远是 False
        what = "全局记忆"
        next_step = "按实际习惯改「说话方式」「动手习惯」，尤其是那几条红线（不要自动提交）。"
    else:
        target = os.path.join(os.getcwd(), MEMORY_FILENAME)
        what = "项目记忆"
        next_step = "补充「代码约定」「不要做的事」两节，模型每轮都会读到。"

    existed = os.path.exists(target)  # 先记下来：write_init_file 跳过了也不会告诉我们
    path = write_init_file(force=force, scope=scope)  # 真正写盘就这一行（项目/全局共用同一函数）

    if existed and not force:
        ui.print_warning(f"{what}已存在，没有覆盖：{path}")
        ui.print_info("想重新生成请加 --force（会覆盖你现在的内容）")
        return

    ui.print_success(f"已生成{what}：{path}")
    ui.print_info(next_step)
    # 这句必须说：记忆是在 start_conversation 里拼进系统提示词的，
    # 也就是"启动时读一次"。改完不重启，模型这一轮还是按老规矩来，
    # 用户会以为命令没生效。
    ui.print_info("注意：记忆是启动时读进系统提示词的，改完要重启 thinker 才生效。")


# =============================================================================
# 五、/cost —— 这次会话花了多少、缓存有没有帮上忙
# =============================================================================

async def cmd_cost(conversation, args: str) -> None:
    """打印成本与上下文占用

    为什么这条必须有：
      第 6 轮加了缓存命中率，但它只出现在每轮结束的状态行里，滚两屏就看不见了。
      而且那是"这一轮"的视角，回答不了"我这个下午一共花了多少"。
      没有这个数字，用户没法判断"要不要换个便宜模型"、
      "缓存到底有没有省到钱"——省钱的机制看不见，就等于不存在。

    口径说明（这几个数字都是累计的，不是这一轮的）：
      prompt_tokens / cached_tokens 由 APIClient._record_usage 每次请求累加；
      total_cost 只在接口返回 usage.model_extra.cost 时才累加。
    """
    ui = conversation._ui_manager
    api = conversation._api_client
    history = conversation._history_manager

    cost = api.total_cost
    # 关键取舍：0 到底是什么意思？
    #   有两种可能——真的一分钱没花，或者接口根本不返回 cost 字段。
    #   从数字上分不清，所以绝不能显示 "$0.00"：那会让人以为免费，然后放开了用。
    #   显示"未提供"才是诚实的。（spark-x2.6 这类中转站大概率不返回 cost。）
    cost_text = f"${cost:.2f}" if cost else "未提供（接口没返回 cost 字段）"

    lines = [
        f"花费：{cost_text}",
        # 千分位：48213 和 48,213 的可读性差得远，而 token 数动辄五位数。
        f"输入 token：{api.prompt_tokens:,}",
        f"命中缓存：{api.cached_tokens:,}（{api.cache_hit_rate:.1f}%）",
        # current_context_window 本身是字符串（"11.8"），因为状态行要直接拼进 f-string。
        f"上下文占用：{history.current_context_window}%",
        # 条数能解释"为什么上下文这么大"：压缩过之后会突然掉一截，
        # 看到条数变少就知道是压缩生效了，而不是哪里出错了。
        f"当前消息数：{len(history.messages_history[-1])}",
    ]

    # 命中率为 0 时补一句解释。为什么值得单独说：
    #   0% 有两个完全不同的原因——接口不支持提示词缓存（换供应商才能解决），
    #   或者消息前缀一直在变（比如系统提示词里带了时间戳，每次请求都不一样）。
    #   不点出来，用户只会觉得"缓存这东西没用"。
    if api.cache_hit_rate == 0 and api.prompt_tokens > 0:
        lines.append("缓存命中为 0：要么接口不支持提示词缓存，要么消息前缀一直在变。")

    for line in lines:
        ui.print_info(line)


# =============================================================================
# 六、/compact —— 立刻压一次，不等 80%（第 14.5 轮）
# =============================================================================

async def cmd_compact(conversation, args: str) -> None:
    """手动压缩上下文，不看有没有过阈值

    【为什么需要手动这一下】
      自动压缩只在超过 80% 时动手，那是"防爆炸"的兜底。
      但有一类情况永远等不到 80%：刚让模型试了七八种写法，过程很长、
      结论只有一句。这时候上下文可能才 30%，压掉之后每一轮都省，
      而没有 /compact 的话用户对此毫无办法。

    【为什么提示里要说"会调用一次摘要模型"】
      压缩不是本地文本处理：它会把被删的那段交给模型总结，真花钱。
      用户按一下 /compact，账单上会多一次请求，不说清楚会以为是 bug。
      这也是项目一贯的取舍：凡是会花钱的动作，先在界面上说一声。

    参数 args：暂时不用。将来可能支持 "/compact 0.5" 指定压掉多少比例，
      现在先只做一个"压到边界"的版本（保留最近 N 条、前面整段压完），
      少一条没人验证的路径。
    """
    ui = conversation._ui_manager
    history = conversation._history_manager

    # 只有系统提示词时没有任何"对话轮次"可压。
    # 为什么要提前拦：压缩是按"用户消息"切段的，一段都找不到时
    # 底层会安静地什么都不做，用户看到"已压缩、省了 0 token"只会更困惑。
    if len(history.messages_history[-1]) <= 1:
        ui.print_warning("当前上下文只有系统提示词，没有可压缩的内容。")
        return

    ui.print_info("正在压缩上下文…（会调用一次摘要模型，产生一次请求）")
    stats = await history.compact_now()

    # 【2026-11-11 第 25 轮】先看"到底压没压"，再看"省了多少"。
    #   原来只有后者，于是"没有可压内容"和"摘要失败"都会被说成
    #   "摘要太长不划算"——把用户往错误的方向带（他会以为多聊几句再压就行，
    #   实际是再压一百次也不会有效果）。
    if not stats["compressed"]:
        if stats["reason"] == "summarize_failed":
            ui.print_warning("摘要没有拿到，历史原样保留（一条都没删）。稍后再试一次。")
        elif stats["reason"] == "only_previous_summary":
            ui.print_warning("能压的内容已经压完了（剩下的只是上次的摘要）。建议用 /clear 开新会话。")
        else:  # nothing_to_compress
            ui.print_warning("没有可压缩的较早对话（剩下的都是最近内容）。建议用 /clear 开新会话。")
        return

    # 为什么用 token 而不是"条数"判断有没有效果：
    #   压缩不是纯删除——它会在原位置插一条"历史已压缩 + 摘要"的公告。
    #   删掉 3 条、插入 1 条，条数可能只差 2；极端情况下摘要比被删内容还长，
    #   条数变少了、token 反而更多。用户关心的是"省了多少上下文"，不是条数。
    if stats["after_tokens"] >= stats["before_tokens"]:
        ui.print_info("这次压缩没省下 token：摘要本身也要占长度，被删的内容太短时不划算。")
        ui.print_info("可以直接继续；等对话再长一些再压更容易见效。")
        return

    saved = stats["before_tokens"] - stats["after_tokens"]
    percent = (saved / stats["before_tokens"] * 100) if stats["before_tokens"] else 0
    ui.print_success(
        f"已压缩：{stats['before_count']} 条 → {stats['after_count']} 条，"
        f"约 {stats['before_tokens']:,} → {stats['after_tokens']:,} token"
    )
    ui.print_info(f"省了约 {saved:,} token（{percent:.0f}%）。")
    # 这句必须说：压缩是"整体替换消息列表"，前缀从中间断了，
    # 下一轮请求的缓存命中会归零、按原价计费。不讲的话，
    # 用户过一会儿看 /cost 发现花费跳涨，会以为是压缩本身的错。
    ui.print_info("注意：消息列表变了，下一轮的提示词缓存会失效，那一次输入按原价计费。")


# =============================================================================
# 七、/clear —— 清空上下文并开一个新会话（第 14.5 轮）
# =============================================================================

async def cmd_tasks(conversation, args: str) -> None:
    from core.background import control

    result = await control(conversation.context, args)
    conversation._ui_manager.print_info(str(result))


async def cmd_clear(conversation, args: str) -> None:
    """/clear —— 清空上下文，同时换一个新的会话文件

    【为什么不是"把消息列表清空"这么简单】
      只清内存的话，旧内容还在 JSONL 里。用户下次 `--continue`、
      或者用 /resume 选中那个文件，刚清掉的对话会原样回来——
      他会认为命令坏了，而且没法知道是"清了内存、文件还在"。
      所以清空必须同时换文件：新会话从零开始，旧文件留着还能 /resume。
      这样 /clear 才是"开新话题"的正确入口，而不是一个假动作。

    【为什么不顺便重置花费】
      花费是"这个进程到目前为止"的真实开销，清上下文不能让已经花掉的钱消失。
      清零等于骗人。清不了，就说清楚（见下面的提示）。
    """
    ui = conversation._ui_manager
    before_count = len(conversation._history_manager.messages_history[-1])

    old_path, new_path = conversation.reset_conversation()

    ui.print_success(f"已清空上下文（{before_count} 条 → 1 条系统提示词）。")
    # 【第 21.7 轮】新文件是懒创建的：clear 本身不落盘。
    #   new_path 为 None 表示"新会话还没建"，要明说什么时候会建——
    #   不说的话，用户去 ~/.thinker/skills/.. 找新文件找不到，会以为 clear 坏了。
    if new_path is not None:
        ui.print_info(f"新会话文件：{new_path.name}")
    else:
        ui.print_info("下一次真正提问时会创建新会话文件（斜杠命令不算）。")
    if old_path is not None:
        # 明说旧文件还在：用户可能以为"清空=删除存档"，那样下次想找回就白找了。
        ui.print_info(f"旧会话仍在：{old_path.name}（想回去用 /resume）")
    ui.print_info("累计花费不重置：/cost 显示的是本次进程的总开销。")


# =============================================================================
# 八、注册
#
async def cmd_agents(conversation, args: str) -> None:
    """/agents —— 列出内置的子 agent 类型（第 18 轮新增）

    为什么需要这条命令：
      类型、工具白名单、模型都写在 builtin_agents.py 里。没有它，用户要么去读源码，
      要么只能从 task 说明书里猜。一条命令把"现在有几类、各自能干什么、用什么模型"
      一次说清。

    为什么没有 reload 参数：
      定义是代码的一部分，改完要重启进程——和改其它代码一样。
      简化之后没有"扫目录"这回事，也就没有可重载的东西。
      （前一版有 reload，是因为那时刻意支持从 .thinker/agents 读 md。）
    """
    from tools.subagent.subagent_manager import SubagentManager  # 局部导入：避免命令模块和工具模块在导入期互相牵连

    ui = conversation._ui_manager
    specs = SubagentManager().list_specs()

    ui.print_info(f"内置 {len(specs)} 个子 agent：")
    for spec in specs:
        # 一行摘要 + 一行人设说明。
        #   为什么把工具和模型也打出来：用户能一眼判断"派它会不会弹审批"
        #   （只读工具免审批）、"会不会用到大模型"。
        ui.print_info(f"  {spec.name}  工具：{spec.tools_text()} ｜ 模型：{spec.model_text()}")
        ui.print_info(f"    {spec.description}")


# =============================================================================
# 八点四、工作模式（2026-11-12 第 33 轮）
#
# 【为什么模式必须有一条命令，而不是只靠 Shift+Tab】
#   快捷键依赖终端把 Shift+Tab 当成 \x1b[Z 送进来，而 Windows 各终端行为不一致
#   （conhost 传统模式可能直接给 \t，和补全键撞车）。/mode 走的是"读一整行再解析"，
#   任何终端、任何输入法下都一样，它是唯一 100% 可靠的入口。
#   快捷键是顺手，命令是保底——顺序不能反过来。
#
# 【为什么列表要带颜色】
#   四种模式的区分方式就是颜色（底栏那一条）。列表里不上色，用户得自己
#   把"计划模式"和底栏里的浅绿对上号；上色之后是直接对应上的。
# =============================================================================

async def cmd_mode(conversation, args: str) -> None:
    """/mode —— 查看或切换工作模式

    用法：
      /mode            列出四档，标出当前是哪一档
      /mode plan       直接切到某一档（也认 acceptEdits、bypass 这些别名）

    为什么不带参数时只列不切：
      这条命令最常见的用法是"我现在是哪一档？"——尤其按了 Shift+Tab 之后
      想确认一下。默认动作应该是回答这个问题，而不是替用户做决定。
    """
    # 局部导入：modes 只被这一条命令和 conversation 用到，
    # 放模块顶部会让"命令模块 → 模式"在导入期就成形，收益为零。
    from core.modes import MODE_SPECS

    ui = conversation._ui_manager
    arg = (args or "").strip()

    if not arg:
        current = conversation.mode
        ui.print_info("工作模式（Shift+Tab 或 Alt+T 循环切换）：")
        for spec in MODE_SPECS:
            # ▸ 标当前档。不用颜色区分"当前"，是因为每行本身已经有颜色了，
            # 再用颜色表达"选中"会和模式配色打架。
            mark = "▸" if spec.name == current else " "
            ui.print_mode_line(spec.name, f"{mark} {spec.label}（{spec.name}）— {spec.summary}")
        ui.print_info("切换写法：/mode default、/mode plan、/mode accept、/mode auto")
        return

    ok, message = conversation.set_mode(arg)
    if not ok:
        names = "、".join(spec.name for spec in MODE_SPECS)
        ui.print_warning(f"{message}。可选：{names}")
        return
    # 【第 33.3 轮】set_mode 不再自己往屏幕上写东西，由这里补一行。
    #   为什么用 print_mode_status 而不是 print_info：这一行要和快捷键那条
    #   长得一模一样（同样带 ▸▸、同样用模式色），否则同一个状态在两种入口下
    #   会有两种长相，用户会以为是两个不同的功能。
    ui.print_mode_status(conversation.mode, message)


# =============================================================================
# 八点五、MCP 服务器运行时状态（2026-11-12 第 31 轮）
#
# 【和 `thinker mcp list` 的分工——这块最容易被问"list 不是也能看吗"】
#   终端里的 `thinker mcp list` 读的是**配置文件**，回答"我配了什么"；
#   这里的 /mcp 看的是**当前进程已经建立的连接**，回答"哪些真的连上了"。
#   两者会不一致，而这不一致本身就是信息：
#     文件里配了 3 个，/mcp 显示 2 个已连接 + 1 个失败
#       → 那个失败的就是当前真正要修的问题。光看配置永远发现不了。
#
# 【为什么 /mcp 不改配置（不做 /mcp add、/mcp remove）】
#   会话内的连接是用 AsyncExitStack 挂在后台任务上的（见 client.py 的 _run）。
#   临时往已建好的连接里插一条、或者摘一条，等于让工具表变成"一半新一半旧"，
#   而工具清单在提示词前缀里，动一次就废一次缓存。
#   配置改动统一走终端命令、改完重启——这条边界比"少敲几行"重要。
#
# 【为什么状态要分行上色，而不是统一 print_info】
#   这条命令存在的唯一意义就是"一眼看出哪个不对"。
#   绿勾=连上、红叉=失败、黄色感叹号=配置阶段就被跳过，
#   扫一眼就能定位；全部灰字得逐行读，那就退化成又一份日志了。
# =============================================================================

async def cmd_mcp(conversation, args: str) -> None:
    """/mcp —— 列出所有 MCP 服务器，标明哪个连上了、各自几个工具（第 31 轮新增）

    参数 args：不接受任何参数。带了参数不报错，而是把用户引到正确的入口——
      想加服务器的人敲 /mcp add xxx 是最自然的误用，回一句"参数错误"帮不上忙。
    """
    args = args.strip()
    ui = conversation._ui_manager  # 所有输出走门面，不直接 print

    if args:
        # 用户十有八九是在会话里就想加服务器（/mcp add xxx）。
        # 把整串原样接到终端命令后面，而不是无脑再补一个 add——
        # 那样 `/mcp add foo` 会被拼成 "thinker mcp add add foo"，看着像在敷衍。
        first = args.split()[0].lower()
        if first in ("add", "remove", "rm", "list", "ls", "get"):
            hint = f"thinker mcp {args}"
        else:
            hint = f"thinker mcp add {args}"  # 只给了名字，按最常见的意图补成 add
        ui.print_info(f"/mcp 不带参数。要增删服务器，退出后在终端执行：{hint}")
        return

    # 两跳取客户端：Conversation → ToolManager(类属性) → MCPClient。
    # 用 getattr 而不是直接点：命令要能在测试里用假 conversation 跑
    #（第 14 轮立的规矩），假对象没有 _mcp_client，直接点会 AttributeError。
    tool_manager = getattr(conversation, "_tool_manager", None)
    client = getattr(tool_manager, "_mcp_client", None)
    if client is None:
        # 如实说"读不到"，而不是显示"没有服务器"——后者会让人以为配置丢了
        ui.print_error("MCP 客户端还没初始化，读不到连接状态。")
        return

    items = client.status_snapshot()  # 此刻的状态快照（不等待连接，可能含"连接中"）

    if not items:  # 文件不存在或配置为空
        ui.print_info("还没有配置任何 MCP 服务器。")
        ui.print_info("在终端里加一个：thinker mcp add 12306 -- npx -y 12306-mcp")
        ui.print_info(f"配置文件：{client.config.config_path}")
        return

    # 先算汇总：用户第一眼想知道的是"几个连上了"，逐行细节是第二步
    counts = {"connected": 0, "failed": 0, "connecting": 0, "skipped": 0, "idle": 0}
    for item in items:
        counts[item["state"]] = counts.get(item["state"], 0) + 1  # get 兜住未来新增的状态

    summary_parts = []
    if counts["connected"]:
        summary_parts.append(f"已连接 {counts['connected']}")
    if counts["connecting"]:
        summary_parts.append(f"连接中 {counts['connecting']}")
    if counts["failed"]:
        summary_parts.append(f"失败 {counts['failed']}")
    if counts["skipped"]:
        summary_parts.append(f"跳过 {counts['skipped']}")
    if counts["idle"]:  # 正常流程不该出现，出现了也要显示出来，别静默
        summary_parts.append(f"状态未知 {counts['idle']}")
    summary = "，".join(summary_parts)
    ui.print_info(f"MCP 服务器 {len(items)} 个" + (f"（{summary}）" if summary else ""))

    for item in items:
        # 顺序就是 status_snapshot 给的顺序：配置里的正常项在前（保持文件顺序），
        # 被跳过的排最后——它们是"配了但本版本用不了"，混在正常项里会让人以为也在连。
        name, state, detail = item["name"], item["state"], item["detail"]
        if state == "connected":
            # 名字放最前面：多个服务器时，用户是按名字找那一行的，不是按状态找
            ui.print_success(f"{name} · {detail}")
        elif state == "failed":
            ui.print_error(f"{name} · 连接失败 · {detail}")
        elif state == "skipped":
            ui.print_warning(f"{name} · 已跳过 · {detail}")
        elif state == "connecting":
            ui.print_info(f"{name} · 连接中…")
        else:  # idle：连完了却既没成功也没失败，属于异常状态，用黄色提示而不是静默跳过
            ui.print_warning(f"{name} · {detail}")

    ui.print_info(f"配置文件：{client.config.config_path}")
    ui.print_info("改配置：终端里 thinker mcp add/remove，改完重启 thinker 生效")


# =============================================================================
# 九、技能（2026-11-10 第 21 轮；第 24 轮去掉命令登记）
#
# 这一节只做一件事：
#   /skills —— 看清楚现在加载了什么、哪些字段没生效、扫描时出了什么问题。
#
# 【第 24 轮】原来还有第二件事：把每个技能登记成 /名字 命令。
#   现已取消，理由写在前面（"技能不再登记成斜杠命令"那段）。
#   技能的唯一调用方是模型自己（skill 工具），用户侧只有 /skills 这一个入口。
#
# 技能的正文怎么渲染、同名怎么覆盖、目录在哪，都在 tools/skill/ 里。
# 命令层不重复实现那些规则，只取"已经扫好的清单"。
# =============================================================================

def _truncate_by_width(text: str, max_cols: int) -> str:
    """按「显示列数」截断文本，超宽补省略号（2026-11-10 第 21.11 轮新增）

    为什么必须按列数而不是字符数：
      中文一个字占 **2 列**。上一版截"46 个字符"，46 个汉字实际占 92 列，
      加上名字列和标签就超出终端宽度——用户看到的"突然换行"就是这么来的
      （同一行里 ASCII 多的没折、汉字多的折了，看起来像随机发生）。
      终端折行只认列数，所以截断也必须只认列数。

    参数 max_cols：允许占用的最大显示列数（含省略号本身占的 1~2 列）。
    """
    cols = 0
    for index, char in enumerate(text):
        cols += _display_width(char)
        if cols > max_cols - 1:  # 留出省略号的位置
            return text[:index] + "…"
    return text


def _skill_summary_text(description: str, max_cols: int = 60) -> str:
    """把技能描述压成 /skills 列表里的一句话（2026-11-10 第 21.10 轮新增）

    两步：
      1. 去掉"触发：…"尾巴——触发词是给**模型**挑技能用的，
         人浏览列表只需要知道"这是干什么的"；留着它，一行能拖出两三屏宽。
         只认中文"触发：/触发:"和英文 "Triggers:"，且必须出现在前 8 字符之后
         ——开头就出现的"Use this skill…"是描述本体，不能当成触发词尾巴砍掉。
      2. 按 max_cols **列**截断（不是字符！见 _truncate_by_width 的说明）。
         默认 60 列对汉字是 30 个字；调用方按终端宽度动态算这个值。

    参数 max_cols：摘要允许占用的显示列数（中文按 2 列算）。
    """
    text = " ".join((description or "").split())
    for marker in ("触发：", "触发:", "Triggers:"):
        cut = text.find(marker)
        if cut >= 8:  # 出现在开头说明没有摘要本体，不能砍
            text = text[:cut]
            break
    text = text.strip().rstrip("。，；;、,")
    if not text:
        return "（无描述）"
    return _truncate_by_width(text, max_cols)


# 【第 24 轮】这里原来有三个函数，负责把技能登记成 /名字 命令（第 21 轮引入）：
#   _one_line_summary / _make_skill_handler / register_skill_commands。
# 技能改成"只由模型调用"之后，它们整个失去了服务对象：
#   · 没有命令表项 → 不需要把描述压成一行摘要；
#   · 没有命令入口 → 不需要用闭包造 handler；
#   · 没有登记动作 → 不需要名字台账、也不需要"重扫时整批撤销"。
# 现在技能的唯一出口是两处，都在 tools/skill 里：
#   · skill 工具（模型按需加载正文）；
#   · /skills 命令（用户看清单、reload、install）。
# 留这段注释而不是直接删干净，是因为将来有人翻历史会问"技能命令哪去了"。


async def _install_from_command(conversation, raw: str) -> None:
    """/skills install 的执行体：下载/拷贝 → 立刻重扫技能表

    参数 raw：`install` 之后的那一段，可能带 --force。

    为什么装完要立刻重扫，而不是提示"请重启"：
      用户刚装完就会去 /skills 里找它。让他重启，等于把"装成功"和
      "看得见"拆成两步，中间那段时间他只会觉得命令没生效。
      重扫的代价只是一次几毫秒的目录扫描。

    为什么下载是同步的（没有丢线程池）：
      命令本身就是"等它做完再回到输入提示"的语义，界面这段时间没有别的事要做；
      做成可中断（Esc 取消下载）需要把 urllib 拆成流式 + 检查标记，属于另一轮的活。
      先让它 60 秒超时兜底，不要为了这个把结构复杂化。
    """
    from tools.skill.installer import install_from
    from tools.skill.skill_manager import SkillManager  # 【第 24 轮】装完要重扫技能表

    ui = conversation._ui_manager

    # 开关位置无所谓：`install --force <地址>` 和 `install <地址> --force` 都认。
    #   为什么不写成"第一个必须是地址"：用户从别处复制命令时，开关常在前面。
    parts = raw.split()
    force = "--force" in parts
    target = " ".join(piece for piece in parts if piece != "--force").strip()

    if not target:
        ui.print_error("用法：/skills install <GitHub 地址 | 本地目录> [--force]")
        ui.print_info("例如：/skills install https://github.com/anthropics/skills")
        ui.print_info("GitHub 地址会转成 codeload 的 tar.gz 下载（本机 github.com 的 TLS 不通）。")
        return

    ui.print_info(f"正在安装：{target}")
    report = install_from(target, force=force)

    # 三种结局分开打印：成功是绿色的、跳过是黄色的、失败是红色的。
    #   混成一段的话，用户扫一眼分不清"装上了几个"和"坏了几个"。
    for name, path in report.installed:
        ui.print_success(f"已安装 {name} → {path}")
    for name, reason in report.skipped:
        ui.print_warning(f"跳过 {name}：{reason}")
    for message in report.errors:
        ui.print_error(message)

    if not report.total:
        ui.print_info("没有装上任何技能。")
        return

    # 装完立刻重扫：否则用户要重启才看得到新技能。
    # 【第 24 轮】这里原来调 register_skill_commands()，现在技能不再登记成命令，
    #   只需要让技能表重扫一遍（SkillManager.reload），再补登记 skill 工具本身。
    SkillManager().reload()
    tool_manager = getattr(conversation, "_tool_manager", None)
    added = tool_manager.refresh_skill_tool() if tool_manager is not None else False
    # 计数从技能表拿，不自己攒：list_specs() 是权威来源，另算一遍迟早对不上。
    ui.print_info(f"已重新扫描：现在共 {len(SkillManager().list_specs())} 个技能（/skills 查看）。")
    if added:
        # 和 /skills reload 同一条提醒：工具清单进了缓存前缀，变了就按原价计费一次。
        ui.print_info("skill 工具是这次新登记的：下一轮请求的工具清单会变，提示词缓存会失效一次。")


async def cmd_skills(conversation, args: str) -> None:
    """/skills —— 列出已加载的技能；reload 重扫；install 从地址/目录装

    为什么这条必须有：
      技能的目录、优先级、哪些字段没生效、扫描时哪一行写坏了……这些信息
      如果只在启动日志里出现一次，用户改完文件想知道"现在到底加载了什么"
      就只能去翻源码。一个"只写不读"的机制，用户没法信任它——
      和 /memory 那条命令的理由一模一样（第 14 轮）。

    参数 args：
      "reload"             → 重扫目录、必要时补登记 skill 工具；
      "install <地址> [--force]" → 装技能（第 21.5 轮新增，见下面的 _install_from_command）；
      其他/空              → 只看不清单，不做任何改动。
      为什么区分：重扫会改变 tools 清单（技能从 0 变 1 时），
      那会让提示词缓存失效一次。不该在"我只是想看看"的时候发生。
    """
    from tools.skill.skill_manager import SkillManager, global_skills_dir, project_skills_dir

    ui = conversation._ui_manager
    raw_args = (args or "").strip()
    lowered = raw_args.lower()

    # 【第 21.5 轮】install 走独立分支：它会下载文件、改磁盘，
    #   和"列清单/重扫"完全不是一类操作，混在一个 if 里迟早互相影响。
    if lowered == "install" or lowered.startswith("install "):
        await _install_from_command(conversation, raw_args[len("install"):].strip())
        return

    manager = SkillManager()  # 提前建：reload 和下面的清单展示用的是同一个实例

    wants_reload = lowered == "reload"

    if wants_reload:
        # 【第 24 轮】技能不再登记成命令，reload 只剩两件事：重扫技能表、补登记 skill 工具。
        manager.reload()
        # 技能从 0 变 1 时，工具表里还没有 skill，需要补登记（见 ToolManager.refresh_skill_tool）。
        tool_manager = getattr(conversation, "_tool_manager", None)
        added = tool_manager.refresh_skill_tool() if tool_manager is not None else False
        # 数量直接问技能表：它是唯一权威来源，另外攒一个计数迟早对不上。
        ui.print_success(f"已重新扫描技能目录，共 {len(manager.list_specs())} 个技能。")
        if added:
            # 必须提醒：工具清单在缓存前缀里，变了就会让下一轮缓存命中归零、按原价计费一次。
            # 不说的话，用户过一会儿看 /cost 发现贵了一下，会以为是 reload 的 bug。
            ui.print_info("skill 工具是这次新登记的：下一轮请求的工具清单会变，提示词缓存会失效一次。")

    specs = sorted(manager.list_specs(), key=lambda spec: spec.name)  # 按名字排，稳定
    if specs:
        # 顺序固定成"全局在前、项目在后"：和扫描顺序一致，用户容易对上。
        ui.print_info(f"全局目录：{global_skills_dir()}")
        ui.print_info(f"项目目录：{project_skills_dir()}")
        ui.print_info("")
        ui.print_info(f"已加载 {len(specs)} 个技能：")
        # 【第 21.10 轮】列对齐 + 摘要瘦身，修掉"一行一条缠成一团"的乱象：
        #   · 名字列按最长的名字补齐（复用 /help 的显示宽度函数，中文按 2 列算），
        #     视线顺着名字列往下扫，不用在一串字符里找边界；
        #   · 摘要砍掉"触发：…"尾巴并截到 46 字：触发词是给**模型**挑技能用的，
        #     人浏览列表只需要知道"这是干什么的"，一条命令一项，基本不折行。
        name_width = max(_display_width(spec.name) for spec in specs)
        # 【第 21.11 轮】摘要列宽按**终端实际宽度**动态算，不再写死 46 字符。
        # 【第 21.13 轮】预算里必须算上 **print_info 自带的圆点前缀（● + 空格 = 2 列）**
        #   和 4 列安全边距——上一版没算这两处，行宽恰好越界 2 列，
        #   rich 在"名字列和摘要之间的空格"处断行，表现为"有的行突然折行"（用户截图实测）。
        #   4 列边距：给全角引号这类"显示宽度难以精确预测"的字符兜底。
        #   预算口径用 rich 的 console.width：**实际做折行的是 rich**，
        #   预算和折行必须用同一个宽度口径，否则永远差那么两列。
        from ui.theme import console  # 局部导入：commands.py 其余部分不依赖 rich 的宽度

        tag_width = _display_width("[全局]")  # 两种来源标签显示宽度相同（各含 2 个汉字）
        overhead = 2 + 2 + 1 + name_width + 2 + tag_width + 1 + 4
        summary_cols = max(20, console.width - overhead)
        for spec in specs:
            # 标记位拼成一段括号，比每个技能打好几行更省屏幕。
            flags = []
            # 【第 24 轮后续清理】这里原来有一条：
            #     if not spec.user_invocable: flags.append("不进斜杠命令")
            #   第 24 轮取消"技能自动登记成 /名字"之后，这句话就在描述一个
            #   不存在的入口——用户看到它只会去 /help 里找那条命令，然后找不到。
            #   按 21.2 轮定下的口径（不认识的字段直接忽略、不展示），
            #   这个标记也一并删掉：字段本身仍然解析，只是不再有任何可见痕迹。
            if not spec.description.strip():
                # 【第 21.1 轮】没描述不再等于"模型看不到"，只是清单里显示占位文字。
                # 标记保留，是因为"给模型看的那一行信息量很低"仍然值得提醒用户补一句。
                flags.append("没有描述，清单里只显示占位")
            # 【第 21.2 轮】这里原来还有一行"未生效字段：…"（allowed-tools / model / hooks…）。
            #   整套 UNSUPPORTED_FIELDS 机制删掉了：不认识的字段直接忽略、不展示。
            #   少一个概念，就少一处"某人改了字段表、忘了改这里"的可能。
            suffix = f"（{'；'.join(flags)}）" if flags else ""
            # 标记位占用的列也要从摘要预算里扣：有标记的行摘要短一点，
            #   换来"有标记也没折行"——整齐比多看几个字重要。
            summary = _skill_summary_text(
                spec.description, max_cols=summary_cols - _display_width(suffix)
            )
            padding = " " * (name_width - _display_width(spec.name))
            ui.print_info(f"  /{spec.name}{padding}  [{spec.source_text()}] {summary}{suffix}")
    else:
        ui.print_warning("还没有加载到任何技能。")
        ui.print_info(f"在 {project_skills_dir()} 下建一个 <名字>/SKILL.md 就能用（也可以放 <名字>.md）。")

    # 同名覆盖：必须在列表下面单独说，否则用户会奇怪"我明明改了全局那份"
    for name, path in manager.shadowed:
        ui.print_info(f"同名覆盖：/{name} 用的是项目版本，被盖住的是 {path}")

    warnings = manager.warnings
    if warnings:
        # 扫描问题单独一段。为什么要主动打出来：第 16.1 轮的教训是
        # "静默降级 = 把 bug 藏起来"，一个名字写错、一个 frontmatter 没闭合，
        # 都只会表现为"技能没生效"，不说清楚用户只能靠猜。
        ui.print_warning(f"扫描时有 {len(warnings)} 条问题：")
        for warning in warnings:
            ui.print_info(f"  · {warning}")

    ui.print_info("")
    # 热更新的口径分两半，这里必须说清（见 docs/优化记录/21-… §热更新）：
    #   正文每次调用都现读，改字立即生效；元数据进了工具说明书和 REGISTRY，是快照。
    ui.print_info("只改正文不用 reload（每次都现读）；改了名字/描述/开关要 /skills reload。")


# =============================================================================
# 十、/model —— 在会话里换一个模型（2026-11-11 第 22 轮）
#
# 【为什么这条命令值得存在】
#   模型名写在 .env 的 OPENAI_MODEL 里，改它要：退出 → 打开编辑器 → 改一行 → 重启。
#   而人换模型的时机往往是"这句话太简单，不想用贵的"或者"这个模型答得不好，换一个"——
#   都发生在对话中间。为了换模型丢掉上下文，是这条命令要解决的第一个问题。
#   第二个问题是"我到底能有哪几个可选"：中转站的模型多到记不住，
#   问接口比翻文档靠谱，所以这条命令只做一件事：**把清单列出来让你选**。
#
# 【为什么只有一种用法：/model，不带任何参数】
#   一条"选择"命令的正确形态就是"给你选项、你按数字"。
#   一旦加出 /model list、/model <名字> 这类变体，用户就得先记住语法分支；
#   而其中最容易被用到的是"直接打名字"，它有个绕不开的坑——名字打错时，
#   要么得联网校验（把最该快的路径变慢，还把清单不全的中转站误伤），
#   要么不校验（打错了下一条消息直接 400，报错跟"换模型"看起来毫无关系）。
#   把入口收成一条，这个坑就不存在了：能选的名字一定是清单里真实存在的。
#
# 【为什么切换只影响本进程，不写回 .env】
#   写 .env 是改用户的配置文件，格式、注释、顺序都得原样保住，否则一次切换
#   可能把用户手写的几十行注释搞乱。而"临时试试另一个模型"是高频动作，
#   "以后固定用它"是低频动作——后者本来就该手动改一次 .env，
#   那才是唯一权威的地方。命令只负责前者。
# =============================================================================


# 判断"像不像对话模型"的关键词，**只用于排序，不做任何校验**。
# 为什么需要它：中转站动辄返回上百个名字（含 embedding、whisper、dall-e、
# 各种日期快照），按字母序排的话前 12 个很可能全是 tts-1 / text-embedding-3-small
# 这类根本不能聊天的东西，用户会觉得"列表没用"。
# 顺序本身有意义：靠前的先显示，gpt / claude 是绝大多数人真正要找的。
_DIALOG_MODEL_HINTS = (
    "gpt", "claude", "gemini", "deepseek", "qwen", "glm", "kimi",
    "llama", "mistral", "grok", "o1", "o3",
)

# 【这里故意不截断清单，全部列出来】
#   本来可以只显示前 12 条防刷屏，但那会让排在后面的模型**永远切不到**：
#   用户看不到就不敢输编号，输了越界也只会被当成取消。
#   而"能切到想要的模型"是这条命令唯一的功能，功能完整优先于观感。
#   代价是模型特别多（上百个）时要滚一屏——但那是一次性输出，滚过去就没了；
#   相比之下"有一个模型你永远选不了"是硬伤。


def _model_rank(name: str) -> tuple:
    """给模型名算排序权重，小的排前面

    返回二元组 (分组, 组内序号, 名字小写)：
      第一维：0 = 命中对话模型关键词（更可能是用户要找的），1 = 其他
      第二维：命中第几个关键词——"gpt" 排在 "o3" 前面，因为常见程度不同
      第三维：名字本身，保证同一组内顺序稳定（不稳定的排序每次 /model 都变，
             用户会以为自己看错了）

    为什么用子串匹配而不是前缀匹配：
      模型名的前缀五花八门（"anthropic/claude-3.5-sonnet"、"us.anthropic..."、
      "accounts/fireworks/models/llama..."），中转站会加各种前缀。
      子串匹配能全部命中，代价是偶尔误判（某个叫 "grok-embedding" 的排前面），
      但那只是排序位置差一点，不影响正确性。
    """
    lowered = name.lower()
    for index, hint in enumerate(_DIALOG_MODEL_HINTS):
        if hint in lowered:
            return (0, index, lowered)
    return (1, 0, lowered)


def _order_models(names, current: str):
    """把模型名排成"当前模型在最前，其余按像不像对话模型"的顺序

    参数 names  ：接口或 env 给的原始名字列表
    参数 current：当前正在用的模型名

    为什么要把当前模型顶到第一位：
      用户敲 /model 很可能是想"确认我现在用的是哪个"，或者"切回去刚才那个"。
      在 100 个名字里找一行看不出区别的字符串，是最没必要的工作。
      返回的列表里它仍然只出现一次（先按名字剔掉，再拼到最前面）。
    """
    others = [name for name in names if name != current]
    others.sort(key=_model_rank)
    return ([current] if current in names else []) + others


def _apply_model_switch(conversation, name: str) -> None:
    """执行切换并打回执

    为什么单独成一个函数（虽然现在只有一个调用点）：
      "怎么选到这个名字"和"选完之后要做什么"是两件事。前者是交互
      （列清单、读编号、取消），以后可能变；后者是语义
      （摘要模型跟不跟、缓存标记变不变、历史还在不在），不该跟着交互一起改。
      混在一个函数里，改交互的人很容易顺手删掉一行回执，
      而那行回执往往是用户唯一的解释来源。

    参数 name：目标模型名，取自清单，必然非空
      （get_numbered_choice 只会返回有效下标）。这里仍然兜了一次空值，
      因为它同时是 APIClient.switch_model 的调用方，不该假设上游永远正确。
    """
    ui = conversation._ui_manager
    api = conversation._api_client

    if name == api.model:
        # 不当作错误：用户从列表里点了当前这个，是很正常的操作
        ui.print_info(f"当前已经是 {name}，没有变化。")
        return

    try:
        previous, summary_changed, cache_changed = api.switch_model(name)
    except ValueError as exc:  # 只可能是空名字，switch_model 里唯一的显式校验
        ui.print_error(str(exc))
        return

    ui.print_success(f"模型已切换：{previous} → {name}")

    # 摘要模型这条必须说清楚是哪种情况，否则用户下次 /compact 时会疑惑
    # "怎么压缩用的还是老模型"（或反过来"我没配它怎么跟着变了"）。
    if summary_changed:
        ui.print_info(f"摘要模型跟着换成 {name}（.env 里没单独配 OPENAI_SUMMARY_MODEL）。")
    else:
        ui.print_info(f"摘要模型保持 {api.summary_model}（.env 里单独配的，不跟着换）。")

    if cache_changed:
        # 这条不是废话：从 claude 切到 gpt 会**关掉**缓存标记（继续发会被 400），
        # 反过来会打开。两种情况用户都可能遇到"怎么缓存命中突然变了"。
        state = "开启" if api.prompt_cache_enabled else "关闭"
        ui.print_warning(f"提示词缓存标记已{state}（按新模型的接口类型重算）。")

    # 【2026-12-26 第 37 轮】切换模型后同步上下文窗口：
    #   不同模型的窗口可能差好几倍（200k vs 64k）。不跟着换的话，
    #   "占用百分比"还按旧窗口算，压缩阈值会偏晚，切到小窗口模型后直接 400。
    #   自动模式下按新模型重算；若用户显式配了 MODEL_MAX_TOKENS，则保持显式值并说明。
    history = getattr(conversation, "_history_manager", None)
    if history is not None and hasattr(history, "update_window_for_model"):
        old_window, new_window, is_auto = history.update_window_for_model(name)
        if is_auto:
            if new_window != old_window:
                ui.print_info(
                    f"上下文窗口已按新模型调整：{old_window:,} → {new_window:,} token（压缩阈值同步更新）。"
                )
        else:
            ui.print_info(
                f"上下文窗口被显式配置固定为 {old_window:,} token，未随模型变化；"
                "去掉 MODEL_MAX_TOKENS 可自动适配。"
            )

    # 下面两句是"换模型之后会发生什么"的预告，各解决一个具体的困惑：
    #   1. 上下文还在不在 —— 在，不用重开，这是最常被问的；
    #   2. 下一轮为什么贵了一下 —— 不同模型的缓存不通用，前缀要重新建。
    ui.print_info("对话历史保留，下一条消息就用新模型。")
    ui.print_info("注意：不同模型的缓存不通用，下一次请求的输入按原价计费。")

    # 子 agent 和上下文窗口这两条只在真的可能造成误解时才提：
    #   子 agent 的 model 字段为 None 表示"继承"，继承的就是这里刚改的值；
    #   写死模型的那几个不受影响（用户会在 /agents 里看到各自写死的名字）。
    ui.print_info("标「继承」的子 agent 也会跟着用新模型；写死模型的不会变。")


async def cmd_model(conversation, args: str) -> None:
    """/model —— 列出接口支持的模型，输编号切换

    唯一用法就是 /model，没有其它参数形式。

    【为什么 handler 还在收 args】
      命令框架统一传 (conversation, args)，签名改不了。
      但传了参数不能一声不响地无视：用户凭直觉敲 /model gpt-4o 是很自然的，
      界面毫无反应他会以为命令坏了。所以给一句用法提示，
      然后**继续往下走**——不 return，让他照样能从清单里选，
      省掉"再敲一次 /model"这一步无谓操作。

    【清单拉不到时为什么不让人直接打名字】
      那是被明确砍掉的用法（见本节开头）。这里给的是能长期成立的解法：
      把候选写进 .env 的 OPENAI_MODELS，它是接口不可用时的唯一来源。
    """
    ui = conversation._ui_manager
    api = conversation._api_client

    # 子 agent 和 /resume 一样拒绝：它没有自己的输入循环，跑到这里只可能是
    # 上层误调。让它改主对话的模型是危险的——子 agent 本来只该管自己那一段。
    if getattr(conversation, "is_subagent", False):
        ui.print_error("子 agent 里不能用 /model。")
        return

    if (args or "").strip():
        ui.print_info("/model 不带参数，直接从下面的清单里选。")

    # 先报当前状态：用户敲 /model 的动机里，"确认我在用哪个"占很大一部分。
    # 摘要模型顺带一起显示，因为它经常和主模型不一样，而用户看不到别的地方。
    current = api.model
    ui.print_info(f"当前模型：{current}｜摘要模型：{api.summary_model}")
    ui.print_info("正在读取接口支持的模型列表…（最多等 10 秒）")

    names, source, error = api.list_models()

    if error:
        # 一定要说"为什么没有接口那份"，否则用户会以为接口真的只支持兜底那几个。
        # 放在 warning 而不是 error：命令仍然可用，只是清单的来源降级了。
        ui.print_warning(f"接口列表没拿到（{error}）")
        if names:
            ui.print_info(f"以下是 {source} 里的模型。")

    if not names:
        # 唯一真正"做不到"的情况：没有候选可列，选择器无从谈起。
        # 给出的解法必须是长期有效的，而不是"这次先这样"。
        ui.print_error("拿不到任何模型清单，没法列出候选。")
        ui.print_info("在 .env 里加一行 OPENAI_MODELS=a,b,c 当固定清单，再敲一次 /model。")
        ui.print_info("（或者直接改 OPENAI_MODEL 后重启，那个值启动时才会读）")
        return

    # 排序：当前模型第一，其余把 gpt/claude 这类聊天模型排前面。
    # 理由和"为什么只排序不过滤"见 _model_rank / _order_models。
    ordered = _order_models(names, current)
    labels = [f"{name}  ← 当前" if name == current else name for name in ordered]

    idx = await ui.get_numbered_choice("选择要使用的模型：", labels)
    if idx is None:  # 回车 / 非数字 / 越界，统一当取消（和 /resume 一个口径）
        ui.print_info("已取消，模型没有变化。")
        return

    _apply_model_switch(conversation, ordered[idx])


# =============================================================================
# 命令注册（放在文件末尾，理由见本节开头）

# 为什么放在文件末尾，而不是每条命令定义完就注册：
#   读代码的人按"头部说明 → 数据结构 → 工具函数 → 各命令 → 注册表"的顺序看下来，
#   最后一屏就能看到"到底有哪些命令"。散落在中间的话，得来回翻。
# =============================================================================

register(CommandSpec("help", "/help", "列出所有命令", cmd_help))
register(CommandSpec("memory", "/memory [文件名]", "查看模型记了什么（索引与正文）", cmd_memory))
register(CommandSpec("resume", "/resume", "在历史会话里选一个接着聊", cmd_resume))
register(CommandSpec("clean", "/clean", "清理旧会话：压缩归档（默认）或删除", cmd_clean))
register(CommandSpec("init", "/init [--global] [--force] [--here]", "生成 / 更新项目记忆骨架", cmd_init))
register(CommandSpec("cost", "/cost", "本次会话的花费与缓存命中", cmd_cost))
register(CommandSpec("compact", "/compact", "立刻压缩上下文（不等 80%）", cmd_compact))
register(CommandSpec("tasks", "/tasks [show|cancel ID]", "后台任务列表、show <ID> 看结果、cancel <ID> 取消", cmd_tasks))
register(CommandSpec("clear", "/clear", "清空上下文并开一个新会话", cmd_clear))
register(CommandSpec("agents", "/agents", "列出子 agent 类型（同时重新扫描目录）", cmd_agents))
# 【第 33 轮】工作模式。放在 /agents 后面、/mcp 前面：
#   它和 /model、/skills 一样属于"改当前会话的运行参数"，
#   归在一起读起来是连续的一类。
register(CommandSpec(
    "mode",
    "/mode [default|plan|accept|auto]",
    "查看或切换工作模式（四档）",
    cmd_mode,
))
# 【第 31 轮】MCP 的运行时视角：哪些连上了、几个工具、谁失败了。
#   和终端命令 `thinker mcp list`（只看配置文件）互补，不重复。
register(CommandSpec("mcp", "/mcp", "MCP 服务器：哪些连上了、各自几个工具", cmd_mcp))
# 【第 22 轮】换模型。
# 【第 24 轮】去掉了原来"必须先于技能命令登记"的说明：技能不再占用命令名，
#   登记顺序与它无关了。现在这里只是一个普通的内置命令。
register(CommandSpec(
    "model",
    "/model",
    "换模型：列出清单让你选",
    cmd_model,
))
# 【2026-11-10 第 21 轮】技能的管理入口。
# 【第 24 轮】不再是"技能命令的先驱"：技能已不登记成命令，不需要抢在内置命令前占位。
#   留着它是因为清单、reload、install 三个动作仍然只有这一个用户入口。
register(CommandSpec(
    "skills",
    "/skills [reload|install <地址>]",
    "列出技能；reload 重扫、install 装新技能",
    cmd_skills,
))
