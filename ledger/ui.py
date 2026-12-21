"""界面层用的聚合与手动操作（无 FastAPI 依赖，便于单元测试）。

dashboard/plugin_api.py 只是把它包成 HTTP 路由；真正的读写都落在这里，
和 CLI / trigger 共用同一个 ``Store``，所以手动改归属仍走 ``manual=True``，
自动分类不会覆盖。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from . import db as db_mod
from . import store as store_mod
from .store import BUCKETS, PROJECT_STATUSES, SessionEntry, Store, StoreError

STATUS_LABEL = {"active": "进行中", "done": "已结项"}
BUCKET_LABEL = {"pending": "待归类", "one_off": "短问答"}
PROJECT_TAGS = ("work", "life")

_EMPTY_TITLE = "(无标题)"
_DATE_ONLY = re.compile(r"^\d{4}-(\d{2}-\d{2})[T ](\d{2}:\d{2})")


def _short_time(value: Optional[str]) -> str:
    """``2026-11-10T21:40:00+08:00`` → ``11-10 21:40``；认不出就原样返回。"""

    text = (value or "").strip()
    if not text:
        return ""
    try:
        return datetime.fromisoformat(text).strftime("%m-%d %H:%M")
    except ValueError:
        match = _DATE_ONLY.match(text)
        return "{} {}".format(match.group(1), match.group(2)) if match else text


def _session_meta(store: Store) -> Dict[str, Any]:
    """尽力从 state.db 取标题；取不到就退化成空表（界面仍有 id 可显示）。"""

    try:
        sessions = db_mod.list_sessions(days=3650, exclude_sources=())
    except Exception:
        return {}
    return {item.id: item for item in sessions}


def _session_row(
    entry: SessionEntry,
    meta: Dict[str, Any],
    summary: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    title = entry.display_name.strip()
    native = meta.get(entry.session_id)
    native_label = native.label if native is not None else ""
    if not title:
        title = native_label or _EMPTY_TITLE
    summary_text = str((summary or {}).get("summary") or "").strip()
    return {
        "session_id": entry.session_id,
        "title": title,
        "display_name": entry.display_name,
        "native_title": native_label,
        "bucket": entry.bucket,
        "project": entry.project,
        "manual": entry.manual,
        "confidence": round(entry.confidence, 3),
        "last_activity_at": entry.last_activity_at,
        "last_activity_text": _short_time(entry.last_activity_at),
        "summary": summary_text,
        "summary_updated_at": (summary or {}).get("updated_at"),
        "summary_updated_text": _short_time((summary or {}).get("updated_at")),
    }


def _rows_for(store: Store, entries: List[SessionEntry], meta: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = [
        _session_row(entry, meta, store.read_summary(entry.session_id))
        for entry in entries
    ]
    rows.sort(key=lambda item: item.get("last_activity_at") or "", reverse=True)
    return rows


def build_tree(store: Optional[Store] = None) -> Dict[str, Any]:
    """项目树：每个项目 + 展开后的会话，底部待归类 / 短问答。"""

    store = store or Store()
    meta = _session_meta(store)
    entries = store.sessions()
    projects = []
    for project in store.projects():
        members = [
            entry
            for entry in entries.values()
            if entry.bucket == "project" and entry.project == project.slug
        ]
        rows = _rows_for(store, members, meta)
        projects.append(
            {
                "slug": project.slug,
                "name": project.name,
                "status": project.status,
                "status_label": STATUS_LABEL.get(project.status, project.status),
                "tags": list(project.tags),
                "updated_at": project.updated_at,
                "updated_text": _short_time(project.updated_at),
                "session_count": len(rows),
                "sessions": rows,
            }
        )
    pending = _rows_for(store, [e for e in entries.values() if e.bucket == "pending"], meta)
    one_off = _rows_for(store, [e for e in entries.values() if e.bucket == "one_off"], meta)
    return {
        "root": str(store.root),
        "projects": projects,
        "pending": {"label": BUCKET_LABEL["pending"], "sessions": pending, "session_count": len(pending)},
        "one_off": {"label": BUCKET_LABEL["one_off"], "sessions": one_off, "session_count": len(one_off)},
        "meta": {
            "total_sessions": len(entries),
            "total_projects": len(projects),
        },
    }


def project_detail(store: Store, slug: str) -> Dict[str, Any]:
    project = store.get_project(slug)
    if project is None:
        raise StoreError("没有这个项目：{}".format(slug))
    meta = _session_meta(store)
    rows = _rows_for(store, store.sessions_of(slug), meta)
    return {
        "slug": project.slug,
        "name": project.name,
        "status": project.status,
        "status_label": STATUS_LABEL.get(project.status, project.status),
        "tags": list(project.tags),
        "updated_at": project.updated_at,
        "updated_text": _short_time(project.updated_at),
        "readme": store.read_readme(slug) or "",
        "notes": store.read_notes(slug) or "",
        "readme_path": str(store.readme_path(slug)),
        "notes_path": str(store.notes_path(slug)),
        "sessions": rows,
        "session_count": len(rows),
    }


def save_notes(store: Store, slug: str, text: str) -> Dict[str, Any]:
    if store.get_project(slug) is None:
        raise StoreError("没有这个项目：{}".format(slug))
    path = store.write_notes(slug, text or "")
    return {"ok": True, "path": str(path), "bytes": len((text or "").encode("utf-8"))}


def rename_project(store: Store, slug: str, name: str) -> Dict[str, Any]:
    project = store.get_project(slug)
    if project is None:
        raise StoreError("没有这个项目：{}".format(slug))
    new_name = (name or "").strip()
    if not new_name:
        raise StoreError("项目名不能为空")
    updated = store.upsert_project(slug, new_name, status=project.status, tags=project.tags)
    return {"ok": True, "project": updated.to_dict()}


def set_project_status(store: Store, slug: str, status: str) -> Dict[str, Any]:
    if status not in PROJECT_STATUSES:
        raise StoreError("未知项目状态：{}".format(status))
    updated = store.set_project_status(slug, status)
    return {"ok": True, "project": updated.to_dict()}


def set_project_tags(store: Store, slug: str, tags: List[str]) -> Dict[str, Any]:
    """项目「改归属」= 切工作/生活标签（工作=work，生活=life）。"""

    project = store.get_project(slug)
    if project is None:
        raise StoreError("没有这个项目：{}".format(slug))
    cleaned = [tag for tag in dict.fromkeys(tags or []) if tag]
    unknown = [tag for tag in cleaned if tag not in PROJECT_TAGS]
    if unknown:
        raise StoreError("不认识的标签：{}".format(", ".join(unknown)))
    updated = store.upsert_project(slug, project.name, status=project.status, tags=cleaned)
    return {"ok": True, "project": updated.to_dict()}


def merge_projects(store: Store, slug: str, into: str) -> Dict[str, Any]:
    """把 ``slug`` 的会话并到 ``into``（手改 = manual），原项目标记已结项、不删除。"""

    source = store.get_project(slug)
    target = store.get_project(into)
    if source is None:
        raise StoreError("没有这个项目：{}".format(slug))
    if target is None:
        raise StoreError("没有这个项目：{}".format(into))
    if slug == into:
        raise StoreError("不能合并到它自己")
    moved = 0
    for entry in store.sessions_of(slug):
        entry.bucket = "project"
        entry.project = into
        entry.manual = True
        entry.reason = "合并自 {}".format(slug)
        entry.updated_at = ""
        store.upsert_session(entry, force=True)
        moved += 1
    store.set_project_status(slug, "done")
    return {"ok": True, "moved": moved, "from": slug, "into": into}


def _get_or_new_entry(store: Store, session_id: str) -> SessionEntry:
    entry = store.get_session(session_id)
    if entry is not None:
        return entry
    meta = _session_meta(store).get(session_id)
    return SessionEntry(
        session_id=session_id,
        bucket="pending",
        source=(meta.source if meta is not None else ""),
        last_activity_at=(
            datetime.fromtimestamp(meta.activity_at).astimezone().isoformat(timespec="seconds")
            if meta is not None else None
        ),
    )


def assign_session(
    store: Store, session_id: str, bucket: str, project: Optional[str] = None
) -> Dict[str, Any]:
    """手动改归属：bucket = project / pending / one_off；写 manual=True。"""

    if bucket not in BUCKETS:
        raise StoreError("未知归属：{}".format(bucket))
    slug = (project or "").strip() or None
    if bucket == "project":
        if not slug:
            raise StoreError("归到项目必须给 project")
        if store.get_project(slug) is None:
            raise StoreError("没有这个项目：{}".format(slug))
    else:
        slug = None
    entry = _get_or_new_entry(store, session_id)
    entry.bucket = bucket
    entry.project = slug
    entry.manual = True
    entry.reason = "手动改归属"
    entry.updated_at = ""
    saved = store.upsert_session(entry, force=True)
    return {"ok": True, "session": saved.to_dict(), "session_id": session_id}


def rename_session(store: Store, session_id: str, display_name: str) -> Dict[str, Any]:
    """只改台账里的显示名，不碰 state.db。空名字 = 恢复原生标题。"""

    entry = store.get_session(session_id)
    if entry is None:
        entry = _get_or_new_entry(store, session_id)
    entry.display_name = (display_name or "").strip()
    entry.updated_at = ""
    saved = store.upsert_session(entry, force=True)
    return {"ok": True, "session": saved.to_dict(), "session_id": session_id}


def remove_session(store: Store, session_id: str) -> Dict[str, Any]:
    """移出项目 → 回到待归类。"""

    return assign_session(store, session_id, "pending")


def session_summary(store: Store, session_id: str) -> Dict[str, Any]:
    entry = store.get_session(session_id)
    summary = store.read_summary(session_id) or {}
    meta = _session_meta(store).get(session_id)
    title = (entry.display_name if entry and entry.display_name else "") or (
        meta.label if meta is not None else ""
    ) or _EMPTY_TITLE
    return {
        "session_id": session_id,
        "title": title,
        "bucket": entry.bucket if entry else "",
        "project": entry.project if entry else None,
        "summary": str(summary.get("summary") or ""),
        "updated_at": summary.get("updated_at"),
        "updated_text": _short_time(summary.get("updated_at")),
    }


def recompute_projects(store: Store, slugs: List[Optional[str]]) -> Dict[str, str]:
    """移动会话后重算受影响项目的 README（页面不过期就跳过；失败只写日志）。

    返回 ``{slug: generated | skipped | failed}``；只有真正需要的页面才会调模型。
    """

    from . import trigger

    results: Dict[str, str] = {}
    for slug in dict.fromkeys(slug for slug in slugs if slug):
        if store.get_project(slug) is None:
            continue
        results[slug] = trigger.refresh_project_page(slug, store)
    return results


def backfill_status(store: Store, **kwargs) -> Dict[str, Any]:
    """界面用的回填信息：预估 + 进度 + 是否显示「一键回填」横幅。"""

    from . import backfill

    return backfill.backfill_info(store, **kwargs)


def dismiss_backfill(store: Store) -> Dict[str, Any]:
    """用户点「不用了」：记住不再提示。"""

    from . import backfill

    return backfill.dismiss_backfill(store)
