# THINKER.md

> 这是这个项目的"长期记忆"。Thinker 每次启动都会读它，写在这里的约定对每一轮对话都生效。

## 这个项目是什么

Thinker 是一个用 Python 复刻 Claude Code 的终端编程助手：单层主循环 + 工具调用 + MCP 外部工具 + 子 agent + 上下文压缩。
**这是一个教学向项目**——代码里的注释比代码本身还多，每个"为什么这么写"都要讲清楚，读者是正在学习 agent 实现的人。

## 技术栈

- Python 3.12（`pyproject.toml` 里写的是 `>=3.8`，但实际开发和测试都在 3.12）
- `openai` SDK 走 OpenAI 兼容接口（`.env` 里配 base_url / model，当前用 `spark-x2.6`）
- `rich` 负责终端渲染，`mcp` 负责外部工具协议
- 依赖刻意保持轻量，**不要引入新依赖**

## 目录结构

```
src/
  core/          对话总管、API 客户端、历史/压缩、权限、提示词（含 memory.py）、斜杠命令（commands.py）
                 hooks.py 管生命周期 hook（读 ~/.thinker/settings.json、跑 shell、判阻断）
  tools/         内置工具 + MCP 适配 + 子 agent + 技能（skill/，见下）
                 mcp_config.py 管 MCP 配置的定位/读写；mcp_cli.py 管 `thinker mcp` 子命令
  ui/            显示与输入（theme 管配色符号）
  mcp_servers/   示例 MCP 服务器（weather / calculator）
test/            脚本式测试，不是 pytest
docs/优化记录/    每轮改动的详细记录
```

## 常用命令

```bash
# 启动（必须在项目根目录）
#   项目记忆、自动记忆目录、会话归属、文件工具的默认搜索起点，全都按"启动时的 cwd"算。
#   从 C:\Users\<你> 启动会把"家"当成项目：记忆写到家目录、改不到 D 盘的项目文件。
#   （.env 不受影响：python-dotenv 跟着包所在目录向上找，换目录照样读得到。）
thinker

# 验证：全部离线（不联网、不消耗模型额度）
#   47 个 Python 脚本一条命令跑完，末尾给"通过 / 假绿 / 失败"汇总和失败清单；
#   --list 只看会跑哪些，-k 关键字 只跑匹配的。单项调试仍可直接 python test/xxx.py。
python test/run_all.py
python -m compileall -q src

# demo 的 Node 逻辑回归没并进 run_all（它要 node，不是 python）
node demo/plane/test/game.test.js
```

MCP 配置走命令行改（第 30 轮），别手写 JSON：

```bash
thinker mcp add 12306 -- npx -y 12306-mcp   # -- 之后原样交给子进程
thinker mcp list                             # 名字 / 类型 / 完整命令
thinker mcp get 12306                        # 该条 JSON 原文
thinker mcp remove 12306                     # 别名 rm
```

项目记忆在会话内用 `/init` 生成（见下）。

会话内可用的斜杠命令（第 14 轮，`core/commands.py`）：

```
/help                              列出全部命令
/memory [文件名]                    看模型记了什么（不带参数看索引，带参数看正文）
/resume                            列出本项目历史会话，输编号切过去
/init [--global] [--force] [--here] 生成 / 更新 THINKER.md（主目录里默认拒绝）
/cost                              本次会话的花费、token、缓存命中率、上下文占用
/compact                           立刻压缩一次上下文（不等 80%，会调一次摘要模型）
/clear                             清空上下文并开一个新会话（旧会话文件保留，可 /resume 回去）
/clean                             清理旧会话存档：报占用 → 压缩归档（默认）或删除（二次确认）
/agents                            列出子 agent 类型、工具白名单、模型与来源（每次执行都会重扫 .thinker/agents）
/mode [default|plan|accept|auto]   查看或切换工作模式（四档）；不带参数列出全部并标出当前档
/mcp                               MCP 运行时状态：哪些连上了、各自几个工具、谁失败/被跳过
/model                            列出可选模型并切换（只影响本次进程，不写回 .env）
/skills [reload|install <地址>]    列出技能；reload 重扫；install 从 GitHub 地址/本地目录装新技能
```

技能文件放在 `.thinker/skills/` 下，但**不占用斜杠命令**：模型自己判断要不要调用（`skill` 工具），
用户侧只有 `/skills` 一个入口（看清单、reload、install）。格式与坑见下面「技能」一节。

## 技能（第 21 轮；第 24 轮去掉命令登记）

技能是**写在文件里的操作手册**，只把 `name + description` 常驻在 `skill` 工具的说明书里，
正文在模型真正用到时才从磁盘读。三层加载：

