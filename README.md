# Project Ledger

**把同一个项目的 Hermes 对话，自动整理成一页进展。**

下次打开项目，先看上次定了什么、还差哪一步，再点回原会话接着聊。

[看一个例子](#从三次对话到一页进展) · [安装插件](#快速开始) · [命令行](#命令行) · [数据与隐私](#数据与隐私) · [MIT](LICENSE)

![Project Ledger 项目页示意](docs/project-page.png)

<sub>基于仓库内的 [桌面原型](mockup-v3.html) 制作的示意图，使用虚构的培训住宿案例。</sub>

## 从三次对话到一页进展

你在三个会话里分别查了交通、确认了培训要求、比较了三家酒店。第二天，B 酒店发来新报价，你还记得当初为什么排除 C 酒店吗？打开「项目 → 北京培训住宿」，就能看到这样的摘要。

| 项目页字段 | 示例内容 |
| --- | --- |
| 最新进展 | 已排除 C 酒店，剩下 A、B 两家。 |
| 当前阶段 | 等 B 酒店确认协议价。 |
| 结论 | 必须能开发票，步行到培训点不超过 30 分钟。A 步行只要 8 分钟，C 超预算且交通不便。 |
| 下一步 / 卡点 | 核对 B 的报价，确认 A 能否免费取消。 |
| 相关会话 | 酒店 A/B/C 初筛 · 培训通知与住宿要求 · 交通方案对比 |

点击「酒店 A/B/C 初筛」，就能在项目页里接着问「B 的协议价是 680 元，现在选哪家？」这里和 Hermes「对话」页打开的是同一个会话，历史和新回复都能在两处查看。

## 快速开始

[**v0.3.0**](plugin.yaml) 支持 Hermes Agent 1.0.6+ 和 Python 3.9+，引擎只用 Python 标准库。桌面端已在 macOS、Hermes 1.0.6+236 验证。Linux 和 Windows 尚未验证。只使用 [命令行](#命令行) 时无需安装桌面端。

> [!IMPORTANT]
> 启用后，插件会自动把符合条件的会话内容发给你配置的模型做摘要和归类，可能产生费用。请先确认服务商和数据使用范围。首次批量处理历史会话需要你单独确认。

### 1. 检查模型配置

在 `~/.hermes/config.yaml` 的 `model:` 下核对以下字段。每个字段缩进两个空格。使用自定义 `HERMES_HOME` 时，请把下文的 `~/.hermes` 换成对应目录。

| 字段 | 填写内容 |
| --- | --- |
| `default`、`provider` | 模型名和服务商名称 |
| `base_url` | API 根地址，插件会在末尾拼接 `/chat/completions` |
| `api_mode` | 当前仅支持 `chat_completions` |
| `key_env` | 保存密钥的环境变量名，插件先读进程环境，再读 `~/.hermes/.env` |

### 2. 安装并启用

```bash
git clone https://github.com/JRedfish/project-ledger.git ~/.hermes/plugins/project-ledger
hermes plugins enable project-ledger
```

重启 Hermes Desktop。独立运行网关时，可执行 `hermes gateway restart`。然后在 **Hermes Market → 插件** 中打开 **Project Ledger** 的桌面开关。也可以从 **设置 → 插件 → 管理插件** 进入。启用后，「收件箱」下方会出现「项目」。

### 3. 打开第一个项目

- **已有会话**：如果最近 7 天有待处理的会话，页面会显示数量和预计模型调用次数。选「一键回填」开始整理，或选「不用了」关闭提示。首次整理时项目数未知，每个项目页还需单独生成。
- **从新对话开始**：围绕同一件事与 Hermes 交流，发出第 3 条用户消息并收到回复后，插件会在后台生成首份摘要。回到「项目」，查看新项目或「待归类」。
- **想修正归属**：把会话拖到正确的项目，确认后可撤销。手动指定的归属不会被后续自动分类覆盖。

## 项目页如何更新

**每条会话最多归入一个项目。** 插件会参考对话摘要和候选项目内容。模型给出的项目归属置信度低于 0.8 时，会话先留在「待归类」。零散的短问题可单独放进「短问答」，不用为每个问题建项目。

**自动进展和个人备注分开保存。** 每新增 5 条用户消息，插件会刷新摘要。已有摘要的会话如果还有未整理的消息，空闲 10 分钟后也会在定时检查时补上。项目页会随之更新。想长期保留的预算、联系人或个人判断，请写进「我的备注」，自动生成项目页时不会覆盖它。

## 数据与隐私

插件只读访问 Hermes 的 `state.db`，保留原生会话列表。生成摘要时会向配置的模型发送用户和助手的消息内容，归类和生成项目页时也会发送摘要等项目信息。使用远程服务时，这些内容会离开本机。重要决定请点回原会话核实。

默认数据目录是 `~/HermesProjects/`，可通过环境变量 `PROJECT_LEDGER_DATA_ROOT` 修改。备份时请保存整个目录。

```text
~/HermesProjects/
├── index.json             项目名称、状态和标签
├── sessions.json          会话归属和手动标记
├── summaries/<sid>.json   每条会话的摘要
├── <slug>/README.md       自动更新的项目页，手动修改会被覆盖
├── <slug>/notes.md        手写备注
├── ui-state.json          回填进度等界面状态
└── logs/ledger.log        运行与错误日志
```

## 命令行

在插件目录运行。下面三条预览命令都不会调用模型。

```bash
cd ~/.hermes/plugins/project-ledger
python3 -m ledger.cli ingest --days 7 --dry-run
python3 -m ledger.cli summarize --plan
python3 -m ledger.cli pages --plan
```

首次用命令行批量整理时，可以依次生成摘要、审核归类提案、应用提案、生成项目页。**`classify --plan` 会调用模型**，但不会直接更改归属。`--save` 将提案保存到本地，`--apply` 使用已保存的结果，无需再次请求模型。

```bash
python3 -m ledger.cli summarize
python3 -m ledger.cli classify --plan --save ~/ledger-plan.json
# 检查 ~/ledger-plan.json，确认归类后再执行以下两条
python3 -m ledger.cli classify --apply ~/ledger-plan.json
python3 -m ledger.cli pages
```

只处理一条会话时，可用 `summarize --session SESSION_ID`。手动调整归属用 `assign SESSION_ID SLUG`，再用 `pages --project SLUG` 更新对应项目页。以上子命令均需加前缀 `python3 -m ledger.cli`，将 `SESSION_ID` 和 `SLUG` 换成完整会话 ID 和项目目录名。

## 维护与停用

<details>
<summary>定时任务如何运行？自动创建失败怎么办？</summary>

v0.3 启用时会在 `~/.hermes/scripts/` 生成两个脚本，只补建缺少的任务。每 5 分钟检查空闲会话，每天 03:00 校对元数据和短会话。创建任务本身不调用模型，空闲检查发现待更新内容时会调用模型。

用 `hermes cron list --all` 核对任务。若脚本已生成但缺少任务，执行对应的那条命令。

```bash
hermes cron create '*/5 * * * *' --name 'project-ledger tick' --deliver local --no-agent --script ledger-tick.sh
hermes cron create '0 3 * * *' --name 'project-ledger daily' --deliver local --no-agent --script ledger-daily.sh
```

也可从插件目录手动执行检查和校对。

```bash
python3 -m ledger.cli tick --idle-minutes 10 --quiet
python3 -m ledger.cli daily --quiet
```

</details>

<details>
<summary>如何停用或卸载？</summary>

```bash
hermes plugins disable project-ledger
hermes cron list --all
```

插件停用时会移除插件目录下的 `.active` 标记，自动生成的脚本找不到标记就直接退出。若要彻底卸载，用 `hermes cron remove JOB_ID` 分别移除上面的两项任务，再移走 `~/.hermes/plugins/project-ledger` 和两个定时脚本。数据目录独立保存，重装后仍可使用。

</details>

## 开发与验证

在仓库根目录运行以下检查。后两条分别需要 Hermes CLI 和 Node.js。

```bash
python3 -m unittest discover -s tests
hermes plugins validate .
node --check desktop/plugin.js
```

[设计与验收记录](SPEC.md) 的第 9 节记录了隔离环境下的桌面交互、拖动归类、镜像对话、定时任务和首次回填验证。核心实现见 [更新触发](ledger/trigger.py)、[项目归类](ledger/classify.py)、[历史回填](ledger/backfill.py) 和 [桌面插件](desktop/plugin.js)。

[MIT License](LICENSE)
