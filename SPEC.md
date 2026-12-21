# project-ledger 需求基准（v0.9）

> 这是开发基准。实现和本文冲突时，先改文档，再改代码。

## 0. 一句话

把 Hermes 里的对话自动整理成“项目台账”：每个项目一页实时进展，左侧导航栏新增「项目」入口点开可查，最后打包成可分发的 Hermes 插件。

## 1. 已确认的决策

| # | 决策 | 内容 |
|---|---|---|
| 1 | 覆盖范围 | 只处理 Hermes 自己的会话（桌面 / CLI / 微信都写进 `state.db`）；不接 ChatGPT、Claude |
| 2 | 层级 | 两层：项目 → 会话；“工作 / 生活”是项目标签，不建目录 |
| 3 | 归属 | 一条会话归一个主项目；可手动改；不自动拆会话 |
| 4 | 回填 | 处理最近 7 天内有活动的会话（按最后活动时间，不是开始时间）；**不自动跑**：首次打开项目页时横幅给出会话数与预计模型调用次数，用户点「一键回填」才执行（也可点「不用了」以后不再提示） |
| 5 | 摘要节奏 | 你发第 3 条消息时首次生成；之后每 5 个来回或空闲 10 分钟刷新 |
| 6 | 项目摘要 | 会话摘要增量合并；每天校对一次去重 |
| 7 | 新建项目 | 高置信度自动建；模糊的先问你 |
| 8 | 存储 | Markdown 文件是唯一数据源，界面只负责显示 |
| 9 | 界面 | 左侧全局导航栏新增「项目」入口，点开项目页（项目树 + 项目详情）；原生导航和对话列表不动 |
| 10 | 分发 | 做成 Hermes 插件，可放 GitHub 给别人装 |
| 11 | 只做加法 | 不删改 Hermes 原生导航（新版默认界面的左侧全局导航：对话 / 智能体 / 连接 / Hermes Market / 资源库 / 例行任务 / 收件箱 / 通知 / 设置，以及对话面板；经典界面的原侧栏条目）；「项目」作为新增导航入口，点击才打开项目页，不默认打开、不占第二列 |

## 2. 数据结构

默认根目录：`~/HermesProjects/`（可配置；CLI 用 `--data-root`，插件/隔离环境可用环境变量 `PROJECT_LEDGER_DATA_ROOT` 覆盖）

```
~/HermesProjects/
├── index.json                  # 项目清单：名称、状态、最后更新时间
├── sessions.json               # 会话归属：session_id → 项目、置信度、是否手改
├── summaries/
│   └── <session_id>.json       # 单会话摘要 + 已总结到第几轮
├── <project-slug>/
│   ├── README.md               # 项目页正文，自动生成
│   └── notes.md                # 你的手写内容，插件永不覆盖
└── logs/
    └── ledger.log              # 运行记录，出错时看
```

规则：

- `state.db` **只读**（`mode=ro`），不复制对话原文、不复制附件。
- 文件夹用英文 slug（`beijing-training-housing`），中文标题写在 `README.md` 第一行。
- 重跑同一天不会产生重复记录（幂等）。
- `README.md` 是自动生成的；你的手写内容进 `notes.md`，自动生成的部分不会覆盖它。

### 数据事实（实测 2026-11-16）

以下是从 `~/.hermes/state.db` 实测到的口径，`db.py` 和后续模块以此为准。换 Hermes 版本后要重新核对。

| 项 | 实测结论 |
|---|---|
| 时间字段类型 | `started_at`、`last_activity_at` 是 **REAL 的 Unix 时间戳（秒）**。不是 ISO 文本；用 `datetime('now','-7 days')` 去比会返回 0 条 |
| 活动时间回落 | `last_activity_at` 可能为 NULL，一律取 `COALESCE(last_activity_at, started_at)` |
| 窗口语义 | 严格 `[now - N 天, now]`，上下界都要有。只设下界会把未来时间戳（时钟漂移）算进来 |
| 来源取值 | 实测有 `local`（会话）、`gui`（桌面 app）、`weixin`、`cron`、`subagent` |
| 排除规则 | `source NOT IN ('cron','subagent')`。`gui` 和 `local` 一样算用户会话 |
| 用户消息计数 | `role = 'user' AND active = 1 AND _compressed_summary = 0`。`active=0` 是被移出上下文的历史行，`_compressed_summary=1` 是压缩占位行，都不算 |
| 空会话 | 存在 0 条消息、无标题的 `gui` 会话（桌面新开未用）。列表照常显示；**进分类阶段时跳过，不建条目、不生成摘要** |
| 基线条数（2026-11-16） | 7 天窗口内 29 条会话，排除 cron/subagent 后 **21 条**用户会话，其中 2 条 0 消息空壳 |

更正：交接单曾写「约 14 个用户会话」。用同时带上界的窗口复算，交接单生成时刻（2026-11-11 14:57）窗口内共 14 条会话（local 10 + cron 4），**排除 cron 后是 10 条**——14 是含 cron 的**总数**，不是用户会话数。按今天同一口径是 21 条。

### 显示名与存储值

界面和文档显示中文，文件里存英文枚举值，改中文不影响数据：

| 显示名 | 存储值 |
|---|---|
| 现有项目 | `existing` |
| 新建项目 | `new` |
| 待归类 | `pending` |
| 短问答 | `one_off` |

## 3. 项目页模板

```markdown
# 北京培训住宿

标签：工作 · 进行中
最后更新：2026-11-10 21:40

## 最新进展
11-10：排除 C 酒店（超预算 40%、距培训点 12km 无直达），范围缩到 A、B。

## 当前阶段
比选 A、B，等 B 的协议价确认。

## 结论
- 11-09 确定培训地点，住宿要求：步行 30 分钟内、可开发票。
- 11-10 排除 C 酒店：超预算 + 通勤远。
- 11-10 A 胜在距离，B 胜在价格；待 B 协议价。

## 下一步 / 卡点
- 等 B 协议价（11-11 前）
- 确认 A 是否可免费取消

## 相关会话
- 11-10 酒店 A/B/C 初筛（session id）
```