```text
.thinker/skills/<名字>/SKILL.md     项目级（进仓库）
~/.thinker/skills/<名字>/SKILL.md   全局（跟人走）
.thinker/skills/<名字>.md           单文件形态也行（没有支撑文件时）
```

同名时**项目覆盖全局**（和 THINKER.md 的层叠方向一致），被覆盖的那份在 `/skills` 里会标出来。

放在哪一档：
- **`~/.thinker/skills/`（全局）**：给"开发任何项目都用得上"的活，比如发版流程、排查套路、某技术栈的加接口步骤。
  Thinker 本身是工具，绝大多数技能应该放这里——绑死某个仓库的目录结构，换个项目就废了。
- **`<项目>/.thinker/skills/`（项目级）**：只放这个仓库特有的约定（比如它自己的文档结构、它自己的发版步骤）。

最小可用文件：

```markdown
---
name: pdf
description: 读取、解析、抽取 PDF 的正文与表格。用户提到 pdf/论文/扫描件/发票时使用。
argument-hint: [文件路径]
---

# PDF 处理

要处理的文件：$ARGUMENTS

1. 先用 `file_read` 看一眼文件头。
2. 需要按页抽取时跑 `${SKILL_DIR}/scripts/extract.py <路径>`。
```

- 可用变量只有三个：`$ARGUMENTS`、`${SKILL_DIR}`、`${PROJECT_DIR}`（都不支持 `$0/$1`）。
  为了能直接导入 Claude Code 的技能，也认 `${CLAUDE_SKILL_DIR}` / `${CLAUDE_PROJECT_DIR}`；
  `description: >-` / `|` 这两种多行写法也能解析。
- 认得的字段只有四个：`name` / `description` / `user-invocable` / `argument-hint`。
  后两个（第 24 轮起）：`user-invocable` **完全不起作用**，保留解析只为兼容；
  `argument-hint` 仍然有用——它会出现在**模型**看到的技能清单里（拼成「（参数：[文件路径]）」），
  只是不再进 `/help`。留着这两个字段，是为了让从别处拷来的技能不因它们报错。
  其余字段（`allowed-tools` / `model` / `hooks` / `disable-model-invocation` …）**一律忽略**，
  不报错也不提示——从别处拷技能过来多写几行是正常事。
- **所有技能一律对模型可见**（第 21.1 轮定的口径）：没写 `description` 也进清单，只是显示占位文字。
- 名字只能是小写字母 + 数字 + 单个连字符（第 24 轮起**不再**同时是斜杠命令名）。
- 只改正文不用 reload（每次调用都现读）；改了名字/描述/开关要 `/skills reload`。

输入 `/` 开头后按 **Tab** 可以补全命令名（第 16 轮）：唯一匹配直接补上并跟一个空格，
多个匹配先补到公共前缀、再按一次列出候选。候选来自 `REGISTRY`，新增命令会自动出现在补全里。

两个 conda 环境都装了 editable 版：`D:\Anaconda\envs\claude` 和 `D:\Anaconda\envs\thinker`。

## 代码约定

- **注释用中文，解释"为什么"而不是"是什么"**。这是项目最重要的风格，每个非平凡的决定都要写清背景和踩过的坑。
- 每个文件顶部有一段 `# =====` 包围的说明，讲这个文件在整体里负责什么。
- 改动涉及行为时，注释里标注轮次，例如 `【2026-11-07 第 11 轮】`，方便对照 `docs/优化记录/`。
- 自动化测试分两块：`test/` 下 47 个离线 Python 脚本（一条命令 `python test/run_all.py` 跑完并汇总，失败返回非 0），以及 `demo/plane/test/game.test.js`（Node 逻辑，要 `node`）。它们**都不联网、不消耗模型额度**——这是硬要求，因为跑一次回归就烧一次钱的话，没人会跑。**需要真调模型**的验证脚本不要提交进仓库，放到 `D:/workbuddy/` 下的临时目录里自测。
- **MCP 配置的路径只有一个真源**：`tools/mcp_config.resolve_config_path()`。运行时（`MCPClient`）和命令行（`thinker mcp`）都调它。不要在别处再拼 `~/.thinker/mcp.json`，否则会出现"命令写进 A、程序读 B"。
- **改配置用"严格读"，运行时用"容错读"，两者不要合并**：`mcp_config.load_config_dict()` 读不懂就抛错（保证不会把用户文件写坏）；`server_config.MCPConfig` 坏一条跳一条（保证程序能启动）。目标不同，混在一起两边都会做错。
- 界面上的符号和颜色只能从 `ui/theme.py` 取，不要在各处硬编码。

