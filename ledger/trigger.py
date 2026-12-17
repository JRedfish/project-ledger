"""阶段 2 的触发与校对：把「什么时候跑」从引擎里分出来。

触发节奏来自 SPEC 第 5 节：

- 第 3 条用户消息首次生成摘要；
- 之后每 5 条新用户消息刷新；
- 空闲 10 分钟刷新；
- 每天 03:00 做一次校对和短会话兜底。

本模块只负责决定「现在该不该跑」和把一次运行串起来；
真正的摘要、归类、落盘仍由 summarize / classify / store 完成。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from . import classify, db, store, summarize

FIRST_SUMMARY_AT = 3
REFRESH_EVERY = 5
IDLE_MINUTES = 10

#: 判断「有没有任务迹象」的关键词。只用于每日校对的 ≤2 条短会话兜底，
#: 不用于正常分类；正常分类仍由模型看摘要。
TASK_HINTS = (
    "分析", "调研", "写", "做", "生成", "整理", "检查", "修复", "安装", "配置",
    "对比", "评估", "跟进", "方案", "计划", "报告", "代码", "脚本", "表格",
    "文档", "项目", "准备", "设计", "优化", "排查", "部署", "测试", "查",
    "规划", "总结", "翻译", "比选", "计算", "导出", "创建", "搭建", "开发",
)


@dataclass
class TurnResult:
    session_id: str
    summary: str = "skipped"  # skipped / generated / failed
    classification: str = "skipped"  # skipped / applied / drift / manual / failed
    page: str = "skipped"  # skipped / generated / failed
    decision: Optional[classify.ClassificationDecision] = None
    message: str = ""


@dataclass
class DailyResult:
    scanned: int = 0
    touched: int = 0
    one_off: int = 0
    pending: int = 0
    errors: int = 0
    results: List[TurnResult] = field(default_factory=list)


def summary_due(summary: Optional[Dict], user_messages: int) -> bool:
    """按 SPEC 的节奏判断是否该生成或刷新摘要。"""

    if user_messages <= 0:
        return False
    if not summary:
        return user_messages >= FIRST_SUMMARY_AT
    try:
        covered = int(summary.get("user_messages_covered") or 0)
    except (TypeError, ValueError):
        covered = 0
    return user_messages - covered >= REFRESH_EVERY


def has_task_signal(text: str) -> bool:
    return any(hint in (text or "") for hint in TASK_HINTS)


def _summary_text(store_obj: store.Store, session_id: str) -> str:
    summary = store_obj.read_summary(session_id) or {}
    return str(summary.get("summary") or "")


def refresh_project_page(
    slug: str,
    store_obj: store.Store,
    db_path=None,
    now: Optional[float] = None,
    client: Optional[summarize.Client] = None,
    force: bool = False,
) -> str:
    """项目页过期或缺失时重新生成；失败只写日志，不影响摘要/归类。"""

    try:
        status = summarize.page_status(slug, store_obj)
        if not force and not status.needs_refresh:
            return "skipped"
        page = summarize.build_project_page(
            slug,
            store_obj=store_obj,
            client=client,
            db_path=db_path,
            now=now,
        )
        store_obj.write_readme(slug, summarize.render_project_readme(page))
        return "generated"
    except Exception as exc:
        store_obj.append_log("项目页刷新失败 {}：{}".format(slug, exc))
        return "failed"


def _process_session(
    session_id: str,
    store_obj: store.Store,
    db_path=None,
    now: Optional[float] = None,
    summary_client: Optional[summarize.Client] = None,
    classify_client: Optional[summarize.Client] = None,
    page_client: Optional[summarize.Client] = None,
    force_summary: bool = False,
) -> TurnResult:
    """在已持有文件锁的前提下处理一条会话。"""

    result = TurnResult(session_id)
    meta = db.get_session(session_id, db_path=db_path)
    if meta is None or meta.user_message_count <= 0:
        result.message = "空会话或 state.db 里没有这条会话"
        return result

    summary = store_obj.read_summary(session_id)
    due = force_summary or summary_due(summary, meta.user_message_count)

    if due:
        try:
            summary_result = summarize.summarize_session(
                session_id,
                store_obj=store_obj,
                client=summary_client,
                db_path=db_path,
                force=force_summary,
            )
            result.summary = "generated" if summary_result.mode != "skipped" else "skipped"
        except Exception as exc:  # 失败只记日志，不能打断对话
            result.summary = "failed"
            result.message = "摘要失败：{}".format(exc)
            store_obj.append_log("摘要失败 {}：{}".format(session_id, exc))
            return result

    summary = store_obj.read_summary(session_id)
    current = store_obj.get_session(session_id)
    if summary and summary.get("summary") and (due or current is None):
        try:
            decision = classify.classify_session(
                session_id,
                store_obj=store_obj,
                client=classify_client,
                db_path=db_path,
            )
            result.decision = decision
            if decision.applied:
                result.classification = "applied"
            elif decision.drift:
                result.classification = "drift"
            elif "手改" in (decision.message or ""):
                result.classification = "manual"
            else:
                result.classification = "skipped"
            if decision.message:
                result.message = decision.message
                store_obj.append_log("归类提示 {}：{}".format(session_id, decision.message))
        except Exception as exc:
            result.classification = "failed"
            result.message = "归类失败：{}".format(exc)
            store_obj.append_log("归类失败 {}：{}".format(session_id, exc))

    project_slug = None
    if result.decision and result.decision.applied and result.decision.project:
        project_slug = result.decision.project
    else:
        entry = store_obj.get_session(session_id)
        if entry is not None and entry.bucket == "project":
            project_slug = entry.project
    if project_slug and (result.summary == "generated" or (result.decision and result.decision.applied)):
        result.page = refresh_project_page(
            project_slug,
            store_obj,
            db_path=db_path,
            now=now,
            client=page_client,
            force=result.summary == "generated",
        )

    return result


def on_turn(
    session_id: str,
    store_obj: Optional[store.Store] = None,
    db_path=None,
    now: Optional[float] = None,
    summary_client: Optional[summarize.Client] = None,
    classify_client: Optional[summarize.Client] = None,
    page_client: Optional[summarize.Client] = None,
    lock_timeout: float = 0.5,
) -> TurnResult:
    """一次 post_llm_call 后的处理；拿不到锁或失败都只记录，不抛出。"""

    store_obj = store_obj or store.Store()
    store_obj.ensure()
    try:
        with store_obj.locked(timeout=lock_timeout):
            return _process_session(
                session_id,
                store_obj,
                db_path=db_path,
                now=now,
                summary_client=summary_client,
                classify_client=classify_client,
                page_client=page_client,
            )
    except store.LockBusy as exc:
        store_obj.append_log("触发跳过 {}：{}".format(session_id, exc))
        return TurnResult(session_id, message="台账被占用，跳过")
    except Exception as exc:  # 触发层任何异常都不能冒到 Hermes 对话循环
        store_obj.append_log("触发异常 {}：{}".format(session_id, exc))
        return TurnResult(session_id, message="触发异常：{}".format(exc))


def tick_idle(
    store_obj: Optional[store.Store] = None,
    db_path=None,
    now: Optional[float] = None,
    idle_minutes: int = IDLE_MINUTES,
    summary_client: Optional[summarize.Client] = None,
    classify_client: Optional[summarize.Client] = None,
    page_client: Optional[summarize.Client] = None,
    days: int = 7,
) -> List[TurnResult]:
    """检查空闲超过 N 分钟、且有未覆盖消息的会话，刷新摘要。"""

    store_obj = store_obj or store.Store()
    store_obj.ensure()
    now = time.time() if now is None else now
    results: List[TurnResult] = []
    try:
        sessions = db.list_sessions(days=days, db_path=db_path, now=now)
    except Exception as exc:
        store_obj.append_log("空闲检查读取 state.db 失败：{}".format(exc))
        return results

    try:
        with store_obj.locked(timeout=5.0):
            for session in sessions:
                summary = store_obj.read_summary(session.id)
                if not summary:
                    continue
                try:
                    covered = int(summary.get("user_messages_covered") or 0)
                except (TypeError, ValueError):
                    covered = 0
                if session.user_message_count <= covered:
                    continue
                if now - session.activity_at < idle_minutes * 60:
                    continue
                try:
                    results.append(
                        _process_session(
                            session.id,
                            store_obj,
                            db_path=db_path,
                            now=now,
                            summary_client=summary_client,
                            classify_client=classify_client,
                            page_client=page_client,
                            force_summary=True,
                        )
                    )
                except Exception as exc:
                    store_obj.append_log("空闲刷新失败 {}：{}".format(session.id, exc))
                    results.append(TurnResult(session.id, message="空闲刷新失败：{}".format(exc)))
    except store.LockBusy as exc:
        store_obj.append_log("空闲检查跳过：{}".format(exc))
    return results


def _session_text(store_obj: store.Store, session_id: str, title: str, db_path=None) -> str:
    summary = _summary_text(store_obj, session_id)
    if summary:
        return title + " " + summary
    try:
        messages = db.load_messages(session_id, db_path=db_path)
    except Exception:
        messages = []
    user_text = " ".join(
        item.content for item in messages if item.role == "user" and item.content
    )
    return title + " " + user_text


def daily_reconcile(
    store_obj: Optional[store.Store] = None,
    db_path=None,
    now: Optional[float] = None,
    days: int = 7,
    summary_client: Optional[summarize.Client] = None,
    classify_client: Optional[summarize.Client] = None,
) -> DailyResult:
    """每天 03:00：补元数据、做 ≤2 条短会话兜底。"""

    store_obj = store_obj or store.Store()
    store_obj.ensure()
    now = time.time() if now is None else now
    result = DailyResult()
    try:
        sessions = db.list_sessions(days=days, db_path=db_path, now=now)
    except Exception as exc:
        store_obj.append_log("每日校对读取 state.db 失败：{}".format(exc))
        result.errors += 1
        return result

    try:
        with store_obj.locked(timeout=5.0):
            for session in sessions:
                result.scanned += 1
                current = store_obj.get_session(session.id)
                if current is not None:
                    # 只补元数据，归属、manual、confidence 原样保留
                    current.source = session.source
                    current.last_activity_at = store.now_iso(session.activity_at)
                    store_obj.upsert_session(current, force=True, now=now)
                    result.touched += 1

                if session.user_message_count > 2:
                    continue
                if current is not None and (current.manual or current.bucket == "project"):
                    continue
                if current is not None and current.bucket == "one_off":
                    continue

                text = _session_text(store_obj, session.id, session.label, db_path=db_path)
                target = "pending" if has_task_signal(text) else "one_off"
                if current is not None and current.bucket == target:
                    continue
                reason = (
                    "每日校对：≤2 条用户消息，有任务迹象，留待归类"
                    if target == "pending"
                    else "每日校对：≤2 条用户消息且无明确任务对象，归短问答"
                )
                store_obj.upsert_session(
                    store.SessionEntry(
                        session_id=session.id,
                        bucket=target,
                        confidence=current.confidence if current else 0.0,
                        reason=reason,
                        source=session.source,
                        last_activity_at=store.now_iso(session.activity_at),
                    ),
                    now=now,
                )
                if target == "pending":
                    result.pending += 1
                else:
                    result.one_off += 1
                result.results.append(TurnResult(session.id, message=reason))
    except store.LockBusy as exc:
        store_obj.append_log("每日校对跳过：{}".format(exc))
        result.errors += 1
    return result


def handle_hook_payload(
    payload: Dict,
    store_obj: Optional[store.Store] = None,
    db_path=None,
    now: Optional[float] = None,
    summary_client: Optional[summarize.Client] = None,
    classify_client: Optional[summarize.Client] = None,
    page_client: Optional[summarize.Client] = None,
) -> Dict:
    """处理 Hermes shell hook 的 stdin JSON；永远返回可序列化的空对象。"""

    if not isinstance(payload, dict):
        return {}
    session_id = str(payload.get("session_id") or "").strip()
    if not session_id:
        extra = payload.get("extra")
        if isinstance(extra, dict):
            session_id = str(extra.get("session_id") or "").strip()
    if not session_id:
        return {}
    try:
        on_turn(
            session_id,
            store_obj=store_obj,
            db_path=db_path,
            now=now,
            summary_client=summary_client,
            classify_client=classify_client,
            page_client=page_client,
        )
    except Exception:
        pass
    return {}
