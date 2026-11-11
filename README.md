# project-ledger

Turn Hermes conversations into project pages with living summaries.

Status: v0.1 in development. The agreed baseline is in [`SPEC.md`](SPEC.md).

## What it does

- Files each Hermes session into a project, using the session summary.
- Keeps one `README.md` per project: latest progress, stage, decisions, next steps.
- Shows a project pane in the Hermes desktop app, with a right-click summary card.
- Leaves the native session list untouched.

## Install

Not released yet. See `SPEC.md` for the current plan.

## Before publishing to GitHub（发布前）

推到 GitHub 之前逐条过一遍。第 1 条最要紧：**提交历史改不回来**，第一次推之前设好，比事后重写省事得多。

1. **在本仓库设 noreply 提交邮箱。** 全局配置里是真实邮箱（QQ），推上去就永久留在历史里，仓库改成 public 后被爬虫抓走。
   ```bash
   git config user.email "216256038+JRedfish@users.noreply.github.com"
   ```
   设完用 `git log -1 --pretty='%ae'` 确认。注意：**已存在的提交仍带旧邮箱**，只有之后的新提交是干净的。

   > 本仓库已于 2026-11-11 设置好，之后的提交默认使用 noreply 地址。
2. **扫密钥和客户信息。**
   ```bash
   git grep -nE 'sk-[A-Za-z0-9]{8,}|ghp_|AKIA|Bearer [A-Za-z0-9]|password|passwd' || echo clean
   ```
   再人工过一遍 `SPEC.md` 和文档：单位名称、客户名、内网 IP、主机名。正则扫不出这些。
3. **确认运行数据没被跟踪。** `HermesProjects/` 必须在 `.gitignore` 里且 `git ls-files` 查不到。
4. **许可证已就位。** 目前是 MIT。

## License

MIT
