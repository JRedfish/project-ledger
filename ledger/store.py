"""台账的文件层：读写 ``~/HermesProjects/`` 下的 JSON 与 Markdown。

这一层不读 ``state.db``、不调用模型，只负责「把给定的数据可靠地落到磁盘」。
目录结构见 SPEC 第 2 节：

    index.json                  项目清单
    sessions.json               会话归属
    summaries/<session_id>.json 单会话摘要
    <slug>/README.md            项目页正文（自动生成）
    <slug>/notes.md             用户手写内容（永不覆盖）
    logs/ledger.log             运行记录

三条硬保证，测试里逐条验证：

1. **原子写**：先写同目录临时文件，``os.replace`` 落地；不会留下半截文件。
2. **幂等**：同样的内容重写一次，文件内容不变，项目或会话不会重复。
3. **``notes.md`` 永不覆盖**：只在缺失时创建，已存在则原样保留。

JSON 结构（``schema_version = 1``）::

    index.json
    {"schema_version": 1, "updated_at": "...", "projects": [
        {"slug": "beijing-training-housing", "name": "北京培训住宿",
         "status": "active", "tags": ["work"],
         "created_at": "...", "updated_at": "..."}]}

    sessions.json
    {"schema_version": 1, "updated_at": "...", "sessions": {
        "<session_id>": {"bucket": "project", "project": "beijing-training-housing",
         "confidence": 0.91, "reason": "…", "manual": false,
         "source": "local", "last_activity_at": "...", "updated_at": "..."}}}

    summaries/<session_id>.json
    {"session_id": "...", "summary": "...", "user_messages_covered": 5,
     "model": "...", "updated_at": "..."}
"""

from __future__ import annotations

import json
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

try:  # macOS / Linux
    import fcntl
except ImportError:  # pragma: no cover - 只在 Windows 上走到
    fcntl = None  # type: ignore[assignment]

try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - macOS / Linux
    msvcrt = None  # type: ignore[assignment]

DEFAULT_ROOT_ENV = "PROJECT_LEDGER_DATA_ROOT"
DEFAULT_ROOT = Path("~/HermesProjects").expanduser()


def default_root() -> Path:
    """台账数据目录：默认 ~/HermesProjects；测试/隔离环境可用环境变量覆盖。"""

    override = os.environ.get(DEFAULT_ROOT_ENV)
    return Path(override).expanduser() if override else Path("~/HermesProjects").expanduser()

SCHEMA_VERSION = 1

#: 会话的三种归属。存储值见 SPEC 第 2 节「显示名与存储值」。
BUCKETS = ("project", "pending", "one_off")
PROJECT_STATUSES = ("active", "done")

SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MAX_SLUG_LENGTH = 60

NOTES_STUB = "<!-- 你写的内容放这里。插件只读不写，永远不会覆盖这个文件。 -->\n"


class StoreError(RuntimeError):
    """台账数据不可读写或结构不对。"""


class LockBusy(StoreError):
    """等不到文件锁，说明另一个进程正在写台账。"""


class ManualOverride(StoreError):
    """试图用自动分类覆盖用户手改过的归属。调用方应跳过这条会话。"""


def now_iso(when: Optional[float] = None) -> str:
    """本地时区的 ISO 8601 时间戳，精确到秒。"""

    moment = datetime.fromtimestamp(time.time() if when is None else when)
    return moment.astimezone().isoformat(timespec="seconds")


def validate_slug(slug: str) -> str:
    """slug 只允许小写字母、数字和单个连字符：它是文件夹名，也会进 URL。"""

    if not isinstance(slug, str) or not slug:
        raise StoreError("slug 不能为空")
    if len(slug) > MAX_SLUG_LENGTH:
        raise StoreError("slug 太长（{} > {}）：{}".format(len(slug), MAX_SLUG_LENGTH, slug))
    if not SLUG_PATTERN.match(slug):
        raise StoreError(
            "slug 只能是小写字母、数字和连字符，且不能开头结尾或连续用连字符：{}".format(slug)
        )
    return slug


def atomic_write_text(path: Union[str, Path], text: str) -> None:
    """原子写：临时文件 → fsync → os.replace。中途失败不会破坏原文件。"""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(".{}.tmp-{}".format(target.name, os.getpid()))
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp), str(target))
    finally:
        if tmp.exists():
            tmp.unlink()


def _dump_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