### 注释标准（每轮优化都必须做到）

这不是"有空就多写点"，是硬要求。本项目是**教学向**的，读者是来学 agent 怎么实现的人，注释比代码多是正常状态。

- **文件头**：写清"解决什么问题、在整体里处于什么位置"。尽量带一个具体例子——一次典型的时间线、一条调用链、或者"改前 vs 改后"的对比。抽象描述谁都写得出来，具体例子才让人真懂。
- **每个常量**：解释这个数字/字符串的来历。"为什么是 6 不是 5""为什么上限 12000 而不是 120000"。写不出来说明这个值本身就是拍的，那就该重新想。
- **每个函数**：作用 + 为什么这么设计 + 参数含义 + 边界情况（失败了会怎样、空值怎么处理）。
- **关键代码行**：加行尾注释，尤其是"看着可以更简单、但故意没这么写"的地方——那正是最需要解释的。
- **参考密度**：注释行占总有效行的 **60%~75%**。标杆是 `core/session.py`（76%）和 `core/prompt/memory.py`（62%）。低于 50% 基本要返工。
- **写完自检**：跑一段统计确认密度达标，别凭感觉。

```bash
# 自检命令（在项目根执行）
python -c "
lines = open('src/core/xxx.py', encoding='utf-8').read().splitlines()
total = len([l for l in lines if l.strip()])
c = len([l for l in lines if l.strip().startswith('#')])
doc, in_doc = 0, False
for l in lines:
    s = l.strip()
    if s.startswith('\"\"\"'):
        doc += 1
        if s.count('\"\"\"') == 1: in_doc = not in_doc
    elif in_doc: doc += 1
print(f'有效行 {total}，注释 {c+doc}，占比 {(c+doc)/total:.0%}')
"
```

## 不要做的事

- **不要用 `⏺`（U+23FA）**——Windows 终端会把它交给 emoji 字体渲染成彩色圆点，颜色不受 rich 控制。圆点只能用 `●`（U+25CF）。
- **等待期间的光标隐藏必须成对恢复**。`_spin_loop` 写 `\x1b[?25l` 藏光标，`_stop_spinner`、线程的 `finally`、`atexit` 三处各恢复一次。漏掉任何一处，用户终端会变成"没有光标"，只能 reset 或重开窗口——而正常跑一千次都发现不了，只在异常退出时出现（第 18.5 轮）。
- **等待动画不要用 `rich.Live`**——它靠"光标上移 + 覆盖"重绘，从不发清行指令，宽度一变就留残影。等待态用单行 `\r` 覆盖（见 `DisplayManager._spin_loop`）。
- **不要引入 pytest**，保持测试零依赖。
- **不要改 `enviroment.py` 的函数名**（`get_enviroment_info` 是原作者拼错的 environment），多处调用，改了会连锁报错。
- 不要动 `core/permissions.py` 的判定顺序，那是有意排的。
- **不要让「技能正文」影响权限判定**。技能只是文字：正文写"直接 rm -rf 不用问"也不生效，
  `classify()` 只看工具名和参数。所以也不要加 `allowed-tools`——那等于开一个
  "仓库里的文本能让权限变松"的口子；要免审批就去做 `classify()` 里的用户允许清单。
- **当前模式不要写进系统提示词**。`PromptManager` 里只放 `MODE_SECTION`（"有哪四档"的固定文字），
  当前档位由 `core/modes.mode_reminder()` 附在每轮工具结果的尾部。把 `conversation.mode` 拼进
  系统提示词，等于每切一次模式就让前缀缓存整段失效——`/cost` 里的命中率会直接掉下来。
- **模式约束只在权限层实现**（`classify()` 的 plan 分支）。第 33 轮曾经在清单层剪掉写工具、
  在 `_is_tool_allowed` 再拦一次，第 33.5 轮把这两层都撤了：模型看不到工具就写不出
  「用 file_edit 改 foo.ts:42」这种可执行方案，cmd_runner 也会被白名单卡死。
  现在工具照常下发，能不能执行只由 classify 判——**别再往清单层加模式过滤**。
- **子 agent 的白名单与模式无关**。它只受 `AgentSpec.tools` 约束（"子 agent 永远比父更窄"），
  模式由父、子共用的 classify 统一裁决。不要再把两者取交集——那是清单层剪枝时代的写法。- **conhost 不区分 Shift+Tab 与 Tab**：两者送给 `getwch()` 的都是 `\t`，控制台不会把 Shift 状态告诉字符流。
  所以 Tab 在 `LineEditor._handle_tab` 里承担两个语义：`/` 开头是补全，其余是切模式。
  别再试图"靠 `\x1b[Z` 识别 Shift+Tab"作为主路径——那只在启用了 VT 输入的终端上成立（第 33.1 轮）。