规则：

- **最新进展放第一行**，因为这是你点开项目最想看的东西。
- 结论区**累积**，被排除的选项和理由要留，每条带日期。
- 旧结论被推翻时**标记不删除**：`原结论：选 A（11-10）→ 已推翻（11-15，A 满房）`。
- 会话摘要 150–240 字，项目摘要 200–300 字。（实测模型稳定落在 220 字左右，硬卡 200 要么多花一次重写、要么截断掉最后的待办，所以上限放到 240。）
- “相关会话”只存 session id，点开回 Hermes 读原文。
- 字段名（`## 最新进展` 等）是界面解析的锚点，不能随手改。

## 4. 分类规则

- 分类依据是**会话摘要**，不是标题关键词。
- 第 3 轮首次摘要后，用摘要和候选项目摘要比对；候选先用关键词粗筛到 3–5 个。实现口径：用项目名 + README 摘要的中英文二元组重合度排序，取前 3–5 个；没有命中时也保留最近项目，避免第一次就判成“新建”。
- 输出四个出口：现有项目 / 新建项目 / 待归类 / 短问答。稳态输出 JSON：`action=existing|new|pending|one_off`，加 `project` / `project_name` / `project_slug` / `confidence` / `reason`；`existing` 只能落在候选 slug 内，编造的 slug 降级为 `pending`。
- “短问答”：没有明确任务对象、没有后续推进的一两轮问答，不建项目，只在“短问答”分组里出现。
- 兜底：每天校对时，≤ 2 条用户消息且没有明确任务对象的会话，自动归到“短问答”；有任务迹象的留在“待归类”。任务迹象先用标题 + 用户消息的关键词表判断，不调用模型。
- 输出还带置信度和理由；置信度 ≥ 0.8 自动归位，否则进“待归类”。
- 每 5 轮复查一次；主题漂移只提示，不自动搬。实现口径：已有项目归属的会话，模型给出不同项目或短问答时记录 `drift` 日志，不修改 `sessions.json`。
- 手动归属优先，并记录为以后判断的参考。手动 `manual=true` 的会话，稳态分类一律跳过。

## 5. 触发与运行

- 每轮对话后由插件 hook（`post_llm_call`）计数；到第 3 轮生成，之后每 5 轮或空闲 10 分钟刷新。
- 触发状态不新增文件：用 `summaries/<session_id>.json` 的 `user_messages_covered` 与 `updated_at`、以及 `sessions.json` 是否已有条目判断。
- 插件入口 `__init__.py` 的 `register(ctx)` 注册 `post_llm_call`；回调只把 `session_id` 交给后台线程，后台调用 `ledger.trigger.handle_hook_payload`。**不要求用户手改 `config.yaml` 的 `hooks:` 块**；安装并启用插件后由 Hermes 自动加载。
- `hooks/project-ledger-hook.py` 与 `ledger.cli hook --detach` 保留为开发/无插件时的备用入口；两者最终都调用同一套 `trigger`。
- `ledger tick --idle-minutes 10` 负责空闲刷新；`ledger daily` 负责每日校对；插件启用（`register(ctx)`）时自动写这两个 cron 脚本到 `<HERMES_HOME>/scripts/` 并建好同名 Hermes cron 任务（`--no-agent`，不调模型；已存在就跳过）。插件卸载/禁用时删掉插件根目录的 `.active` 标记，脚本看到标记不在立即退出。
- 每天一次定时校对（默认凌晨 3 点）：去重、补更新时间、修正状态；执行第 4 节的短会话兜底规则。
- 加文件锁，防止两个触发同时跑。
- 失败只写日志，**不打断对话**；不因摘要失败影响正常聊天。
- 每次调用有 token 上限；不做全量历史回填（7 天回填见 §1 #4：用户点确认后运行，进度写 `ui-state.json`，后台线程执行摘要 → 归类 → 项目页）。

## 6. 界面行为