@dataclass
class ProjectEntry:
    slug: str
    name: str
    status: str = "active"
    tags: List[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "status": self.status,
            "tags": list(self.tags),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "ProjectEntry":
        return cls(
            slug=raw["slug"],
            name=raw.get("name", raw["slug"]),
            status=raw.get("status", "active"),
            tags=list(raw.get("tags") or []),
            created_at=raw.get("created_at", ""),
            updated_at=raw.get("updated_at", ""),
        )


@dataclass
class SessionEntry:
    session_id: str
    bucket: str = "pending"
    project: Optional[str] = None
    confidence: float = 0.0
    reason: str = ""
    manual: bool = False
    source: str = ""
    last_activity_at: Optional[str] = None
    updated_at: str = ""
    display_name: str = ""

    def __post_init__(self) -> None:
        if self.bucket not in BUCKETS:
            raise StoreError("未知归属 {}，只能是 {}".format(self.bucket, BUCKETS))
        if self.bucket == "project" and not self.project:
            raise StoreError("bucket=project 时必须给 project slug")
        if self.bucket != "project" and self.project:
            raise StoreError("只有 bucket=project 时才允许有 project slug")
        if self.project:
            validate_slug(self.project)
        if not 0.0 <= self.confidence <= 1.0:
            raise StoreError("confidence 必须在 0 到 1 之间：{}".format(self.confidence))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bucket": self.bucket,
            "project": self.project,
            "confidence": round(self.confidence, 3),
            "reason": self.reason,
            "manual": self.manual,
            "source": self.source,
            "last_activity_at": self.last_activity_at,
            "updated_at": self.updated_at,
            "display_name": self.display_name,
        }

    @classmethod
    def from_dict(cls, session_id: str, raw: Dict[str, Any]) -> "SessionEntry":
        return cls(
            session_id=session_id,
            bucket=raw.get("bucket", "pending"),
            project=raw.get("project"),
            confidence=float(raw.get("confidence") or 0.0),
            reason=raw.get("reason", ""),
            manual=bool(raw.get("manual", False)),
            source=raw.get("source", ""),
            last_activity_at=raw.get("last_activity_at"),
            updated_at=raw.get("updated_at", ""),
            display_name=str(raw.get("display_name") or ""),
        )