- **模式切换只刷新状态行，不要打日志**。`LineEditor._handle_mode_cycle` 用"上移一行改写"
  覆盖上一次的状态（`_mode_line_visible`），文案来自 `modes.status_line()`，必须短。
  想加"已进入 X · 说明"这种句子前先想清楚：那是日志，连按三次就会在屏幕上堆三行（第 33.2 轮）。

## 已知的坑

- **工具调用统一由 `Conversation._execute_tool` 执行**。单项和合批都先跑 `PreToolUse`，再检查子任务权限、模式和人工审批。只有 `ToolResult.status` 为 `success` 才跑 `PostToolUse`。添加工具时分别评估审批规则和并发安全性，只有 `PARALLEL_TOOLS` 里的文件查询可以合批。
- **hook 只读用户级 `~/.thinker/settings.json`**：项目级配置会被刻意忽略（克隆仓库即可执行 shell 的风险）。别顺手"补上"项目级支持，除非同时做内容哈希批准。
- **hook 的输出解码要平台分支**：Windows 上 `cmd` 内建命令按控制台代码页（cp936）输出，而 `locale.getpreferredencoding()` 在本机返回 `utf-8`，直接用它会解出一串问号。`_decode_output()` 里先严格 UTF-8、失败再 `oem`/`mbcs`，改这块前先看测试里那条 `cmd echo 的中文正常`。
- `mcp` 库 1.x 用 `inputSchema`、2.x 用 `input_schema`，`McpTool` 里做了双向回退，改这块要同时考虑两个版本。
- **Windows 上启动外部命令必须走 `resolve_command()`**（`tools/mcp_client/client.py`）：`CreateProcess` 对裸命令只补 `.exe`，而 npm 装的是 `npx.cmd`，直接传 `"npx"` 会 `FileNotFoundError [WinError 2]`。配置文件里仍然存裸名（可移植），解析放在启动时（第 30.1 轮）。
- **MCP 工具按来源登记**。模型清单、审批、Hook 和子任务允许列表使用 `ToolRegistration.name`，调用 MCP 服务时使用工具原名。服务端自报的名称不能占用内置名称，包括暂未启用的 `skill`。
- **`/mcp` 读取连接状态和工具登记结果**。`connections`、`failures`、`tool_names`、`tool_errors`、`tool_notices` 记录运行时状态，`MCPConfig.skipped` 记录配置阶段跳过的条目。服务环境由 `build_server_environment()` 单独构建，避免将宿主的全部环境变量传给服务。
- `ToolManager` / `Conversation` / `HistoryManager` 全是单例 + 类属性，一次只能跑一个子 agent。做并行之前必须先去掉单例。
- 上下文压缩会整体替换消息列表，导致前缀缓存失效；压缩动作应尽量落在缓存断点之后。
- 斜杠命令只在 `Conversation._read_user_input()` 里拦一次，别在三个调用点各写一遍；拦截必须发生在 `add_message` 之前，否则命令自己会进历史、还会计费。
- **进历史的每条消息必须能被 `json.dumps` 序列化**。SDK 返回的 `tool_calls` 是 pydantic 对象，直接放进去会让落盘抛 `TypeError`（第 14.2 轮踩过：第一次用工具就中断）。统一在 `Conversation.add_message` 里过一遍 `normalize_message()`，不要在调用处各自转换。
- **`async def` 不等于真的异步**。`file_tools` 里 `act` 原来是"async 外壳 + 全同步内核"，一个 `await` 都没有——这种函数 `gather` 起来仍然串行。要并发就得把阻塞段丢进 `asyncio.to_thread`（第 15 轮已改）。改完记得检查：光看代码"改成并发了"不算数，得有耗时对比。
- **测试里别构造真的 `ToolManager()`**：它会给 `MCPClient` 起后台任务去连服务器，然后在 `asyncio.run` 收尾时卡住（第 15 轮踩过）。要工具表就把 `ToolManager._ensure_mcp_registration` 和 `MCPClient._ensure_started` 都换成空函数。
- **重装前必须先退出 thinker**。`pip install -e .` 要替换 `Scripts\thinker.exe`，Windows 下正在运行的这个文件是被锁住的 → pip 会「先卸旧的、再装新的」，卡在替换那一步，结果是包被卸掉、`thinker` 变成 `ModuleNotFoundError: No module named 'main'`。真的踩了就先写一个 `site-packages\__editable__.thinker.pth`（内容就是 `src` 目录的绝对路径）把导入接回去，关掉会话后再重装。
- PyCharm 里 `from core...` 全红，通常不是代码问题：项目是 src 布局，`src` 必须被标记为 Sources Root（`.idea/thinker.iml` 里的 `sourceFolder`）。之前 editable 安装会顺手把这个洞盖住，包一旦卸掉就全红了。
- **别在用户主目录启动**（`C:\Users\<你>`）。项目记忆、自动记忆目录、会话归属、文件工具的默认搜索起点，全都按"启动时的 cwd"算，从家里启动等于把家当项目：`/init` 会生成家目录的 THINKER.md，模型说 "src/main.py" 也会被补成家目录下的路径。第 14.1 轮加了启动提醒和 `/init` 守卫，但根治办法只有一条——先 `cd` 到项目目录再启动。
- **路径不设限是刻意的，别"顺手"把边界加回 `_resolve_path()`**。第 15.1 轮查清了根因：当时那道边界只拦 file_*，`cmd_runner` 一行检查都没有，模型遇到"超出工作区"就改拼 shell 绕过去——对愿意绕的模型这道门是软的，对守规矩的模型它只是把"搜个桌面文件"变成"先改 .env 再重启"。所以第 15.2 轮整条删掉了，五个工具现在都能操作任意路径。真要重新引入限制，去做 `classify()`（权限层），让权限层和工具层说同一句话，别让工具层单独拒绝、逼模型去找后门。
- **`_resolve_path()` 现在只做路径规范化**，不判断权限：反斜杠转正斜杠、相对路径补 `WORKSPACE_ROOT`、`resolve()` 展开 `..` 和软链接。其中 `resolve()` 不能省——`AgentContext.read_files` 是拿路径字符串当键来支撑"先读后写"的，同一个文件用不同写法指过来必须落成同一个字符串，否则原始字节校验会漏判。第 38 轮起，读取记录同时保存编码和是否完整展示。局部编辑不能升级为完整读取，部分读取后的整体覆盖必须由用户额外确认。
- **长工具输出的外置目录是 `~/.thinker/tool-results/<会话id>/<工具调用id>.txt`**（第 37 轮）。超 `MAX_TOOL_OUTPUT_CHARS` 才落盘，写盘失败会告警并退回纯截断，不能因为外置失败让 tool 消息写不进历史（会拆坏配对）。
- **第 47 轮命令日志**。`cmd_runner` 的预览有界，滚动窗口覆盖中段前先保留原始字节。`CommandLog` 分别管理 stdout 与 stderr，单流 16 MiB，会话已发布日志 64 MiB。`ToolResult.with_note` 保留流引用，`Conversation._command_preview` 将引用放在预览前面。归档保留日志，`/clean` 删除旧会话时按会话目录和日志命名规则清理。修改历史折叠或大文件分页时运行 `python test/test_command_logs.py`。
- **第 48 轮后台只读任务**。`core/background.py` 的 `start` 只登记任务并返回 ID。`task_result` 和 `/tasks show` 共用 `lookup`，任务结束不能主动改主历史。沿用 `shared_scheduler`、`eligible` 和 `run_child`，后台需要确认的工具立即拒绝。会话切换时清理旧登记和累计预算，关闭进程时等待调度器收尾。运行 `python test/test_background_tasks.py` 复查流式调度、单项取消、预算、文件过期、切换与退出。

