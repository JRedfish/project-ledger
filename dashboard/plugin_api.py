"""Backend endpoints for the desktop plugin, mounted at /api/plugins/project-ledger/.

Thin FastAPI wrappers around ``ledger.ui`` (no business logic here), so the same
functions stay unit-testable with the standard library only.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from ledger import backfill as ledger_backfill  # noqa: E402
from ledger import ui as ledger_ui  # noqa: E402
from ledger.store import Store, StoreError  # noqa: E402

router = APIRouter()
_backfill_start_lock = threading.Lock()


def _store() -> Store:
    return Store()


def _kick_backfill() -> None:
    """后台跑 7 天回填（摘要 → 归类 → 项目页）；进度写在 ui-state.json，界面轮询。"""

    def run() -> None:
        try:
            ledger_backfill.run_backfill(store_obj=_store())
        except Exception:  # run_backfill 自己记状态；这里只兜住后台线程
            pass

    threading.Thread(target=run, name="project-ledger-backfill", daemon=True).start()


def _kick_recompute(store: Store, slugs) -> None:
    """移动会话后重算受影响项目页（后台线程；页面不过期会跳过；失败只写日志）。"""

    targets = [slug for slug in dict.fromkeys(slugs) if slug]
    if not targets:
        return

    def run() -> None:
        try:
            ledger_ui.recompute_projects(store, targets)
        except Exception:  # 界面操作不能因为后台刷新失败而报错
            pass

    threading.Thread(target=run, name="project-ledger-ui-recompute", daemon=True).start()


@router.get("/tree")
def get_tree():
    try:
        return ledger_ui.build_tree(_store())
    except StoreError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.get("/project/{slug}")
def get_project(slug: str):
    try:
        return ledger_ui.project_detail(_store(), slug)
    except StoreError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


class NotesBody(BaseModel):
    text: str = ""


@router.put("/project/{slug}/notes")
def put_notes(slug: str, body: NotesBody):
    try:
        return ledger_ui.save_notes(_store(), slug, body.text)
    except StoreError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


class RenameBody(BaseModel):
    name: str = ""


@router.post("/project/{slug}/rename")
def post_rename_project(slug: str, body: RenameBody):
    try:
        return ledger_ui.rename_project(_store(), slug, body.name)
    except StoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class StatusBody(BaseModel):
    status: str = ""


@router.post("/project/{slug}/status")
def post_status(slug: str, body: StatusBody):
    try:
        return ledger_ui.set_project_status(_store(), slug, body.status)
    except StoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class TagsBody(BaseModel):
    tags: list[str] = []


@router.post("/project/{slug}/tags")
def post_tags(slug: str, body: TagsBody):
    try:
        return ledger_ui.set_project_tags(_store(), slug, body.tags)
    except StoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class MergeBody(BaseModel):
    into: str = ""


@router.post("/project/{slug}/merge")
def post_merge(slug: str, body: MergeBody):
    try:
        store = _store()
        result = ledger_ui.merge_projects(store, slug, body.into)
        _kick_recompute(store, [slug, body.into])
        return result
    except StoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class AssignBody(BaseModel):
    bucket: str = "pending"
    project: Optional[str] = None


@router.post("/session/{session_id}/assign")
def post_assign(session_id: str, body: AssignBody):
    try:
        store = _store()
        before = store.get_session(session_id)
        old_project = before.project if before and before.bucket == "project" else None
        result = ledger_ui.assign_session(store, session_id, body.bucket, body.project)
        session = result.get("session") or {}
        new_project = session.get("project") if session.get("bucket") == "project" else None
        _kick_recompute(store, [old_project, new_project])
        return result
    except StoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class SessionRenameBody(BaseModel):
    name: str = Field(default="", description="台账里的显示名；留空恢复原生标题")


@router.post("/session/{session_id}/rename")
def post_rename_session(session_id: str, body: SessionRenameBody):
    try:
        return ledger_ui.rename_session(_store(), session_id, body.name)
    except StoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/session/{session_id}/remove")
def post_remove_session(session_id: str):
    try:
        store = _store()
        before = store.get_session(session_id)
        old_project = before.project if before and before.bucket == "project" else None
        result = ledger_ui.remove_session(store, session_id)
        _kick_recompute(store, [old_project])
        return result
    except StoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/session/{session_id}/summary")
def get_session_summary(session_id: str):
    try:
        return ledger_ui.session_summary(_store(), session_id)
    except StoreError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/backfill")
def get_backfill():
    """7 天回填：预估、进度、是否弹「一键回填」横幅（只读，不调模型）。"""

    try:
        return ledger_ui.backfill_status(_store())
    except StoreError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/backfill")
def post_backfill():
    """开始回填（后台线程；同一时间只允许一个）。"""

    with _backfill_start_lock:
        try:
            info = ledger_ui.backfill_status(_store())
        except StoreError as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        if info.get("running"):
            return {"started": False, "reason": "already running"}
        if not (info.get("plan") or {}).get("needed"):
            return {"started": False, "reason": "nothing to backfill"}
        _kick_backfill()
        return {"started": True}


@router.post("/backfill/dismiss")
def post_backfill_dismiss():
    """用户点「不用了」：以后不再弹横幅。"""

    try:
        return ledger_ui.dismiss_backfill(_store())
    except StoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