- **入口**：左侧全局导航栏在「收件箱」下方新增「项目」入口（分隔线之后）；点击才打开**项目页**（整页，盖在对话上，原生对话保持挂载；经典壳里是侧栏导航行 + 工作区整页）。不点击不打开，不默认占第二列。
- **项目页布局**：左列是**项目树**（默认 286px，可拖 240–360px）；右列是项目详情。项目树顶部有「新建会话」「搜索会话」，不切回「对话」页也能新建或搜索。
- **项目树**是可展开的树：项目行显示名称、会话数、状态、最后更新时间；展开后列出该项目下的会话，按时间倒序。底部固定“待归类”分组；其下是“短问答”分组，默认展开，没有条目时不显示。「项目」标题行右侧有一个按钮：有展开的项目时一键**折叠全部项目**（图标 `collapse-all`），全部折叠后变为**展开全部项目**（`expand-all`）。没有关联会话的项目，项目页显示“这个项目还没有关联会话…摘要和项目页会自动生成”的提示。
- **主题自适应**：插件样式只用随深浅色切换的原生 token（`--ui-bg-secondary`、`--ui-text-*`、`--ui-stroke-*` 等）。**不要用 `--ui-bg-input`**——它的值是固定浅色 `#fcfcfc`，深色模式下会把输入框刷成刺眼的白底，占位文字看不见（2026-12-21 实机反馈修复）。
- **点项目行** → 右列显示该项目的项目页；**点会话行**（或项目页里的“相关会话”）→ 留在项目页，右列变成该会话的**镜像对话**。
- **镜像对话（方案 A：简化对话窗）**：和「对话」页里的同一条会话是同一个 session（同一 session id、同一份 `state.db` 记录）。右列对话视图显示历史消息 + 输入框，可以直接继续发消息、看回复；无论在「项目」页还是「对话」页说，另一边看到的是同一条会话的最新内容。对话视图顶部有「← 返回项目页」和「在「对话」中打开 ↗」。阶段 3 只做：看历史、发消息、看回复（文字 + 基本排版）；工具调用卡片、审批弹窗、附件、排队等原生聊天的高级交互不做（走「对话」页）。
- 项目行右键菜单：查看最新进展 / 打开项目页 / 改归属 / 重命名 / 合并 / 结项。
- 会话行右键菜单：打开会话（→ 镜像对话）/ 查看本会话摘要 / 改归属… / 重命名… / 移出项目。
- 会话可拖到项目行、“待归类”或“短问答”分组上；放下后先弹确认框（显示“来源 → 目标”），确认后才移动。
- 移动后重算原项目和新项目的摘要，并在 toast 里保留一次“撤销”。
- 重命名只改台账里的显示名，不改 `state.db` 中 Hermes 原生列表的标题。
- “查看最新进展”：小浮层只显示最新进展、当前阶段、更新时间。
- **项目详情（右列）**：渲染 `README.md` + `notes.md`；编辑写入 `notes.md`；底部显示 README 路径。
- **首次回填横幅**：右栏顶部（项目页与未选项目时都显示，镜像对话视图不显示）。内容：最近 7 天有 N 条历史会话还没入账、预计约 M 次模型调用（摘要 / 归类 / 项目页明细），按钮「一键回填」「不用了」。运行中显示「正在回填：摘要 3/12」等进度（2 秒轮询），完成后 toast 汇总并刷新项目树；失败或超过 10 分钟没有进度更新（上次被打断）时重新显示横幅并附原因。点「不用了」写 `ui-state.json` 的 `backfill.dismissed`，以后不再提示。
- **原生保留**：新版默认壳的左侧全局导航（对话 / 智能体 / 连接 / Hermes Market / 资源库 / 例行任务 / 收件箱 / 通知 / 设置）与「对话」页（对话面板 + 对话区）完全不改；「项目」是新增的导航入口，点开才进整页。
- **视觉**：沿用当前壳的原生视觉 token 与组件（新版壳按 `mockup-v3.html` 的深/浅色与新壳排版；经典壳沿用原 28px tab 条口径）；不引入第二套视觉语言。
- 已知限制：原生「对话」列表（新版壳的智能体/对话面板）加不了自定义右键菜单，也不支持把原生会话行拖进项目；拖拽和自定义菜单只在项目页的项目树里。

## 7. 技术形态

- 统一插件包：`plugin.yaml` + `__init__.py`（`register(ctx)` 注册插件 hook）+ `dashboard/plugin_api.py` + `dashboard/manifest.json` + `desktop/plugin.js` + 捆绑 `SKILL.md`。`dashboard/manifest.json` 必须写 `"api": "plugin_api.py"`（`"tab": {"hidden": true}` 不建网页面板），否则 Dashboard 插件发现拿不到 `_api_file`，`/api/plugins/project-ledger/*` 不会挂载，`ctx.rest` 一律 404（2026-12-21 沙盒实测确认）。统一包的桌面半会被 Electron 自动复制到 `<root>/desktop-plugins/<name>/`，但带 `.hermes-package.json` 标记 ⇒ 桌面端 `defaultEnabled=false`（opt-in），需在「Capabilities ▸ Plugins」打开一次（决策存渲染进程 localStorage `hermes.desktop.pluginDecisions.v2`）。
- 界面落点用插件 SDK 的两个贡献：`sidebar.nav`（`SIDEBAR_NAV_AREA`：label「项目」、codicon、path `/project-ledger`）+ `routes`（`ROUTES_AREA`：同 path 的整页）。两壳通用：新版默认壳里是左侧全局导航栏按钮 + 整页（盖在对话上，对话保持挂载）；经典壳里是侧栏导航行 + 工作区整页。2026-12-17 隔离沙箱实测通过（新版壳：全局导航栏出现「项目」入口，点开整页）。原 `panes` + `dock: { pane: 'sessions', pos: 'center' }` 只进经典壳的「会话 / 机器人」tab 条，新版壳不显示（无此条），阶段 3 不采用。
- 项目页的镜像对话走插件 SDK 的网关通道：历史读 `host.request('session.history', { session_id })`、发给同一条会话用 `host.request('prompt.submit', { session_id, text })`、回复流用 `host.onEvent`（`message.start` / `message.delta` / `message.complete`，带 `session_id`）。不复制会话、不写 `state.db`。2026-12-21 隔离沙箱实测通过（新版壳、临时 `HERMES_HOME`、mock 模型）：`session.history` 直接传存储 id（`local-<hash>`，当前版本 runtime id 与存储 id 同一串）可读，冷/热会话都行；发消息前先 `host.request('session.resume', { session_id })`（幂等、实测约 60ms、不切换当前显示的会话），再 `prompt.submit`（返回 `status: 'queued'` + `submission_id`）；回复流事件带同一个 `session_id`：`message.start`（`turn_id`）、`message.delta`（`text` 可能为 null = 分段边界，另有 `turn_id`/`segment`/`offset`）、`message.complete`（`text` / `status`: complete / error / interrupted）；同会话还夹杂 `thinking.delta` / `session.info` / `session.usage` / `agent.step`，忽略即可。插件发出的 turn 会同步渲染在原生「对话」页（同一条 `state.db` 会话，行数随之增长）。
- 引擎写成独立 Python 包 + 命令行，阶段 1 不依赖界面就能跑。
- 安装即用：`ledger/autosetup.py` 在 `register(ctx)` 里写 `<HERMES_HOME>/scripts/ledger-tick.sh`、`ledger-daily.sh`（内容带 `.active` 标记检查），调 Hermes 的 `cron.jobs.create_job` + 调度登记建两条 `--no-agent` 任务（同名已存在就跳过）；`ctx.on_unload` 删 `.active`。7 天回填在 `ledger/backfill.py`（`plan_backfill` 只读预估、`run_backfill` 后台执行摘要→归类→项目页），进度与「是否提示过」写 `~/HermesProjects/ui-state.json` 的 `backfill` 键（`ledger store.write_ui_state` 原子写），接口 `GET/POST /backfill`、`POST /backfill/dismiss`。
- 模型调用统一走 `ledger/llm.py` 的 `complete(prompt)`：命令行和 shell hook 都是独立进程，拿不到 `ctx`，从 `config.yaml` 的 `model` 段解析 provider / `base_url` / `api_mode`，密钥取 `key_env` 指向的环境变量或 `$HERMES_HOME/.env`；插件界面里发起的调用可换成 `ctx.llm.complete()`，只改这一个文件。不内置 API key。
- `plugin.yaml` 写 `requires_hermes`，锁定最低版本（当前 Hermes v1.0.6+236，2026.9.24；阶段 3 开工时把 `requires_hermes` 调到 `>=1.0.6`）。
- 仓库名 `project-ledger`，仓库根目录就是插件根目录；MIT 许可证。
- 数据写在插件目录外，避免 `git add .` 带上私人内容。
- `state.db` 位置按 `HERMES_HOME` 环境变量解析；未设置时 macOS/Linux 用 `~/.hermes`，Windows 用 `%LOCALAPPDATA%\hermes`。**不缓存导入时的值**，每次调用重新解析。
- 跨平台状态：macOS 已验证；Linux 未验证；Windows 还需两处改动——数据目录默认值（已写，未验证）和文件锁（`fcntl` → `msvcrt`，阶段 4 实现）。不支持的环境必须显式报错，不能静默读错库。

