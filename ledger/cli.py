"""命令行入口。

阶段 1：引擎（ingest / summarize / classify / pages / assign）。
阶段 2：触发（hook / tick / daily），复用同一套引擎。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Sequence

from . import __version__
from . import classify, db, llm, store, summarize, trigger

# 列定义：(表头, 宽度, 对齐)。宽度按终端显示列计算，中文算 2 列。
_COLUMNS = (
    ("#", 4, "right"),
    ("最后活动", 16, "left"),
    ("来源", 8, "left"),
    ("用户/总", 10, "right"),
    ("标题", 46, "left"),
)

_GAP = "  "


def _display_width(text: str) -> int:
    """终端里的显示宽度：全角和宽字符算 2 列。"""

    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _fit(text: str, width: int, align: str = "left") -> str:
    """按显示宽度截断并补齐，保证列对齐。"""

    if _display_width(text) > width:
        kept = ""
        for ch in text:
            if _display_width(kept + ch) > width - 1:
                break
            kept += ch
        text = kept + "…"
    padding = " " * max(0, width - _display_width(text))
    return padding + text if align == "right" else text + padding


def _fmt_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")


def _render_table(sessions: Sequence[db.Session]) -> List[str]:
    lines = [_GAP.join(_fit(h, w, a) for h, w, a in _COLUMNS)]
    lines.append(_GAP.join("-" * w for _, w, _ in _COLUMNS))
    for index, session in enumerate(sessions, 1):
        cells = (
            str(index),
            _fmt_time(session.activity_at),
            session.source,
            "{}/{}".format(session.user_message_count, session.message_count),
            session.label,
        )
        lines.append(
            _GAP.join(_fit(cell, w, a) for cell, (_, w, a) in zip(cells, _COLUMNS))
        )
    return lines


def cmd_ingest(args: argparse.Namespace) -> int:
    if not args.dry_run:
        print(
            "阶段 1 尚未实现写盘：目前只支持 --dry-run。"
            "本次没有创建任何文件，也没有调用模型。",
            file=sys.stderr,
        )
        return 2

    try:
        sessions = db.list_sessions(
            days=args.days,
            exclude_sources=() if args.all_sources else db.EXCLUDED_SOURCES,
        )
        total_in_window = len(
            db.list_sessions(days=args.days, exclude_sources=())
        )
    except db.StateDBError as exc:
        print("读取 state.db 失败：{}".format(exc), file=sys.stderr)
        return 1
    except sqlite3.Error as exc:  # 只读连接遇到锁、坏页或磁盘问题时的兜底提示
        print("查询 state.db 失败：{}".format(exc), file=sys.stderr)
        return 1

    window_from = _fmt_time(db.window_start(args.days))
    excluded = total_in_window - len(sessions)

    print("project-ledger {} · ingest --dry-run".format(__version__))
    print("数据库  {} （只读 mode=ro）".format(db.default_db_path()))
    print("窗口    最近 {} 天，自 {} 起（按最后活动时间）".format(args.days, window_from))
    print()

    if not sessions:
        print("窗口内没有会话。")
        return 0

    for line in _render_table(sessions):
        print(line)

    print()
    if args.all_sources:
        print("共 {} 条会话（含 cron / subagent，本次未过滤）".format(len(sessions)))
    else:
        print(
            "共 {} 条会话（窗口内全部 {} 条，已排除 cron / subagent {} 条）".format(
                len(sessions), total_in_window, excluded
            )
        )
    empty = sum(1 for session in sessions if session.user_message_count == 0)
    if empty:
        print("其中 0 条用户消息：{} 条（空会话或纯自动调用）".format(empty))
    print("本次运行：未写入任何文件，未调用模型，未修改 state.db。")
    return 0


def _render_plan(plans: Sequence[summarize.SessionPlan]) -> List[str]:
    columns = (
        ("#", 4, "right"),
        ("来源", 7, "left"),
        ("字符", 7, "right"),
        ("用户", 5, "right"),
        ("块", 4, "right"),
        ("调用", 5, "right"),
        ("状态", 10, "left"),
        ("标题", 36, "left"),
    )
    lines = [_GAP.join(_fit(head, width, align) for head, width, align in columns)]
    lines.append(_GAP.join("-" * width for _, width, _ in columns))
    for index, plan in enumerate(plans, 1):
        cells = (
            str(index),
            plan.source,
            str(plan.chars),
            str(plan.user_messages),
            str(plan.chunks),
            str(plan.calls),
            plan.state,
            plan.label,
        )
        lines.append(
            _GAP.join(_fit(cell, width, align) for cell, (_, width, align) in zip(cells, columns))
        )
    return lines


def cmd_summarize(args: argparse.Namespace) -> int:
    plans = summarize.plan_sessions(days=args.days, limit=args.limit)
    if args.session:
        plans = [plan for plan in plans if plan.session_id == args.session]
    if not plans:
        print("窗口内没有可摘要的会话（空会话会被跳过）。")
        return 0

    total_calls = sum(plan.calls for plan in plans)
    total_chars = sum(plan.chars for plan in plans)

    if args.plan:
        print("project-ledger {} · summarize --plan（只读，不调用模型）".format(__version__))
        print("窗口      最近 {} 天".format(args.days))
        print("分块阈值  {} 字符/块".format(args.limit))
        print()
        for line in _render_plan(plans):
            print(line)
        print()
        print(
            "共 {} 条会话，{} 字符；预计 {} 次模型调用（{} 条需要分块）".format(
                len(plans),
                total_chars,
                total_calls,
                sum(1 for plan in plans if plan.needs_chunking),
            )
        )
        unchanged = sum(1 for plan in plans if plan.state == "unchanged")
        if unchanged:
            print("其中 {} 条内容未变，真跑时会跳过".format(unchanged))
        print("本次运行：未调用模型，未写入任何文件。")
        return 0

    store_obj = store.Store(args.data_root) if args.data_root else store.Store()
    store_obj.ensure()
    done = skipped = failed = calls = 0

    try:
        with store_obj.locked():
            for index, plan in enumerate(plans, 1):
                print("[{}/{}] {}".format(index, len(plans), plan.label))
                try:
                    result = summarize.summarize_session(
                        plan.session_id,
                        store_obj=store_obj,
                        limit=args.limit,
                        force=args.force,
                        on_progress=lambda message: print(message),
                    )
                except summarize.SummarizeError as exc:
                    failed += 1
                    print("  失败：{}".format(exc))
                    store_obj.append_log(
                        "摘要失败 {}：{}".format(plan.session_id, exc)
                    )
                    continue

                calls += result.calls
                if result.mode == "skipped":
                    skipped += 1
                    print("  跳过（内容未变）")
                else:
                    done += 1
                    print(
                        "  {}（{} 块，{} 次调用）：{}".format(
                            result.mode,
                            result.chunks,
                            result.calls,
                            _fit(result.summary.replace("\n", " "), 60),
                        ).rstrip()
                    )
    except store.LockBusy as exc:
        print("台账正被占用：{}".format(exc), file=sys.stderr)
        return 1

    print()
    print(
        "完成 {} 条，跳过 {} 条，失败 {} 条；共 {} 次模型调用。".format(
            done, skipped, failed, calls
        )
    )
    print("数据目录：{}".format(store_obj.root))
    return 0 if failed == 0 else 1


def _short(session_id: str, labels: dict) -> str:
    return labels.get(session_id, session_id[:12] + "…")


def _parse_assignments(pairs) -> dict:
    assignments = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise ValueError("--assign 的格式是 session_id=slug：{}".format(pair))
        session_id, slug = pair.split("=", 1)
        assignments[session_id.strip()] = slug.strip()
    return assignments


def cmd_classify(args: argparse.Namespace) -> int:
    store_obj = store.Store(args.data_root) if args.data_root else store.Store()

    if args.apply:
        try:
            payload = json.loads(Path(args.apply).expanduser().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print("读不了提案文件：{}".format(exc), file=sys.stderr)
            return 1
        result = classify.from_payload(payload)
        print("按提案文件执行：{}".format(args.apply))
    else:
        try:
            result = classify.cluster(days=args.days, store_obj=store_obj)
        except llm.LLMError as exc:
            print("归类失败：{}".format(exc), file=sys.stderr)
            return 1
        if args.save:
            path = Path(args.save).expanduser()
            store.atomic_write_text(
                path,
                json.dumps(classify.to_payload(result), ensure_ascii=False, indent=2) + "\n",
            )
            print("提案已保存：{}".format(path))

    try:
        manual = _parse_assignments(args.assign)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if not args.plan:
        store_obj.ensure()
        try:
            with store_obj.locked():
                written = classify.apply_to_store(result, store_obj, manual)
        except (ValueError, store.StoreError) as exc:
            print("写入失败：{}".format(exc), file=sys.stderr)
            return 1

        print("project-ledger {} · classify（已写入）".format(__version__))
        print()
        for project in result.projects:
            if not project.members:
                continue
            # 用落盘后的真实条数：低于置信度门槛的成员会被挪进「待归类」
            actual = len(store_obj.sessions_of(project.slug))
            print(
                "  {}  ({}) · {} 条".format(project.name, project.slug, actual)
            )
        print()
        print(
            "已建立 {} 个项目，写入 {} 条归属（手动指定 {} 条）".format(
                written.projects, written.assigned, written.manual
            )
        )
        print("短问答 {} 条，待归类 {} 条".format(written.one_off, written.pending))
        print("数据目录：{}".format(store_obj.root))
        return 0

    labels = {item.id: item.label for item in db.list_sessions(days=args.days)}

    print("project-ledger {} · classify --plan（只读：不建项目、不写盘）".format(__version__))
    print("窗口      最近 {} 天".format(args.days))
    print()

    for index, project in enumerate(result.projects, 1):
        print("项目 {}：{}  ({})".format(index, project.name, project.slug))
        print(
            "  {} 条会话 · 平均置信度 {:.2f}".format(
                len(project.members), project.average_confidence
            )
        )
        for member in project.members:
            flag = "" if member.confidence >= classify.CONFIDENCE_THRESHOLD else "（低于门槛）"
            print("  - [{:.2f}]{} {}".format(member.confidence, flag, _short(member.session_id, labels)))
            if member.reason:
                print("       {}".format(member.reason))
        print()

    if result.one_off:
        print("短问答 {} 条".format(len(result.one_off)))
        for member in result.one_off:
            print("  - {}".format(_short(member.session_id, labels)))
            if member.reason:
                print("       {}".format(member.reason))
        print()

    if result.pending:
        print("待归类 {} 条".format(len(result.pending)))
        for member in result.pending:
            print("  - {}".format(_short(member.session_id, labels)))
            if member.reason:
                print("       {}".format(member.reason))
        print()

    if result.warnings:
        print("提示 {} 条".format(len(result.warnings)))
        for warning in result.warnings:
            print("  ! {}".format(warning))
        print()

    total = len(result.assigned_ids)
    print(
        "合计：{} 个项目 / {} 条短问答 / {} 条待归类 / 共 {} 条会话".format(
            len(result.projects), len(result.one_off), len(result.pending), total
        )
    )
    low = sum(
        1
        for project in result.projects
        for member in project.members
        if member.confidence < classify.CONFIDENCE_THRESHOLD
    )
    if low:
        print("其中 {} 条归属置信度低于 {:.1f}，正式运行时会进「待归类」".format(
            low, classify.CONFIDENCE_THRESHOLD
        ))
    print("本次运行：未建项目，未写入任何文件。")
    return 0


def cmd_assign(args: argparse.Namespace) -> int:
    store_obj = store.Store(args.data_root) if args.data_root else store.Store()
    try:
        before, after = classify.assign_session(
            args.session_id, args.slug, store_obj, reason=args.reason or ""
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        print("现有项目：", file=sys.stderr)
        for project in store_obj.projects():
            print("  {}  {}".format(project.slug, project.name), file=sys.stderr)
        return 2

    where = "（未归属）"
    if before is not None:
        where = before.project or before.bucket
    print("会话 {}…".format(args.session_id[:14]))
    print("  {} → {}".format(where, args.slug))
    print("  已标记 manual=True，自动分类不会覆盖")
    store_obj.append_log(
        "手动归属 {} → {}（原 {}）".format(args.session_id, args.slug, where)
    )

    status = summarize.page_status(args.slug, store_obj)
    if status.needs_refresh:
        print()
        print("注意：{} 的项目页已过期（{}）".format(status.name, status.reason))
        print("刷新：python -m ledger.cli pages --project {}".format(args.slug))
    return 0


def cmd_pages(args: argparse.Namespace) -> int:
    store_obj = store.Store(args.data_root) if args.data_root else store.Store()
    projects = store_obj.projects()
    if args.project:
        projects = [project for project in projects if project.slug == args.project]
    if not projects:
        print("没有可生成的项目。")
        return 0

    if args.plan:
        print("project-ledger {} · pages --plan（只读，不调用模型）".format(__version__))
        print()
        stale = 0
        for project in projects:
            status = summarize.page_status(project.slug, store_obj)
            if status.needs_refresh:
                stale += 1
                flag = "  [{}] {}".format(status.state, status.reason)
            else:
                flag = "  [ok]"
            print(
                "  {}  ({}) · {} 条 → 1 次调用{}".format(
                    project.name, project.slug, status.members, flag
                )
            )
        print()
        print(
            "共 {} 个项目，预计 {} 次模型调用；其中 {} 个需要刷新".format(
                len(projects), len(projects), stale
            )
        )
        print("本次运行：未调用模型，未写入任何文件。")
        return 0

    done = failed = 0
    try:
        with store_obj.locked():
            for index, project in enumerate(projects, 1):
                print("[{}/{}] {}".format(index, len(projects), project.name))
                try:
                    page = summarize.build_project_page(project.slug, store_obj=store_obj)
                except summarize.SummarizeError as exc:
                    failed += 1
                    print("  失败：{}".format(exc))
                    store_obj.append_log("项目页失败 {}：{}".format(project.slug, exc))
                    continue
                text = summarize.render_project_readme(page)
                store_obj.write_readme(project.slug, text)
                done += 1
                print(
                    "  已写 README.md（{} 字，{} 条相关会话）".format(len(text), len(page.related))
                )
    except store.LockBusy as exc:
        print("台账正被占用：{}".format(exc), file=sys.stderr)
        return 1

    print()
    print("完成 {} 个项目，失败 {} 个。".format(done, failed))
    print("数据目录：{}".format(store_obj.root))
    return 0 if failed == 0 else 1


def cmd_hook(args: argparse.Namespace) -> int:
    """Hermes post_llm_call shell hook 的入口；stdout 必须是一个 JSON 对象。"""

    store_obj = store.Store(args.data_root) if args.data_root else store.Store()
    if args.session_id:
        trigger.handle_hook_payload({"session_id": args.session_id}, store_obj=store_obj)
        print("{}")
        return 0

    raw = ""
    try:
        raw = sys.stdin.read()
    except Exception:
        raw = ""
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    session_id = str(payload.get("session_id") or "").strip()
    if not session_id and isinstance(payload.get("extra"), dict):
        session_id = str(payload["extra"].get("session_id") or "").strip()

    if args.detach and session_id:
        try:
            store_obj.ensure()
            command = [
                sys.executable,
                "-m",
                "ledger.cli",
                "hook",
                "--session-id",
                session_id,
            ]
            if args.data_root:
                command += ["--data-root", args.data_root]
            log_path = store_obj.logs_dir / "hook.log"
            with log_path.open("a", encoding="utf-8") as log_handle:
                subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=log_handle,
                    start_new_session=True,
                    close_fds=True,
                    cwd=str(Path(__file__).resolve().parent.parent),
                )
        except Exception as exc:
            store_obj.append_log("hook 启动失败：{}".format(exc))
        print("{}")
        return 0

    trigger.handle_hook_payload(payload, store_obj=store_obj)
    print("{}")
    return 0


def cmd_tick(args: argparse.Namespace) -> int:
    store_obj = store.Store(args.data_root) if args.data_root else store.Store()
    results = trigger.tick_idle(
        store_obj=store_obj,
        idle_minutes=args.idle_minutes,
        days=args.days,
    )
    if getattr(args, "quiet", False):
        return 0
    print("project-ledger {} · tick（空闲刷新）".format(__version__))
    print("处理 {} 条空闲会话；数据目录：{}".format(len(results), store_obj.root))
    for item in results:
        print("  {}  {}{}".format(item.session_id[:14], item.summary, " / " + item.classification))
    return 0


def cmd_daily(args: argparse.Namespace) -> int:
    store_obj = store.Store(args.data_root) if args.data_root else store.Store()
    result = trigger.daily_reconcile(store_obj=store_obj, days=args.days)
    if not getattr(args, "quiet", False):
        print("project-ledger {} · daily（每日校对）".format(__version__))
        print(
            "扫描 {} 条，补元数据 {} 条，短问答 {} 条，待归类 {} 条，错误 {} 条。".format(
                result.scanned, result.touched, result.one_off, result.pending, result.errors
            )
        )
        print("数据目录：{}".format(store_obj.root))
    return 0 if result.errors == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ledger",
        description="Hermes 对话台账引擎（阶段 2：引擎 + 触发）",
    )
    parser.add_argument(
        "--version", action="version", version="project-ledger {}".format(__version__)
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    ingest = subparsers.add_parser(
        "ingest", help="扫描最近会话；dry-run 只打印，不写盘"
    )
    ingest.add_argument(
        "--days", type=int, default=7, help="回看天数（默认 7，按最后活动时间）"
    )
    ingest.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印表格：不写 ~/HermesProjects，不调用模型",
    )
    ingest.add_argument(
        "--all-sources",
        action="store_true",
        help="连 cron / subagent 一起列出，仅用于核对条数",
    )
    ingest.set_defaults(func=cmd_ingest)

    summ = subparsers.add_parser(
        "summarize", help="生成会话摘要（--plan 只算分块计划，不调用模型）"
    )
    summ.add_argument("--days", type=int, default=7, help="回看天数（默认 7）")
    summ.add_argument(
        "--limit",
        type=int,
        default=summarize.CHUNK_CHARS,
        help="每块正文字符上限（默认 {}）".format(summarize.CHUNK_CHARS),
    )
    summ.add_argument(
        "--plan", action="store_true", help="只打印分块计划：不调用模型，不写盘"
    )
    summ.add_argument("--session", help="只处理这一条 session id")
    summ.add_argument("--force", action="store_true", help="忽略内容哈希，强制重算")
    summ.add_argument(
        "--data-root", help="台账数据目录（默认 {}）".format(store.DEFAULT_ROOT)
    )
    summ.set_defaults(func=cmd_summarize)

    cls = subparsers.add_parser(
        "classify", help="把会话归类到项目（--plan 只输出提案，不建项目）"
    )
    cls.add_argument("--days", type=int, default=7, help="回看天数（默认 7）")
    cls.add_argument(
        "--plan", action="store_true", help="只打印归类提案：不建项目、不写盘"
    )
    cls.add_argument(
        "--assign",
        action="append",
        metavar="SESSION_ID=SLUG",
        help="手动指定某条会话的项目（可重复；写入时标记为手动，以后不会被自动覆盖）",
    )
    cls.add_argument("--save", metavar="PATH", help="把提案存成 JSON（配合 --plan 用）")
    cls.add_argument(
        "--apply", metavar="PATH", help="按已保存的提案写入，不重新调用模型"
    )
    cls.add_argument(
        "--data-root", help="台账数据目录（默认 {}）".format(store.DEFAULT_ROOT)
    )
    cls.set_defaults(func=cmd_classify)

    pg = subparsers.add_parser("pages", help="按会话摘要生成项目页 README.md")
    pg.add_argument(
        "--plan", action="store_true", help="只列出会生成哪些项目，不调用模型"
    )
    pg.add_argument("--project", help="只生成这一个项目（slug）")
    pg.add_argument(
        "--data-root", help="台账数据目录（默认 {}）".format(store.DEFAULT_ROOT)
    )
    pg.set_defaults(func=cmd_pages)

    asg = subparsers.add_parser("assign", help="把一条会话手动归到某个项目")
    asg.add_argument("session_id", help="完整 session id")
    asg.add_argument("slug", help="目标项目的 slug")
    asg.add_argument("--reason", help="记录在 sessions.json 里的理由")
    asg.add_argument(
        "--data-root", help="台账数据目录（默认 {}）".format(store.DEFAULT_ROOT)
    )
    asg.set_defaults(func=cmd_assign)

    hk = subparsers.add_parser(
        "hook", help="Hermes post_llm_call hook 入口（stdin JSON，stdout 返回 {}）"
    )
    hk.add_argument("--session-id", help="直接处理这一条会话（供 detach 子进程使用）")
    hk.add_argument(
        "--detach",
        action="store_true",
        help="读完 stdin 后立刻返回，后台子进程处理，避免阻塞对话",
    )
    hk.add_argument(
        "--data-root", help="台账数据目录（默认 {}）".format(store.DEFAULT_ROOT)
    )
    hk.set_defaults(func=cmd_hook)

    tk = subparsers.add_parser("tick", help="检查空闲超过 N 分钟的会话并刷新摘要")
    tk.add_argument(
        "--idle-minutes", type=int, default=trigger.IDLE_MINUTES, help="空闲阈值（默认 10 分钟）"
    )
    tk.add_argument("--days", type=int, default=7, help="回看天数（默认 7）")
    tk.add_argument("--quiet", action="store_true", help="无输出，供 Hermes cron 使用")
    tk.add_argument(
        "--data-root", help="台账数据目录（默认 {}）".format(store.DEFAULT_ROOT)
    )
    tk.set_defaults(func=cmd_tick)

    dl = subparsers.add_parser("daily", help="每日校对：补元数据、短会话兜底")
    dl.add_argument("--days", type=int, default=7, help="回看天数（默认 7）")
    dl.add_argument("--quiet", action="store_true", help="无输出，供 Hermes cron 使用")
    dl.add_argument(
        "--data-root", help="台账数据目录（默认 {}）".format(store.DEFAULT_ROOT)
    )
    dl.set_defaults(func=cmd_daily)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
