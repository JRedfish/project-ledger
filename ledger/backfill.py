"""首次安装后的 7 天回填：预估调用 → 摘要 → 归类 → 项目页，进度写 ``ui-state.json``。

和 hook / tick / daily 共用同一套引擎（summarize / classify / trigger），
区别只是把窗口里的旧会话一次补齐。回填要调模型，所以不自动跑：
界面先算好「多少条会话、约多少次调用」，用户点「一键回填」才执行。
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from . import classify, summarize, trigger
from . import store as store_mod
from .store import Store, now_iso

PLAN_DAYS = 7
STALE_RUNNING_SECONDS = 600  # 进度 10 分钟没更新，就当作上次被打断（网关重启等）

_MAX_ERRORS = 5


def _note_error(state: Dict[str, Any], message: str, store_obj: Store) -> None:
    errors = state.setdefault("errors", [])
    if len(errors) < _MAX_ERRORS:
        errors.append(message)
    try:
        store_obj.append_log("回填：{}".format(message))
    except Exception:
        pass


def _window_plans(days: int, store_obj: Store, db_path=None, now: Optional[float] = None) -> List[summarize.SessionPlan]:
    plans = summarize.plan_sessions(days=days, store_obj=store_obj, db_path=db_path, now=now)
    return [plan for plan in plans if plan.user_messages > 0]


def plan_backfill(
    days: int = PLAN_DAYS,
    store_obj: Optional[Store] = None,
    db_path=None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """只读预估：窗口里还差多少条、要调多少次模型。不写盘、不调模型。"""

    store_obj = store_obj or Store()
    plans = _window_plans(days, store_obj, db_path=db_path, now=now)
    to_summarize = [plan for plan in plans if plan.state != "unchanged"]
    needs_summary = {plan.session_id for plan in to_summarize}

    entries = store_obj.sessions()
    projects = store_obj.projects()
    has_projects = bool(projects)

    if has_projects:
        classify_targets = sorted(
            plan.session_id
            for plan in plans
            if plan.session_id not in entries or plan.session_id in needs_summary
        )
        classify_mode = "steady" if classify_targets else "none"
        classify_calls = len(classify_targets)
    else:
        classify_targets = [plan.session_id for plan in plans]
        classify_mode = "cluster" if classify_targets else "none"
        classify_calls = 1 if classify_targets else 0

    summary_calls = sum(plan.calls for plan in to_summarize)
    if has_projects:
        page_calls: Optional[int] = sum(
            1 for status in summarize.page_statuses(store_obj) if status.needs_refresh
        )
    else:
        page_calls = None  # 还没聚类，项目数未知：每个项目页 1 次

    involved = set(needs_summary) | set(classify_targets)
    needed = bool(to_summarize or classify_targets)
    return {
        "days": days,
        "sessions": len(involved),
        "to_summarize": len(to_summarize),
        "to_classify": len(classify_targets),
        "summary_calls": summary_calls,
        "classify_calls": classify_calls,
        "classify_mode": classify_mode,
        "page_calls": page_calls,
        "total_calls": summary_calls + classify_calls + (page_calls or 0),
        "has_projects": has_projects,
        "needed": needed,
    }


def run_backfill(
    days: int = PLAN_DAYS,
    store_obj: Optional[Store] = None,
    db_path=None,
    now: Optional[float] = None,
    summary_client=None,
    classify_client=None,
    page_client=None,
    progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    retry_delays=None,
) -> Dict[str, Any]:
    """同步执行回填（调用方放到后台线程）。返回最终状态；失败也返回状态，不抛。"""

    store_obj = store_obj or Store()
    store_obj.ensure()
    state: Dict[str, Any] = {
        "status": "running",
        "phase": "plan",
        "done": 0,
        "total": 0,
        "summary_done": 0,
        "summary_failed": 0,
        "classified": 0,
        "pages": 0,
        "errors": [],
        "message": "",
        "started_at": now_iso(now),
        "updated_at": now_iso(now),
    }

    def publish(**changes: Any) -> None:
        state.update(changes)
        state["updated_at"] = now_iso()
        try:
            store_obj.write_ui_state({"backfill": dict(state)})
        except Exception:
            pass
        if progress is not None:
            try:
                progress(dict(state))
            except Exception:
                pass

    publish()
    try:
        plans = _window_plans(days, store_obj, db_path=db_path, now=now)
        targets = [plan for plan in plans if plan.state != "unchanged"]
        publish(phase="summary", total=len(targets), done=0)
        for index, plan in enumerate(targets, 1):
            try:
                with store_obj.locked():
                    summary_kwargs = {}
                    if retry_delays is not None:
                        summary_kwargs["retry_delays"] = retry_delays
                    summarize.summarize_session(
                        plan.session_id,
                        store_obj=store_obj,
                        client=summary_client,
                        db_path=db_path,
                        **summary_kwargs,
                    )
                state["summary_done"] += 1
            except Exception as exc:
                state["summary_failed"] += 1
                _note_error(state, "摘要 {}：{}".format(plan.session_id[:12], exc), store_obj)
            publish(done=index)

        publish(phase="classify")
        entries = store_obj.sessions()
        unclassified = [
            plan.session_id
            for plan in plans
            if plan.session_id not in entries
            and (store_obj.read_summary(plan.session_id) or {}).get("summary")
        ]
        if unclassified:
            if not store_obj.projects():
                result = classify.cluster(
                    days=days,
                    store_obj=store_obj,
                    client=classify_client,
                    db_path=db_path,
                    now=now,
                )
                with store_obj.locked():
                    written = classify.apply_to_store(result, store_obj, {})
                state["classified"] = written.assigned + written.one_off + written.pending
            else:
                for session_id in unclassified:
                    try:
                        with store_obj.locked():
                            classify.classify_session(
                                session_id,
                                store_obj=store_obj,
                                client=classify_client,
                                db_path=db_path,
                            )
                        state["classified"] += 1
                    except Exception as exc:
                        _note_error(state, "归类 {}：{}".format(session_id[:12], exc), store_obj)

        publish(phase="pages")
        for project in store_obj.projects():
            outcome = trigger.refresh_project_page(
                project.slug,
                store_obj,
                db_path=db_path,
                now=now,
                client=page_client,
            )
            if outcome == "generated":
                state["pages"] += 1
        publish(status="done", phase="done", finished_at=now_iso(now))
    except Exception as exc:
        _note_error(state, str(exc), store_obj)
        publish(status="failed", phase="failed", message=str(exc), finished_at=now_iso(now))
    return dict(state)


def _parse_iso(text: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(text).strip())
    except (ValueError, TypeError):
        return None


def _status_view(raw: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    state = dict(raw or {})
    status = str(state.get("status") or "idle")
    if status == "running":
        stamp = _parse_iso(state.get("updated_at") or state.get("started_at"))
        current = time.time() if now is None else now
        if stamp is not None and current - stamp.timestamp() > STALE_RUNNING_SECONDS:
            status = "interrupted"
            state["message"] = state.get("message") or "上次回填没有跑完（进度超过 10 分钟没更新）"
    state["status"] = status
    return state


def backfill_info(
    store_obj: Optional[Store] = None,
    days: int = PLAN_DAYS,
    db_path=None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """界面用：预估 + 已存进度 + 是否该弹「一键回填」横幅。"""

    store_obj = store_obj or Store()
    raw = (store_obj.read_ui_state() or {}).get("backfill") or {}
    state = _status_view(raw if isinstance(raw, dict) else {}, now=now)
    plan: Optional[Dict[str, Any]] = None
    error = ""
    try:
        plan = plan_backfill(days=days, store_obj=store_obj, db_path=db_path, now=now)
    except Exception as exc:  # state.db 不存在/读不了：只回报，不抛 500
        error = str(exc)
    status = state.get("status")
    dismissed = bool(state.get("dismissed"))
    show = (
        bool(plan and plan.get("needed"))
        and not dismissed
        and status in ("idle", "failed", "interrupted")
    )
    return {
        "plan": plan,
        "state": state,
        "show": show,
        "running": status == "running",
        "error": error,
    }


def dismiss_backfill(store_obj: Optional[Store] = None) -> Dict[str, Any]:
    """用户点「不用了」：以后不再弹横幅（进度和其他键保留）。"""

    store_obj = store_obj or Store()
    raw = (store_obj.read_ui_state() or {}).get("backfill") or {}
    state = dict(raw) if isinstance(raw, dict) else {}
    state["dismissed"] = True
    state["dismissed_at"] = now_iso()
    store_obj.write_ui_state({"backfill": state})
    return {"ok": True, "state": state}