## 8. 三个位置

| 位置 | 是什么 | 说明 |
|---|---|---|
| `~/dev/project-ledger/` | 源码 | 在这里开发、提交 |
| `~/.hermes/plugins/project-ledger/` | 安装位 | 从 dev 复制过来，Hermes 只读这里 |
| `~/HermesProjects/` | 运行数据 | 插件读写；重装插件不影响它 |

测试期用 `~/dev/project-ledger-testdata/`，避免假项目混进真实列表。

## 9. 阶段计划

| 阶段 | 产出 | 验收 | 状态 |
| --- | --- | --- | --- |
| 0 | `SPEC.md` + 目录骨架 + 首次 git 提交 | 字段和命名定稿 | 完成 |
| 0.5 | 可点击的 `mockup.html`（假数据） | 确认四件事：项目面板位置与宽度、项目页字段顺序、右键菜单项、展开层级 | 完成（经典壳版本） |
| 0.6 | 新版壳对齐：SPEC 落点更新 + mockup v3 | 确认新版壳里「项目」入口、项目页和镜像对话方案 | 完成（mockup v3：入口 + 286px 项目树 + 项目详情 + 镜像对话） |
| 1 | 引擎 CLI：`ingest --days 7 --dry-run`、`list`、`show` | 生成 5–10 个项目页；抽查 10 条分类错 ≤ 2；手改不被覆盖 | 完成（已验收；tag `v0.1`） |
| 2 | 自动触发 + 每日校对 | 在隔离 profile 中聊 3 轮出摘要，聊 8 轮会更新；重启不丢 | 完成（隔离 profile：hook 实测、项目页自动刷新、cron 调度） |
| 3 | 项目页 + 右键 + 项目树 + 镜像对话（导航入口 + 整页） | 隔离沙箱（新版默认壳）验证：导航栏有「项目」入口 → 点开整页；项目树/项目页/右键卡片 1 秒内/改 notes 同步；点会话留在项目页显示镜像对话、能发消息看回复；经典壳也可用 | 完成（已验收 2026-12-21；tag `stage3-complete`：沙盒覆盖两壳入口 + 整页、项目树、项目页、notes 保存、右键菜单全部项 + 浮卡、镜像对话读历史 + 发消息 + 流式回复、改归属 + 撤销、重命名（会话只改台账显示名）、搜索、合并、拖拽移动 + 确认框、移动后重算项目页、在「对话」中打开、新建会话；项目页打开约 81ms、右键菜单约 35ms） |
| 4 | 打包、README、自检、GitHub + 主 profile 受控上线验收 | 空白环境按 README 装一遍能跑；主 profile 备份后启用，一次性会话验收，失败可回滚 | 完成（已验收 2026-12-21；tag `v0.2`）：README 重写、Windows 文件锁、捆绑 SKILL、版本 0.2.0（后续 0.2.1 修复实机反馈）、git 历史邮箱清理；已推 `https://github.com/JRedfish/project-ledger`（public，7 个 tag 同推）；空白环境按 README 从 GitHub clone → `hermes plugins enable` → `hermes plugins validate` 通过 → 用 clone 跑沙盒 e2e 全通过；主 profile 已备份、已安装并启用；**hook 已在主 profile 真实数据上验证（2026-12-21 02:18：本会话 `local-cf4c49f…` 生成摘要 → 归类到 `project-ledger-dev`（置信度 0.97）→ `project-ledger-dev/README.md` 02:19 重写，相关会话列入本会话），只读打开 `state.db`**；重启后 gateway 02:47:04 挂载 `/api/plugins/project-ledger/`；用户在 **Hermes Market ▸ 插件** 打开 Project Ledger（桌面半）后侧栏出现「项目」入口并可打开项目页；失败回滚：`hermes plugins disable project-ledger` + 恢复备份（README 有步骤） |
| 5 | 安装即用：启用插件自动配置 cron + 首次打开项目页的「一键回填」 | 空白/临时 HERMES_HOME 启用插件后 `<HERMES_HOME>/scripts/` 两个脚本与两条 cron 任务自动出现、重复启用不重复建、脚本在插件禁用后直接退出；项目页横幅给出会话数与预计调用次数，点「一键回填」后台完成摘要→归类→项目页并刷新界面；点「不用了」不再出现；全量单测通过 | 完成（已验收 2026-12-21；tag `v0.3`）：沙盒 e2e 通过——自动建脚本与两条 cron（`no_agent=True`、`*/5 * * * *` / `0 3 * * *`）、`.active` 存在；横幅「最近 7 天有 1 条历史会话还没入账，预计约 2 次模型调用（摘要 1 次 + 归类 1 次 + 项目页每个项目 1 次）」+「一键回填」「不用了」；点「不用了」写 `ui-state.json` 后横幅消失；重置后点「一键回填」→ toast「回填完成：摘要 1 条，归类 1 条，项目页 1 个」、`ui-state` `status=done` 无错误、`probe-project/README.md` 含 MOCKPAGE、项目树刷新出现新项目；console/pageErrors 空。回归：阶段 3 沙盒 e2e 54s 全通过（选择器改为文本匹配「在「对话」中打开」以适配 0.2.2 React 岛） |