class Store:
    """``~/HermesProjects/`` 的读写入口。所有写操作都走原子写。"""

    def __init__(self, root: Optional[Union[str, Path]] = None) -> None:
        self.root = Path(root).expanduser() if root is not None else default_root()
        self.index_path = self.root / "index.json"
        self.sessions_path = self.root / "sessions.json"
        self.summaries_dir = self.root / "summaries"
        self.logs_dir = self.root / "logs"
        self.lock_path = self.logs_dir / "ledger.lock"
        self.log_path = self.logs_dir / "ledger.log"
        self.ui_state_path = self.root / "ui-state.json"

    # ── 初始化 ────────────────────────────────────────────────────────

    def ensure(self) -> "Store":
        """建目录和空 JSON。已存在的一律不动——重跑不会清空台账。"""

        self.root.mkdir(parents=True, exist_ok=True)
        self.summaries_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        if not self.index_path.exists():
            self._save_index([])
        if not self.sessions_path.exists():
            self._save_sessions({})
        return self

    # ── 锁 ────────────────────────────────────────────────────────────

    @contextmanager
    def locked(self, timeout: float = 5.0) -> Iterator[None]:
        """独占文件锁。拿不到就抛 LockBusy，绝不并发写同一份台账。

        macOS / Linux 用 ``fcntl.flock``；Windows 用 ``msvcrt.locking`` 锁锁文件第 1 个字节。
        """

        if fcntl is None and msvcrt is None:  # pragma: no cover - 未知平台
            self.append_log("警告：当前平台没有文件锁，锁已退化为无锁")
            yield
            return

        self.logs_dir.mkdir(parents=True, exist_ok=True)
        handle = self.lock_path.open("a+")
        deadline = time.monotonic() + timeout
        try:
            if fcntl is not None:
                while True:
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise LockBusy(
                                "台账正被另一个进程写入，{} 秒内没等到锁：{}".format(
                                    timeout, self.lock_path
                                )
                            )
                        time.sleep(0.05)
            else:  # Windows: msvcrt.locking 从当前位置锁字节，锁文件第 1 个字节
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write("\n")
                    handle.flush()
                while True:
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise LockBusy(
                                "台账正被另一个进程写入，{} 秒内没等到锁：{}".format(
                                    timeout, self.lock_path
                                )
                            )
                        time.sleep(0.1)
            yield
        finally:
            try:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            finally:
                handle.close()

    # ── 项目清单 ──────────────────────────────────────────────────────

    def projects(self) -> List[ProjectEntry]:
        raw = self._read_json(self.index_path, {"projects": []})
        try:
            return [ProjectEntry.from_dict(item) for item in raw.get("projects", [])]
        except (KeyError, TypeError) as exc:
            raise StoreError("index.json 结构不对：{}".format(exc)) from exc

    def get_project(self, slug: str) -> Optional[ProjectEntry]:
        for entry in self.projects():
            if entry.slug == slug:
                return entry
        return None

    def upsert_project(
        self,
        slug: str,
        name: str,
        status: str = "active",
        tags: Optional[Sequence[str]] = None,
        now: Optional[float] = None,
    ) -> ProjectEntry:
        """按 slug 新增或更新。``created_at`` 只在首次创建时写，重跑不会变。"""

        validate_slug(slug)
        if status not in PROJECT_STATUSES:
            raise StoreError("未知项目状态 {}，只能是 {}".format(status, PROJECT_STATUSES))

        stamp = now_iso(now)
        projects = self.projects()
        for index, entry in enumerate(projects):
            if entry.slug == slug:
                entry.name = name or entry.name
                entry.status = status
                if tags is not None:
                    entry.tags = list(tags)
                entry.updated_at = stamp
                projects[index] = entry
                self._save_index(projects)
                return entry

        entry = ProjectEntry(
            slug=slug,
            name=name,
            status=status,
            tags=list(tags or []),
            created_at=stamp,
            updated_at=stamp,
        )
        projects.append(entry)
        self._save_index(projects)
        return entry

    def set_project_status(
        self, slug: str, status: str, now: Optional[float] = None
    ) -> ProjectEntry:
        entry = self.get_project(slug)
        if entry is None:
            raise StoreError("没有这个项目：{}".format(slug))
        if status not in PROJECT_STATUSES:
            raise StoreError("未知项目状态 {}，只能是 {}".format(status, PROJECT_STATUSES))
        entry.status = status
        entry.updated_at = now_iso(now)
        projects = [entry if item.slug == slug else item for item in self.projects()]
        self._save_index(projects)
        return entry

    # ── 会话归属 ──────────────────────────────────────────────────────

    def sessions(self) -> Dict[str, SessionEntry]:
        raw = self._read_json(self.sessions_path, {"sessions": {}})
        try:
            return {
                session_id: SessionEntry.from_dict(session_id, payload)
                for session_id, payload in raw.get("sessions", {}).items()
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise StoreError("sessions.json 结构不对：{}".format(exc)) from exc

    def get_session(self, session_id: str) -> Optional[SessionEntry]:
        return self.sessions().get(session_id)

    def upsert_session(
        self,
        entry: SessionEntry,
        force: bool = False,
        now: Optional[float] = None,
    ) -> SessionEntry:
        """写入一条会话归属。

        用户手改过的归属（``manual=True``）不会被自动分类覆盖：自动写入时
        抛 ``ManualOverride``，调用方应该跳过这条会话，而不是硬改。
        """

        sessions = self.sessions()
        existing = sessions.get(entry.session_id)
        if existing is not None and existing.manual and not entry.manual and not force:
            raise ManualOverride(
                "会话 {} 的归属是用户手改的（{}），自动分类不能覆盖".format(
                    entry.session_id, existing.project or existing.bucket
                )
            )
        entry.updated_at = entry.updated_at or now_iso(now)
        sessions[entry.session_id] = entry
        self._save_sessions(sessions)
        return entry

    def sessions_of(self, slug: str) -> List[SessionEntry]:
        """某个项目下的会话，按最后活动时间倒序。"""

        entries = [
            entry
            for entry in self.sessions().values()
            if entry.bucket == "project" and entry.project == slug
        ]
        return sorted(entries, key=lambda item: item.last_activity_at or "", reverse=True)

    def sessions_in_bucket(self, bucket: str) -> List[SessionEntry]:
        if bucket not in BUCKETS:
            raise StoreError("未知归属 {}，只能是 {}".format(bucket, BUCKETS))
        return [entry for entry in self.sessions().values() if entry.bucket == bucket]

    # ── 会话摘要 ──────────────────────────────────────────────────────

    def write_summary(
        self,
        session_id: str,
        summary: str,
        user_messages_covered: int,
        model: str = "",
        content_hash: str = "",
        mode: str = "",
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """写单会话摘要。

        ``user_messages_covered`` 是已总结到的用户消息条数，``content_hash``
        用来判断内容有没有变过（条数没变但内容改了也能发现）。
        """

        if user_messages_covered < 0:
            raise StoreError("user_messages_covered 不能为负")
        payload = {
            "session_id": session_id,
            "summary": summary,
            "user_messages_covered": user_messages_covered,
            "content_hash": content_hash,
            "mode": mode,
            "model": model,
            "updated_at": now_iso(now),
        }
        atomic_write_text(
            self.summaries_dir / "{}.json".format(session_id), _dump_json(payload)
        )
        return payload

    def read_summary(self, session_id: str) -> Optional[Dict[str, Any]]:
        path = self.summaries_dir / "{}.json".format(session_id)
        if not path.exists():
            return None
        return self._read_json(path, {})

    # ── 分块摘要（长会话的中间产物，用于断点续跑）────────────────────

    def chunks_path(self, session_id: str) -> Path:
        return self.summaries_dir / "{}.chunks.json".format(session_id)

    def read_chunks(self, session_id: str) -> Optional[Dict[str, Any]]:
        path = self.chunks_path(session_id)
        if not path.exists():
            return None
        return self._read_json(path, {})

    def write_chunks(self, session_id: str, payload: Dict[str, Any]) -> Path:
        path = self.chunks_path(session_id)
        atomic_write_text(path, _dump_json(payload))
        return path

    def clear_chunks(self, session_id: str) -> None:
        path = self.chunks_path(session_id)
        if path.exists():
            path.unlink()

    # ── 项目文件 ──────────────────────────────────────────────────────

    def project_dir(self, slug: str) -> Path:
        return self.root / validate_slug(slug)

    def readme_path(self, slug: str) -> Path:
        return self.project_dir(slug) / "README.md"

    def notes_path(self, slug: str) -> Path:
        return self.project_dir(slug) / "notes.md"

    def ensure_project_files(self, slug: str) -> Tuple[Path, Path]:
        """建项目目录、``notes.md``。``notes.md`` 已存在时不动它。"""

        directory = self.project_dir(slug)
        directory.mkdir(parents=True, exist_ok=True)
        notes = self.notes_path(slug)
        if not notes.exists():
            atomic_write_text(notes, NOTES_STUB)
        return directory, notes

    def write_readme(self, slug: str, markdown: str) -> Path:
        """覆盖项目页正文。手写内容在 ``notes.md``，不受影响。"""

        path = self.readme_path(slug)
        atomic_write_text(path, markdown)
        return path

    def read_readme(self, slug: str) -> Optional[str]:
        path = self.readme_path(slug)
        if not path.exists():
            return None
        return path.read_text(encoding="utf-8")

    def read_notes(self, slug: str) -> Optional[str]:
        path = self.notes_path(slug)
        if not path.exists():
            return None
        return path.read_text(encoding="utf-8")

    def write_notes(self, slug: str, text: str) -> Path:
        """用户主动编辑时调用（界面里的「编辑 notes.md」）。插件自己永不调用。"""

        self.ensure_project_files(slug)
        path = self.notes_path(slug)
        atomic_write_text(path, text)
        return path

    # ── 界面状态（首次引导 / 回填进度） ────────────────────────────────

    def read_ui_state(self) -> Dict[str, Any]:
        """``ui-state.json``：界面用的小状态（回填进度、是否已跳过引导）。坏文件当空。"""

        try:
            return self._read_json(self.ui_state_path, {})
        except StoreError:
            return {}

    def write_ui_state(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        """按顶层键合并写入 ``ui-state.json``；原子写，读的一方不会看到半个文件。"""

        current = self.read_ui_state()
        current.update(patch)
        current.setdefault("schema_version", 1)
        current["updated_at"] = now_iso()
        self.root.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.ui_state_path, _dump_json(current))
        return current

    # ── 日志 ──────────────────────────────────────────────────────────

    def append_log(self, message: str) -> None:
        """追加一行运行记录。写日志失败不能影响主流程。"""

        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write("{} {}\n".format(now_iso(), message))
        except OSError:
            pass

    # ── 内部 ──────────────────────────────────────────────────────────

    def _read_json(self, path: Path, default: Dict[str, Any]) -> Dict[str, Any]:
        if not path.exists():
            return default
        try:
            with path.open(encoding="utf-8") as handle:
                payload = json.load(handle)
        except json.JSONDecodeError as exc:
            # 坏文件要吵出来，不能悄悄重置成空清单——那等于删了用户的台账。
            raise StoreError("{} 不是合法 JSON：{}".format(path, exc)) from exc
        if not isinstance(payload, dict):
            raise StoreError("{} 顶层应该是对象".format(path))
        return payload

    def _save_index(
        self, projects: Sequence[ProjectEntry], now: Optional[float] = None
    ) -> None:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "updated_at": now_iso(now),
            "projects": [entry.to_dict() for entry in projects],
        }
        atomic_write_text(self.index_path, _dump_json(payload))

    def _save_sessions(
        self, sessions: Dict[str, SessionEntry], now: Optional[float] = None
    ) -> None:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "updated_at": now_iso(now),
            "sessions": {
                session_id: entry.to_dict()
                for session_id, entry in sorted(sessions.items())
            },
        }
        atomic_write_text(self.sessions_path, _dump_json(payload))
