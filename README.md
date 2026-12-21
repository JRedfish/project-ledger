# project-ledger

Turn Hermes conversations into project pages with living summaries.

Status: **v0.3** — release 0.2.2 accepted; adds install-time auto setup (cron jobs + backfill banner). The agreed baseline is in [`SPEC.md`](SPEC.md).

## What it does

- Files each Hermes session into a project, using the session summary (manual assignments are never overwritten).
- Keeps one `README.md` per project: latest progress, current stage, decisions, next steps, related sessions. Your own notes go in `notes.md` and are never touched by the automation.
- Adds a **项目** entry to the Hermes desktop sidebar. It opens a full project page: project tree (projects / unfiled / short Q&A), project detail (README + editable notes), and a **mirrored chat** — the same session as in 「对话」, you can read history, send a message and watch the reply stream in, without leaving the page.
- Leaves the native session list and chat page untouched; `state.db` is only ever opened read-only.

## Requirements

- Hermes Agent **v1.0.6+** with the desktop app (tested on v1.0.6+236, macOS). Plugin API is optional — the desktop page uses it, the engine CLI works without it.
- Python 3.9+ (engine uses the standard library only).
- Platforms: macOS verified. Linux not verified. Windows data dir + file lock are implemented (`msvcrt`), not verified.

## Install

1. Put the plugin package in your Hermes plugins directory (the repo root **is** the plugin root):

   ```bash
   git clone https://github.com/JRedfish/project-ledger.git ~/.hermes/plugins/project-ledger
   ```

   (Copying the folder works too — Hermes only reads it from there.)

2. Enable the agent half:

   ```bash
   hermes plugins enable project-ledger
   ```

   or add `project-ledger` under `plugins.enabled` in `~/.hermes/config.yaml`.

3. Restart Hermes Desktop (or `hermes gateway restart`).

4. Enable the desktop half **once**: Settings ▸ Capabilities ▸ Plugins → turn **Project Ledger** on. Unified agent+desktop packages ship their desktop half off by default.

5. The sidebar now shows **项目** below 收件箱. Click it to open the project page.

That's it — the rest configures itself:

- On enable the plugin writes two small cron scripts into `<HERMES_HOME>/scripts/` (`ledger-tick.sh`, `ledger-daily.sh`) and creates two `--no-agent` cron jobs (**project-ledger tick** every 5 minutes, **project-ledger daily** at 03:00). Existing jobs with the same names are left alone; creating the jobs never calls the model.
- On first open of the **项目** page, a banner shows how many sessions from the last 7 days are not filed yet and how many model calls a backfill will take. Click **一键回填** to summarize → file → generate project pages in the background (or **不用了** to hide the banner). Backfill is never run silently.

Data lives outside the plugin at `~/HermesProjects/` (override with the `PROJECT_LEDGER_DATA_ROOT` environment variable). Back that folder up if you care about it.

## Scheduled maintenance (automatic, manual fallback)

The plugin refreshes summaries on every reply; the two cron jobs above cover idle sessions and the daily reconcile. They run scripts under `<HERMES_HOME>/scripts/` with `--no-agent` (no model call unless there is work to do). The scripts exit immediately when the plugin is disabled (the plugin deletes its `.active` marker on unload).

If auto-creation failed (for example an older Hermes without `cron.plugin_api`), create them by hand — same names, same scripts:

```bash
hermes cron create '*/5 * * * *' --name 'project-ledger tick'  --deliver local --no-agent --script ledger-tick.sh
hermes cron create '0 3 * * *'   --name 'project-ledger daily' --deliver local --no-agent --script ledger-daily.sh
```

A manual script is just:

```bash
#!/bin/bash
set -euo pipefail
cd "$HOME/.hermes/plugins/project-ledger"
exec /usr/bin/env python3 -m ledger.cli tick --idle-minutes 10 --quiet   # or: daily --quiet
```

## CLI (works without the desktop app)

Run from the plugin directory:

```bash
python3 -m ledger.cli ingest --days 7 --dry-run      # read-only: list recent sessions
python3 -m ledger.cli summarize [--session ID]      # generate session summaries (model)
python3 -m ledger.cli classify [--plan]             # file sessions into projects
python3 -m ledger.cli pages [--project SLUG]        # (re)generate project README.md (model)
python3 -m ledger.cli assign SESSION_ID SLUG        # manual move (manual=true, never overwritten)
python3 -m ledger.cli tick --idle-minutes 10 --quiet
python3 -m ledger.cli daily --quiet
```

`--dry-run` / `--plan` never call the model and never write.

## Model config

Summaries and project pages call the model configured in `~/.hermes/config.yaml` → `model:`. The section needs `default`, `provider`, `base_url`, `api_mode: chat_completions` and `key_env`; the key is read from the environment variable named by `key_env`, or from `$HERMES_HOME/.env`. No API key is bundled.

## Data layout

```
~/HermesProjects/
  index.json            projects (slug, name, status, tags)
  sessions.json         session → bucket/project (+ manual flag, display_name)
  summaries/<sid>.json  one session summary per file
  <slug>/README.md      generated project page
  <slug>/notes.md       your notes — never auto-overwritten
  logs/ledger.log
```

## Disable, rollback, uninstall

```bash
hermes plugins disable project-ledger          # stop hook + API, keep files/data
hermes cron remove 'project-ledger tick'       # optional: drop the two cron jobs
hermes cron remove 'project-ledger daily'
mv ~/.hermes/plugins/project-ledger /tmp/      # remove the code
```

Disabling the plugin deletes its `.active` marker, so the two cron jobs (if you keep them) exit immediately and never call the model. The scripts live in `<HERMES_HOME>/scripts/`.

Nothing in Hermes core or `state.db` is modified, so rollback is just disabling the plugin. Data in `~/HermesProjects/` survives a reinstall.

## Self-check (development)

```bash
python3 -m unittest discover -s tests           # engine + UI API tests
hermes plugins validate .                        # manifest, loadability, hook declarations
node --check desktop/plugin.js                   # syntax of the desktop half
```

Desktop behaviour was verified in an isolated Electron sandbox (temp `HERMES_HOME`, mock model, mockup v3 parity): nav entry, project tree, project page, notes save, every context-menu item, drag-to-move + confirm + undo, recompute after move, mirrored chat (history / send / stream), open in 对话, new session, classic shell. See `SPEC.md` §9 for details.

## Before publishing to GitHub（发布前）

推到 GitHub 之前逐条过一遍。第 1 条最要紧：**提交历史改不回来**，第一次推之前设好，比事后重写省事得多。

1. **提交邮箱。** 全局配置里曾是真实邮箱（QQ）。本仓库已于 2026-11-11 设置 noreply 并为之后的提交使用；2026-12-21 又把更早的 13 个提交的作者/提交者邮箱统一重写为 `216256038+JRedfish@users.noreply.github.com`（`git filter-branch --env-filter`，含 tag）。核对：
   ```bash
   git log --all --format='%ae %ce' | sort -u   # 应只剩 noreply
   ```
2. **扫密钥和客户信息。**
   ```bash
   git grep -nE 'sk-[A-Za-z0-9]{8,}|ghp_|AKIA|Bearer [A-Za-z0-9]|password|passwd' || echo clean
   ```
   再人工过一遍 `SPEC.md` 和文档：单位名称、客户名、内网 IP、主机名。正则扫不出这些。
3. **确认运行数据没被跟踪。** `HermesProjects/` 必须在 `.gitignore` 里且 `git ls-files` 查不到。
4. **许可证已就位。** 目前是 MIT。

## License

MIT