阶段 1 结束就是 v0.1，命令行可用；阶段 3 结束才是完整界面。

### 验收环境划分

- **阶段 2 / 3 的实测都在隔离 profile 完成**：使用 `project-ledger-dev` 或临时 `HERMES_HOME`，不安装到主 profile，不碰主 `state.db` 和真实 `~/HermesProjects/`。
- **主 profile 只在阶段 4 打包完成后做一次受控上线验收**：
  1. 备份 `~/HermesProjects/` 和 `~/.hermes/config.yaml`；
  2. 安装并启用插件，重启 gateway；
  3. 用一条一次性会话验证，不改 `state.db`（插件只读打开）；
  4. 失败执行 `hermes plugins disable project-ledger`；必要时移走 `~/.hermes/plugins/project-ledger/` 并恢复备份。
- 这样主 profile 只被碰一次，风险限制在台账数据和 `plugins.enabled`，不碰 Hermes 核心源码和 `state.db`。

## 10. v1 明确不做

- 全量历史回填
- 导入 ChatGPT / Claude 对话
- 自动拆分跨主题会话
- 团队共享、云同步
- 独立 App（不依赖 Hermes）
- 全文搜索、导出 PDF
- 项目页镜像对话里的工具调用卡片、审批弹窗、附件、排队（走原生「对话」页）

## 11. 采用的默认值

1. 数据根目录：`~/HermesProjects/`
2. 项目文件夹：英文 slug
3. 插件名：`project-ledger`
4. 许可证：MIT

## 12. 变更记录