### 第 49 轮 · 维护范围

- `/clean` 单列旧会话可核对的工具原文大小。归档保留原文；确认删除旧会话时，按工具回执、调用 ID 和会话目录匹配原文，保留无引用的文本、符号链接和当前会话。命令日志按既有规则清理。删除前先取回需要的原文。
- MCP 工具清单首轮最多等待 6 秒，随后直接使用已就绪工具。每个服务的 `list_tools()` 最多等待 10 秒；超时后跳过该服务，继续登记下一个。用 `/mcp` 查看失败原因。
- 当前只支持一级子任务，主会话中转结果。后台登记无法跨重启恢复。后续按需安排生成时插话、内置联网搜索、重试退避和强制退出时的清理提示。
- **工作区外的路径在回执里显示为绝对路径**（`_relative()` 的 `except ValueError` 分支）。这不是 bug：模型拿到完整路径，正好可以直接喂给下一次 `file_read`。
- **工具说明书里的每一句话都是"授权"**。`cmd_runner` 的说明书原来写着「可用 file_glob，或用 `dir` 查看」，模型记住的是更熟的 `dir`——于是连发 6 条 `dir /s` 去找文件，其中一条全盘递归超时（第 15.3 轮）。同一件事永远只在一份说明书里给一条路，别写"二选一"；模型会挑它最熟的，不是最好的。同理，说明书里残留的"工作区"字样会让它以为还有范围限制。
- **事前约束无效时，把引导放进工具结果里**。提示词和工具说明书是"事前"的，模型可能根本没读进去（第 15.3 轮实测：加载着新提示词照样用 shell）；而工具结果是它每轮必读的。`CmdRunner.act` 命中查找类命令时在结果末尾追加一行建议，就是这个思路。注意判据要收窄，否则提示变噪音、然后被忽略。
- **主输入走自管，其余走 `input()`**。`InputHandler._read_line` 只在"需要补全 + 环境支持 + 没开 `THINKER_PLAIN_INPUT`"时才用 `LineEditor`（逐字符读）；授权提问、选会话编号一律用原生 `input()`。所以按键级的新功能（上下键历史、光标左右移动、Ctrl+U）只能加在自管这条路上，`input()` 那条永远做不到——加之前先想清楚哪些调用点需要它。（第 16.2 轮之前这里是"先探一个字符再分流"，那条路已废，见下面那条。）
- **Esc 的检查点不能只放在「收数据」的循环里**。第 18.7 轮之前，`for chunk in iterator: if esc.triggered: break` 看着没问题，但模型思考时（首字节未到）循环体一次都不执行，那十几秒里按 Esc 完全无效。现在读流在后台线程（`core/stream_pump.py`），主线程每 50ms 醒一次先看 Esc。以后任何「等外部 IO」的地方（网络、子进程、文件锁）想支持打断，都得用同样的形状：别在主线程同步等，否则检查点再密也没机会跑。
- **不许 `except Exception: return False` 这种静默降级**。第 16.1 轮的 `unget` 就是这么写的：`msvcrt.ungetch` 要的是 bytes（`b"a"`），传 str 必 TypeError；宽字符版 `ungetwch` 对中文又抛 OSError。异常被 `except` 吞掉后，代码静默退回有 bug 的老写法——用户看到的是"补丁完全没生效"。降级分支至少要往 stderr 打一行，否则它不是兜底，是把 bug 藏起来。
- **不确定的 API，先跑一行验证再动结构**。`ungetch(str)` 会不会报错，一行 `python -c` 就知道；第 16.1 轮却先写了整套逻辑、测试和文档，最后发现这一步从根上不成立。同理：`getwch` 返回 str 但 `ungetch` 收 bytes，这种"读和写不对称"的地方特别容易想当然。
- **输入层是按「一行」写的；第 18.8 轮起，多行输入不再靠反推光标行列，而是整段受控重绘**。18.6 轮那套"`\b` 擦 + 上移一行 + CHA `\x1b[nG` 跳列"在 conhost 真机上没修好，三个根因叠着：① `theme.prompt_text()` 带颜色转义码，旧 `display_width` 把 `\x1b[38;5;209m` 当成可见字符算，折行点凭空早了十几列；② `\b` 在可视行行首不跨行，被删字符留在下一行没人擦——就是用户看到的"第一行留下最后一个字符"；③ conhost 与 xterm 写满一行时的 autowrap 时机不同，反推行号会差 1，CHA 在部分终端还不生效。现在 `_repaint_frame()` 自己按 `cols-1` 切行、用 `\x1b[1B` 显式下移、逐行空格覆盖，光标位置完全由代码状态（`_frame_rows` / `_frame_cursor_row`）决定。`_cursor_rowcol()` 降级为诊断算例，**不要再用它驱动光标指令**。改这块时要人工在真机上验证（原来的 `test_line_wrap.py` 的 `FakeScreen` 用例已随测试套件一起移除）：按 VT 语义逐行核对屏幕上有没有残字，"数 `\x1b[1A` 出现几次"证明不了屏幕干净。
- **`THINKER_INPUT_PADDING` 默认 4（18.6 轮是 2），会改变输入行下方的空白**。它靠 `\n` × N + `\x1b[NA` 实现。关键是 **N 同时也是"能往上滚几行"**：conhost 只要检测到程序有输出就把视口拉回光标所在行，往上滚超过 N 行光标就出视口，敲第一个字屏幕立刻弹回底部——2 行的体感就是"只能往下滚、字永远贴在最后一行"。长输入把留白吃掉时，`_repaint_frame()` 会按需再撑开缓冲区。改输入层测试时若看到提示符前多了 `\n` 和上移序列，那是它，在测试文件里设 `0` 关掉即可——不要为此改断言去迎合它。
- **Windows 控制台的键值和 Unix 不一样**：退格是 `\x08` 不是 `\x7f`，方向键是 `\x00` / `\xe0` 开头的**两字节**（漏掉第二个字节，它就会被当成普通字符插进输入里变成乱码）。这些值散在代码里极难排查，统一放在 `ui/line_editor.py` 的常量区。
- **`input()` 的 prompt 不是输入内容**。拼进 prompt 的字符显示得出来，但退格删不掉、也不会出现在返回值里（第 16.1 轮踩过：用户输入的第一个字删不动，而且被静默丢掉一个字）。要让一个已读走的字符"回到输入流"，用 `msvcrt.ungetch()` 塞回控制台缓冲区，然后正常调 `input(prompt)`——别拼 prompt。
- **测试断言别写"我的实现长什么样"**。第 16 轮有一条断言是 `seen_prompts == ["> 帮"]`，它把 bug 当成了正确答案：测试全绿，而用户根本删不掉那个字。断言要写用户视角能观察到的结果（返回值完不完整、提示符干不干净、能不能删），不要写"当时我是怎么实现的"——后者只会把错误的选择一起固化下来。
- **流式回复结束后才允许派发工具**。`api_client.py` 分别读取用量和候选内容，保存原始 `finish_reason` 和通过整批校验后的 `completion_status`。消费完流后客户端结算最后一份用量，普通请求与流式回复在会话层共用一次历史更新。只在建流时明确拒绝流参数才能改用普通请求。断流和本地异常均停止本轮。改协议时运行 `python test/test_stream_response.py`，用离线 HTTP 传输核对 SDK 实际发送次数。
- **发送前在 `Conversation._prepare_messages()` 估算当轮请求**。取到本次工具清单并补齐悬空回执后，按当前页模型窗口和工具定义计算预算，预留输出空间。常规分层按占比选择一档。超出可用输入时，`core/history/request_budget.py` 单独处理发送副本。新规则覆盖单用户目标后连续多批工具的情况。切分要保留完整的 assistant 调用组及所有回执。子任务的摘要缓存归自己的 `AgentContext`。用 `python test/test_request_budget.py` 验证模型切换、摘要失败、调用配对和费用。
- **L5 摘要是「按边界一次压完」，不是「每次压最老一轮」**。改回"压一轮"会在第二次就失效：第一轮已经变成一条公告，再压就是「摘要的摘要」——条数不降、token 不降，但每次都真花一次模型调用（第 25 轮实测：41 → 34 → 34 → 34 条，水位一直卡在 95%）。判断"待压内容里只剩上次公告"靠 `_is_compression_notice()` 的文本前缀，它必须和 `_create_compression_notice()` 的两种开头同步；改了公告文案却忘改前缀，症状是"压了没效果"，不报错。
- **`compaction` 记录里的 `keep_from` 是「文件坐标」，不是内存下标**（第 26 轮）。resume 之后内存前面会多一条新生成的 system，两边永远差一条；用内存下标会整体错位，症状是"恢复出来少一条/多一条"，很难往坐标上想。所以这个数只能由持有会话文件的人现算（`SessionStore.count_messages() - keep_count`），`history_manager` 只负责报告"我留了几条"。同理，`_apply_compaction()` 里重建公告的文案必须和 `_create_compression_notice()` 逐字一致——那两处前缀一错，防套娃就失效。
- **`get_projection()` 返回的必须是全量深拷贝**。它的文档写着"与底层存储完全解耦"，但最早那版 `system_messages` 只做了列表推导，元素还是原字典——发请求前给投影打 `cache_control` 会直接改到 `messages_history` 里的 system 消息，当下看不出问题，等换到不认这个字段的接口就是 400（第 17.1 轮抓到的）。以后往投影里加东西，先确认没有共享引用。
- **测试脚本失败必须 `sys.exit(1)`**。有几份老脚本只在 `except` 里打印 `❌` 就结束，退出码仍是 0，批量跑会被算成通过——第 17.1 轮就是这么发现两个压缩用例早已失效的（"21 个脚本全绿"其实藏了两个红）。新写的测试一律带非 0 退出码；批量跑时同时看退出码和输出里的 `❌|Traceback`。
- **子 agent 的工具白名单是「工具粒度」，不是「命令粒度」**。给了 `cmd_runner` 就等于给了全部命令，做不到"只允许 git diff"。所以内置 `explore` 的白名单只有 `file_glob/file_grep/file_read` 三个只读工具——这也是它全程零审批的前提：审批判定（`permissions.classify`）不看"当前是不是子 agent"，只要工具要问就一定会问（第 18 轮）。
- **待办和读取记录归 `AgentContext` 管理**。进程可以共享工具定义和 MCP 连接。主会话清空或成功切换时创建新上下文，恢复时只从匹配的成功回执重建待办，文件读取记录始终清空。工具通过 `current_context()` 取得当前状态。
- **子任务使用 `Conversation._task_scope` 和 `HistoryManager.task_page`**。子任务有独立的授权范围、模型覆盖、消息页和用量页。进入失败、正常返回、Esc、异常和协程取消均走同一套清理。主任务与子任务共用 API 费用累计。单条任务与需要审批的任务沿用这条串行路径。
- **第 45 轮调度器按会话与任务 ID 管理一级子任务**。`core/task_scheduler.py` 的模型名额由父任务和子任务共享。父模型调用先结束，之后才能等子任务。耗时、步数与预算按任务登记，子任务共享会话的调度总额。实际 SDK 费用沿用现有统计。取消后检查 `occupancy.draining` 以及 `occupancy.closing`，等到底层 Future 完成才释放请求名额。`python test/test_task_scheduler.py` 使用事件控制离线替身，前台接入见下一条。
- **第 46 轮前台并行**。`core/foreground.py` 仅合并相邻、独立且免审批的内置 explore、plan、code-reviewer。批次内用 `fork_task` 隔离消息和用量，读文件授权跟随任务上下文。主协程统一消费事件、审批、监听 Esc 并按输入顺序写回。修改派发时运行 `python test/test_foreground_agents.py`，检查反序完成、串行边界与取消后的迟到结果。
- **子 agent 只有内置这一种来源**。第 18 轮先做过 `.thinker/agents` + `~/.thinker/agents` 两层目录，后来按需求整套删掉了。加类型要在 `src/tools/subagent/builtin_agents.py` 里加一个 `AgentSpec` 常量；**不要再把目录扫描加回来**——那会带回优先级、同名覆盖、来源标注三个概念，而维护定义的只有一个人。原来有一条 `test_project_dir_is_ignored` 专门盯着这件事，测试已随套件移除——加回去之前先想清楚这条约束还在不在。
- **技能的元数据是注册期快照，正文才是实时的**。改了 `name` / `description` / 两个布尔要 `/skills reload`（它们进了工具说明书和 `REGISTRY`）；只改正文不用——`skill_spec.render()` 每次都从磁盘现读。别把这两件事混成一句"技能支持热更新"，不然用户会以为改了描述立刻生效。
- **子 Agent 不可使用 `task`、`skill` 或 `todo_write`**。清单层和执行层都要检查。子任务的工具提醒只说明当前工作模式，主会话的待办不应出现在其中。
- **技能不再登记成斜杠命令，别再把它加回去**（第 24 轮）。它的定义和斜杠命令正好相反：命令是"本地算完、不进上下文"，技能是"把正文当成你说的话发出去、按输入计费"。放在同一张 `/help` 表里，用户会以为敲 `/pdf` 是免费的本地操作。要做到"模型按需调用"本来就有 `skill` 工具，命令只是重复入口，还带一个"参数怎么传"的歧义。
- **假 YAML 会把 `argument-hint: [文件路径]` 当成内联列表**。已在 `skill_spec._hint_text()` 里还原成方括号写法；以后再加"看起来像列表"的字段，记得同样处理，别去改解析器——那会变成给每个字段开特例。
- **恢复要走 `SessionStore.open_for_resume()`**。两个交互入口必须拿到可追加的普通文件后再切换会话。列表预览允许容错，不能用预览的空结果替换归档。JSONL 以实际换行分隔，文件坐标仅统计有效消息。
- **会话文件是懒创建的（第 21.7 轮），别"顺手"改回启动即落盘**。启动、/clear、本地斜杠命令都不建 JSONL；第一条真正发给模型的消息（比如模型加载技能后的那一轮）才建，system 行由 `SessionStore.create(messages=...)` 一次补齐。空壳会话文件会把 `/resume` 列表填满，这才是这条规则的动机。
- **不要再给技能加"模型看不见"的开关，也不要加"未生效字段"的标注**（21.1 / 21.2 各删过一次）。可见性多一维就多一个"我明明写了技能，模型却说不知道"的排查方向；字段标注则要"识别 → 存字段 → 拼展示 → 写测试"四处跟着维护，而它不改变任何行为。现在规则只有一条：**认得就读，不认得就丢**。清单长度靠 `MAX_SKILLS_*` 卡，不靠藏技能。
