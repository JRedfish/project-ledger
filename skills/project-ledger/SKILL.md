---
name: project-ledger
description: "Use when filing a session into a project or updating a project summary."
---

# Project Ledger

把 Hermes 会话整理成「项目台账」：每个项目一页 `README.md`（最新进展 / 当前阶段 / 结论 / 下一步 / 相关会话），用户手写备注在 `notes.md`（自动流程永不覆盖）。数据目录默认 `~/HermesProjects/`，可用环境变量 `PROJECT_LEDGER_DATA_ROOT` 指到别处。

## 什么时候用

- 用户问「项目进展 / 有哪些项目 / 某个项目到哪个阶段了」→ 先读 `~/HermesProjects/index.json`，再读对应项目的 `README.md`、`notes.md`，按页面内容回答；没有的项目就说没有，不要编。
- 用户说「把这个会话归到 XX 项目 / 改归属 / 新建项目」→ 用 `python3 -m ledger.cli assign <session_id> <slug>`（会写 `manual=true`，自动分类以后不再覆盖）；如果项目还不存在，先用 `pages`/`classify` 建，或手改 `index.json`。
- 用户要重建/刷新台账 → 按下面命令跑。`--dry-run` / `--plan` 一律只读，不会调模型、不写盘。

## 命令（在插件目录里跑，例如 `~/.hermes/plugins/project-ledger`）

```bash
python3 -m ledger.cli ingest --days 7 --dry-run      # 只读：列出最近 7 天会话，不写盘、不调模型
python3 -m ledger.cli summarize --session <id>       # 生成/更新单条会话摘要
python3 -m ledger.cli classify --plan                # 只读：看归类提案
python3 -m ledger.cli classify                       # 写入归类，必要时自动建项目
python3 -m ledger.cli pages [--project <slug>]       # 按会话摘要生成/刷新项目页 README.md
python3 -m ledger.cli assign <session_id> <slug>     # 手动改归属（manual=true）
python3 -m ledger.cli tick --idle-minutes 10 --quiet # 空闲会话刷新（供 cron 调）
python3 -m ledger.cli daily --quiet                  # 每日校对（供 cron 调）
```

## 规矩

- 插件的 `tick` / `daily` 定时任务、`<HERMES_HOME>/scripts/ledger-tick.sh` / `ledger-daily.sh` 在启用插件时自动建好，不用手配；禁用插件会删 `.active` 标记，脚本随即直接退出。最近 7 天旧会话的回填在「项目」页顶部横幅点「一键回填」（先在界面里看预计调用次数，别静默跑）。
- **不要改 `notes.md`**：那是用户手写的；只有用户明确要求时才改它。
- 用户手动归属过的会话（`sessions.json` 里 `manual: true`）不要覆盖；自动分类要跳过。
- 模型调用统一走 `config.yaml` 的 `model` 段（需要 `default` / `provider` / `base_url` / `api_mode: chat_completions` / `key_env`，密钥在环境变量或 `$HERMES_HOME/.env`）；不内置 API key。
- 运行数据写在插件目录外（默认 `~/HermesProjects/`）；测试用 `PROJECT_LEDGER_DATA_ROOT` 指到临时目录，别把假项目混进真实列表。
- `state.db` 只读打开（`mode=ro`），不改 Hermes 原生会话。