- 2026-11-10：v0.1 草案。回填范围从 2 天改为 7 天；“零散”先改名“一次性问答”，后改为“短问答”；分类依据从标题关键词改为会话摘要；新增阶段 0.5 交互原型。补充会话级右键菜单、拖动改归属、移动前确认与撤销；“短问答”放在“待归类”下方，默认展开；补短会话兜底规则（≤2 条用户消息且无明确任务对象，日校对时归“短问答”）。明确只做加法：原生侧栏完整保留，项目面板改为右侧新增 pane，原型改为两列。再改为原生侧栏顶部“会话 / 机器人”右侧的新增 tab，点击展开；不再常驻第二列。按原生源码 token 对齐视觉：28px tab 条、2px 主色下划线、0.64rem/0.16em 分组标题、26px 行高、13px 标签、11px 计数、原生 codicon。项目面板顶部补“新建会话”和“搜索会话”。
- 2026-11-16：阶段 1 开工。新增 §2「数据事实（实测）」：时间戳为 REAL Unix 秒、严格闭区间窗口、来源清单含 `gui`、用户消息计数口径、空会话处理；更正交接单「约 14 条」的基准为 21 条（交接单当时实际是 10 条用户会话，14 是含 cron 的总数）。§3 会话摘要上限由 200 字放宽到 240 字（模型实测稳定落在 220 左右）。§7 模型调用改为 `ledger/llm.py` 统一入口（子进程读 `config.yaml`，插件内可换 `ctx.llm`）。
- 2026-12-09：阶段 2 开工。§4 补稳态归类实现口径：候选按项目名 + README 二元组重合度取前 3–5 个；模型输出四出口 + 置信度；已有项目归属只记 drift 不自动搬；手动归属跳过。§5 补触发状态不新增文件、shell hook `hook --detach` 不阻塞对话、`tick` / `daily` 两个定时命令。
- 2026-12-09：修正阶段 2 接入方式。触发改由插件 `__init__.py` 的 `register(ctx)` 注册 `post_llm_call` hook，随 `hermes plugins install/enable` 自动加载；不再要求用户手改 `config.yaml` 的 `hooks:` 块。`hooks/project-ledger-hook.py` 降级为开发/无插件备用入口。
- 2026-12-17：v0.2 阶段计划调整。阶段 2 核心已在隔离 profile 实测通过；主 profile 验收后移到阶段 4 打包后的受控上线验收；§9 增加状态列和「验收环境划分」；补齐阶段 2 剩余项（`tick` / `daily` 调度、项目页自动刷新）；新增 §13「版本管理」。
- 2026-12-17：阶段 2 项目页自动刷新接入 `trigger`：摘要刷新或归类变化后重算目标项目 `README.md`，不覆盖 `notes.md`，失败只写日志。145 个测试通过；阶段 2 剩余 `tick` / `daily` 调度。
- 2026-12-17：阶段 2 收尾。在测试 profile 用 Hermes 官方 cron（`--no-agent --script`）创建两个任务：`project-ledger tick`（`*/5 * * * *`，`ledger tick --idle-minutes 10 --quiet`）与 `project-ledger daily`（`0 3 * * *`，`ledger daily --quiet`）；`tick` 自动触发成功、`daily` 手动触发成功。阶段 2 在隔离 profile 完成；主 profile 仍未安装。
- 2026-12-17：阶段 3 前置验证通过。最小插件 `ledger-probe`（`desktop/plugin.js` 形态）在隔离沙箱（Playwright 启开发版 Electron、临时 `HERMES_HOME`、独立 user-data、mock 模型后端、经典 shell）加载后，原生侧栏 tab 条由「会话 | 机器人」变为「会话 | 机器人 | 项目」，点击「项目」可显示插件面板，无加载报错。阶段 3 按原方案（新增 tab）实现。
- 2026-12-17：界面落点对齐新版默认壳（方案 A）。Hermes 自 2026-11-30 起默认界面为 portal 新版壳（当前 v1.0.6+236），原经典壳的「会话 / 机器人」tab 条不再是默认界面。隔离沙箱实测：`panes` + `dock: { pane: 'sessions', pos: 'center' }` 在新版壳不显示；`sidebar.nav` + `routes` 在新版壳可用（左侧全局导航栏出现「项目」入口，点开整页）。据此更新 §0、§1 #9/#11、§7、§9（新增阶段 0.6）；§6 界面行为待 mockup v3 确认后重写。本条取代上一条「阶段 3 按原方案（新增 tab）实现」的结论。
- 2026-12-17：v0.4 mockup v3 确认，重写 §6 并新增镜像对话（方案 A：简化对话窗）。确认点：①「项目」入口在左侧全局导航「收件箱」下方；②项目页 = 左 286px 项目树 + 右项目详情；③项目树顶部保留「新建会话」「搜索会话」；④点会话不再跳回「对话」页，留在项目页右栏显示该会话的对话，和「对话」页是同一条会话、互为镜像。阶段 3 只做简化对话窗（看历史、发消息、看回复）；工具卡片/审批/附件/排队列入 §10 不做。§7 补镜像对话的 SDK 通道；§9 把阶段 0.6 标完成、阶段 3 产出与验收补上镜像对话。
- 2026-12-21：阶段 3 镜像对话通道前置验证通过（隔离沙箱，新版默认壳，临时 `HERMES_HOME` + mock 模型 + 探针插件）。实测：①存储 id = runtime id（`local-<hash>`），`session.history` 直接传存储 id 可读（冷/热会话都返回 `messages`，每条带 `role`/`text`/`row_id`/`timestamp`）；②`session.resume` 传存储 id 返回快照（`session_id` 同串、含 `messages`），幂等且不改变当前显示的会话；③`prompt.submit` 返回 `status: 'queued'`，`message.start` → `message.delta` → `message.complete` 事件均带同一 `session_id`；④插件发的 turn 同步出现在原生「对话」页，`state.db` 同一会话行数从 4 增至 6。阶段 3 按此写 UI。`plugin.yaml` 的 `requires_hermes` 同步调到 `>=1.0.6`。
- 2026-12-21：阶段 3 代码落地（`dashboard/plugin_api.py` + `dashboard/manifest.json` + `ledger/ui.py`（界面聚合与手动操作，无 FastAPI 依赖）+ `desktop/plugin.js`；`store.SessionEntry` 增 `display_name` 字段支持台账内重命名）。沙盒 e2e 结果（隔离 `HERMES_HOME` + 临时 `PROJECT_LEDGER_DATA_ROOT` + mock 模型，新版壳为主、经典壳验证入口）：导航栏「项目」→ 整页；项目树（项目/待归类/短问答/会话行/计数/状态点/时间）渲染；项目页 README 渲染、notes 编辑保存写入 `notes.md`；项目行右键菜单 +「查看最新进展」浮卡；点会话留在项目页显示镜像对话（历史 + 发消息 + `MOCKREPLY-2` 流式回复，`state.db` 同步落行）；会话右键「改归属…」→ 待归类写 `manual=true` + toast「撤销」还原到原项目；经典壳侧栏出现「项目」行并打开同一整页。发现：Dashboard 插件 API 挂载依赖 `dashboard/manifest.json` 的 `api` 字段（缺它 `ctx.rest` 404）；统一包桌面半默认 opt-in，需在 Capabilities ▸ Plugins 开启。改归属/移出/合并后由 `plugin_api` 起后台线程调用 `ledger.ui.recompute_projects` → `trigger.refresh_project_page`（页面不过期自动跳过；单测覆盖调用，沙盒未验证生成结果）。未覆盖测试：拖拽移动、重命名、合并、搜索、新建会话、在「对话」中打开。
- 2026-12-21：阶段 3 补测通过并验收（tag `stage3-complete`）。沙盒 e2e 追加：会话重命名（`sessions.json display_name` 变、「state.db」`title` 仍空）；搜索「酒店比选」命中 1 条；项目重命名写回 `index.json`；项目右键「改归属…」→ 生活（新接口 `POST /project/{slug}/tags`，仅 work/life，项目菜单与 §6 对齐）；合并（源项目 `status=done`）；原生拖拽会话到项目行 → 确认框「培训住宿 → 水库 GIS 选型（改）」→ `manual=true`、`project=reservoir-gis`；`config.yaml` model 段补 `api_mode: chat_completions` + `key_env` 后，mock 返回项目页 JSON，后台重算真的生成 `reservoir-gis/README.md`（含 `MOCKPAGE` 最新进展/当前阶段/结论/下一步/相关会话）；「在「对话」中打开」跳到 `#/<sessionId>` 并显示该会话消息；「新建会话」回到 `#/` 新草稿；经典壳入口 + 整页。修复：`open-chat-page` 调完 `host.openSession` 后多余的 `host.navigate('/')` 会把页面打回新对话草稿，已删（openSession 自己切路由）。耗时实测：点项目行 → 项目页约 81ms，右键 → 菜单约 35ms（验收线 1 秒内）。单测 157 个通过。
- 2026-12-21：阶段 4 开工。发布前清理 git 历史：13 个早期提交的作者/提交者邮箱由 QQ 邮箱统一改为 `216256038+JRedfish@users.noreply.github.com`（`git filter-branch --env-filter` + `--tag-name-filter cat`，所有 tag 随之重写；清理 `refs/original` 后 `git gc`）。核对 `git log --all --format='%ae %ce' | sort -u` 只剩 noreply。SPEC §13 的 tag 哈希同步更新。产品版本升 `0.2.0`（`plugin.yaml`、`dashboard/manifest.json`、`ledger/__version__`）。Windows 文件锁补 `msvcrt` 分支（与 `fcntl` 二选一，超时仍抛 `LockBusy`，假模块单测覆盖）。捆绑 `skills/project-ledger/SKILL.md` 写成可用版（命令、规矩）。README 重写：安装（含桌面半 opt-in 开关）、cron、CLI、模型配置要求、数据布局、禁用/回滚、自检。
- 2026-12-21：阶段 4 推进。自检：`python3 -m unittest discover -s tests` 159 个通过；`hermes plugins validate .` ok；`node --check desktop/plugin.js` ok；`git grep` 密钥扫描仅命中 README 自身清单行，个人路径/客户名扫描无命中，`HermesProjects` 不在跟踪列表。推 GitHub：`gh repo create JRedfish/project-ledger --public --source=. --remote=origin --push`，`git push origin --tags`，仓库 `https://github.com/JRedfish/project-ledger`（默认分支 main，7 个 tag）。空白环境验收：临时目录 `git clone` 仓库 → `HERMES_HOME=<tmp> hermes plugins enable project-ledger` 成功 → `ledger.cli --version` 0.2.0、无 state.db 时给出可读报错 → `hermes plugins validate` ok → 用 GitHub clone 作为 `PROJECT_LEDGER_PLUGIN_SRC` 重跑沙盒 e2e 全通过（54s）。清理：杀掉 21 个沙盒遗留孤儿网关/osascript 进程（只留主网关 31290）。主 profile 受控上线：备份 `~/.hermes/config.yaml.bak-20261221`、`~/HermesProjects.backup-20261221.tar.gz`（416M→348M）；rsync 安装 `~/.hermes/plugins/project-ledger`（0.2.0）；`hermes plugins enable project-ledger` 成功并提示 hooks 已在运行中的网关热加载；发现 `~/.hermes/desktop-plugins/project-ledger` 仍指向上阶段 dev profile 的旧 0.1.0 桩（222 字节），把 dev profile 的旧插件副本改名 `.old-20261221` 后用 hermes python 调 reconcile 因 ruamel 缺失失败，遂手工重写 `plugin.js`（61161 字节）与 `.hermes-package.json`（source=~/.hermes/plugins/project-ledger/desktop，version 0.2.0）。待用户：重启 Hermes（让 gateway API 挂载 + 桌面半生效）→ 设置 ▸ 能力 ▸ 插件 打开 Project Ledger → 发一条一次性会话验收；未在受控上线里跑主 profile 的 cron（tick/daily）与 7 天回填，避免未经确认就批量调模型。
- 2026-12-21：主 profile hook 实测通过（未重启网关即生效，因为 `hermes plugins enable` 会热加载 hooks）。上一轮回复结束后 hook 处理了本会话 `local-cf4c49f2fd14a097176c7889deeb3fde509e1ae3e000536ea30dc9777153ca07`：`summaries/<sid>.json` 生成（覆盖 4 条用户消息）、`sessions.json` 写入 `bucket=project, project=project-ledger-dev, confidence=0.97, manual=false`、`project-ledger-dev/README.md` 于 02:19:07 重写（最新进展/当前阶段/结论/下一步 来自模型，相关会话列出本会话）；`state.db` 只读未改。gateway `31290` 仍在运行（未重启），插件 API 路由挂载与桌面半开关待重启后在 UI 复核。
- 2026-12-21：主 profile 重启后验收完成：gateway 新进程 26205，02:47:04 日志出现 `Mounted plugin API routes: /api/plugins/project-ledger/`；清掉改名后残留的旧桌面半副本（`~/.hermes/desktop-plugins/project-ledger.old-20261221` 与 dev profile 里的 `.old-20261221`）；用户在 Hermes Market ▸ 插件打开 Project Ledger 后侧栏出现「项目」入口，阶段 4 收尾。另修正入口说明：桌面半开关在 **Hermes Market ▸ 插件**（设置 ▸ 插件 只列有设置页的插件；那页底部「管理插件」也能跳到同一页）。
- 2026-12-21：用户实机反馈（Obsidian 待优化点）修复，版本 0.2.1：①深色模式下「搜索会话」框和「我的备注」输入框是白底、占位字看不清——根因是插件 CSS 用了 `--ui-bg-input`（固定 `#fcfcfc`，不随主题变），改用 `--ui-bg-secondary` 并加统一 `::placeholder` 颜色；②项目页「0 条会话」时不显示摘要——查因：`debate-ai-transformation` 在 `sessions.json` 里没有任何归属会话，关联会话「准备AI转型辩论赛反方六辩」（`local-4331f822…`，11-26 活跃）早于 7 天窗口从没入账，不是显示 bug；用 `summarize --session` + `assign` + `pages --project` 补录，并在项目页把空态文案改成“还没有关联会话…把会话拖进来/改归属后自动生成”；③项目树「项目」标题行右侧加一键折叠/展开全部项目按钮（`collapse-all`/`expand-all`）。沙盒 e2e 增断言：折叠全部 3→2→3 行；搜索框背景为半透明主题色（非纯白）；回归全通过。
- 2026-12-21：镜像对话正文改用原生 Markdown 渲染（用户反馈：项目页镜像对话里表格显示成原始竖线文本），版本 0.2.2：助手消息正文改由 SDK 的 `MessageTextContent` 渲染（与「对话」页同一渲染器），表格/标题层级/有序无序列表/引用/代码块正常；实现上加 React 岛 `MirrorChatView`（订阅 nanostores `chatVmAtom`，`mountLedger` 的 `publishChat()` 每次 render 推送视图模型，覆盖在右栏上层、`left` 跟随树宽），消息区滚动、输入框（IME 安全 Enter 发送）、发送失败回填草稿都在 React 侧；头部/气泡/输入框样式和 `← 返回项目页` / `在「对话」中打开 ↗` 不变；正文容器加 `data-slot="aui_assistant-message-content"` 让原生 `aui-md` 排版规则生效（`.pl-msg-body.pl-msg-md` 用更高优先级保住气泡内边距）。沙盒 e2e（`~/dev/project-ledger-testdata/mirror-md-e2e-20261221`）实测：插入一条含表格/列表/代码块的助手消息 → 镜像对话出现 `.aui-md table`（表头 时间/动作/一句话任务，无 `|---` 残留）、`pre`、`li` 2 项，发送 `U2-MIRROR` → 收到 `MOCKREPLY-2` 且 `state.db` 落行，返回项目页 React 岛卸载、项目页恢复；console/pageErrors 为空。工具调用卡片/审批/状态栏仍不做（走「对话」页）。
- 2026-12-21：阶段 4 收尾发布（文档版本 v0.8，标题同步）。统一产品版本 0.2.2：`ledger/__init__.py` 与 `dashboard/manifest.json` 从 0.2.1 对齐到 0.2.2（此前 0.2.2 只改了 `plugin.yaml`）。自检：159 个单测通过、`node --check desktop/plugin.js` 通过、`hermes plugins validate .` 通过。打里程碑 tag `v0.2`（阶段 4 验收完成、发布版本 0.2.2），推送 `main` 与 `v0.2` 到 GitHub；主 profile 插件目录同步这两处版本文件。主 profile 的 `tick` / `daily` cron 与 7 天回填仍待单独确认，不在本次发布内。
- 2026-12-21：阶段 5 开工（安装即用，用户选定方案 A：自动建 cron + 回填要用户点确认）。决定：①插件 `register(ctx)` 自动写 `<HERMES_HOME>/scripts/ledger-tick.sh`、`ledger-daily.sh`（脚本先检查插件根 `.active` 标记）并用 `cron.jobs.create_job(no_agent=True, script=…)` + 调度登记建 `project-ledger tick` / `project-ledger daily`（同名跳过；`cron.plugin_api.ensure_named_job` 不接受 script，所以走 `cron.scheduler.create_job_with_scheduler_registration`，失败只记日志）；`ctx.on_unload` 删 `.active`，禁用后脚本直接退出；空 profile 不自动回填。②`ledger/backfill.py`：`plan_backfill` 只读预估（摘要 / 归类 / 项目页调用次数；无项目时归类=1 次聚类，有项目时按未入账会话数逐条稳态归类）、`run_backfill` 后台线程执行摘要→归类（无项目走 `classify.cluster` + `apply_to_store`，有项目走 `classify.classify_session`）→`trigger.refresh_project_page`，每步写 `ui-state.json` 的 `backfill`（`status/phase/done/total/errors…`，10 分钟无更新视为 interrupted）。③接口 `GET /backfill`（plan + state + show + running）、`POST /backfill`（单飞，后台线程）、`POST /backfill/dismiss`；④界面右栏顶部横幅：提示会话数/预计调用数，「一键回填」「不用了」，运行中 2 秒轮询进度，完成后 toast + 刷新项目树与当前项目页；镜像对话视图不显示。⑤`store.Store` 增 `ui-state.json` 读写（原子写、坏文件当空）。版本升 0.3.0；README 安装段改为「装完即用」，手动 cron 步骤降级为 fallback。
- 2026-12-21：阶段 5 自检：`python3 -m unittest discover -s tests` 180 个通过（新增 `test_autosetup.py`、`test_backfill.py`、`test_store.UiStateTest`、`test_plugin` 的 autosetup / on_unload 用例）；`node --check desktop/plugin.js` 通过。临时 HERMES_HOME 用 Hermes 自己的 bootstrap 环境跑 `autosetup.setup()`：两个脚本写入、两条 cron 任务建成（`no_agent=True`、`deliver=local`、`script=ledger-tick.sh/ledger-daily.sh`、表达式正确），第二次调用 skipped 不重复；生成的 `ledger-tick.sh` 在 `.active` 存在时运行退出 0、删掉标记后直接退出且不写任何日志（禁用后不再调模型）。
- 2026-12-21：阶段 5 验收（tag `v0.3`）。沙盒 e2e（`~/dev/project-ledger-testdata/backfill-e2e-20261221`，隔离 `HERMES_HOME` + mock 模型，46.9s）：①gateway 加载插件后 `scripts/ledger-daily.sh|ledger-tick.sh`、`cron/jobs.json` 两条任务（`no_agent=True`、schedule 正确）、插件根 `.active` 均自动出现；②打开「项目」页横幅文案「最近 7 天有 1 条历史会话还没入账，预计约 2 次模型调用（摘要 1 次 + 归类 1 次 + 项目页每个项目 1 次）」；③点「不用了」→ 横幅消失、`ui-state.json` `backfill.dismissed=true`；④删除 ui-state 重载后横幅重现，点「一键回填」→ toast「回填完成：摘要 1 条，归类 1 条，项目页 1 个」、`ui-state.backfill.status=done`（`summary_done=1 classified=1 pages=1 errors=[]`）、`probe-project/README.md` 生成含 MOCKPAGE、项目树出现「探针项目」；console/pageErrors 为空。回归：阶段 3 沙盒 e2e 修正 React 岛按钮选择器（`[data-act="open-chat-page"]` → 文本「在「对话」中打开」）后 54s 全通过。

## 13. 版本管理

- 文档版本：`v0.9`（2026-12-21）。产品版本：阶段 1 为 `v0.1`；阶段 3 完整界面后再定 `v0.2` / `v1.0`（当前 `v0.3.0`）。
- 需求或阶段计划变化：先改 `SPEC.md` → 在 §12 记录日期、变更和原因 → 再改代码；文档与实现分开提交，提交信息标明阶段。
- 本地里程碑 tag（2026-12-21 重写提交邮箱后哈希已变，以下为新哈希）：
  - `v0.1` → 阶段 1 引擎验收（`32a5f6a`）
  - `stage2-isolated-verified` → 阶段 2 核心隔离实测（`0ab4db5`）
  - `stage2-complete` → 阶段 2 隔离完成（触发、项目页自动刷新、cron 调度；`2db54b5`）
  - `stage3-complete` → 阶段 3 界面沙盒验收（项目树 / 项目页 / 镜像对话 / 全部交互；`67569c5`）
  - `mockup-v3` → mockup v3 确认（`4454fcd`）
  - `v0.2` → 阶段 4 验收完成、主 profile 受控上线，发布版本 0.2.2（`bfa9a99`）
  - `v0.3` → 阶段 5 安装即用（自动 cron + 首次打开一键回填），发布版本 0.3.0（`766e2a7`）
- 开发期实测只在隔离 profile / 测试 `HERMES_HOME` 做；主 profile 只在阶段 4 受控上线验收中碰一次。
