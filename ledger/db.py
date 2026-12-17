"""只读访问 Hermes 的 ``state.db``，按时间窗口列出会话。

SPEC 第 2 节的约束，在本模块的落点：

- 数据库一律以 ``file:...?mode=ro`` 打开，并额外设置 ``PRAGMA query_only``；
- 只读会话元数据，**不读取** ``messages.content``，不复制对话原文或附件。

字段口径（实测 2026-11-16，Hermes v0.22.5）：

- ``started_at`` / ``last_activity_at`` 是 REAL 的 Unix 时间戳（秒），不是 ISO 文本。
  用 ``datetime('now','-7 days')`` 去比会一条都匹配不到。
- ``messages.active`` 是 NOT NULL，1 表示仍在上下文里；被压缩掉的行 active=0。
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Union

#: Hermes 用这个环境变量指定用户数据目录。桌面版、Docker、自建部署都会设。
HERMES_HOME_ENV = "HERMES_HOME"

#: 不算“用户自己的会话”的来源：cron 是定时任务，subagent 是派生子任务。
EXCLUDED_SOURCES = ("cron", "subagent")

SECONDS_PER_DAY = 86400

#: 查询依赖的列。缺列说明 state.db 版本不认识，宁可直接报错，不要静默返回错数据。
_REQUIRED_SESSION_COLUMNS = (
    "id",
    "title",
    "display_name",
    "source",
    "started_at",
    "last_activity_at",
    "message_count",
)
_REQUIRED_MESSAGE_COLUMNS = ("session_id", "role", "active")


class StateDBError(RuntimeError):
    """state.db 不可用或结构不认识。调用方负责转成日志或命令行提示。"""


def hermes_home() -> Path:
    """Hermes 的用户数据目录。

    顺序：Hermes 运行时 profile 覆盖（多路复用 gateway 的 contextvar）→
    ``HERMES_HOME`` 环境变量 → 平台默认。读环境变量是为了跟着用户的
    实际安装走（桌面版、Docker 挂载、把数据目录搬到外置盘都会设它）。
    """

    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home()).expanduser()
    except Exception:
        pass

    override = os.environ.get(HERMES_HOME_ENV)
    if override:
        return Path(override).expanduser()

    if sys.platform == "win32":  # pragma: no cover - 本机是 macOS
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else Path("~/AppData/Local").expanduser()
        return root / "hermes"

    return Path("~/.hermes").expanduser()


def default_db_path() -> Path:
    """``state.db`` 的默认位置。每次调用都重新解析，不缓存导入时的环境。"""

    return hermes_home() / "state.db"


@dataclass(frozen=True)
class Session:
    """一条会话的只读快照，字段与 SPEC 第 8 节第 1 步一致。"""

    id: str
    title: Optional[str]
    display_name: Optional[str]
    source: str
    started_at: float
    last_activity_at: Optional[float]
    message_count: int
    user_message_count: int

    @property
    def activity_at(self) -> float:
        """最后活动时间；为空时回落到开始时间（交接单第 7 节的假设）。"""
        return self.last_activity_at or self.started_at

    @property
    def label(self) -> str:
        """显示用名称：``title`` 优先，其次 ``display_name``。"""
        return (self.title or self.display_name or "").strip() or "(无标题)"


@dataclass(frozen=True)
class Message:
    """一条消息的最小快照。**只带正文，不写盘**——摘要生成完就丢弃。"""

    id: int
    role: str
    content: str
    timestamp: float


def window_start(days: int, now: Optional[float] = None) -> float:
    """返回 ``days`` 天前的时间戳，作为窗口下界（含）。"""
    if days <= 0:
        raise ValueError("days 必须大于 0")
    return (time.time() if now is None else now) - days * SECONDS_PER_DAY


def connect(db_path: Optional[Union[str, Path]] = None) -> sqlite3.Connection:
    """以只读方式打开 state.db。"""

    path = Path(db_path).expanduser() if db_path else default_db_path()
    if not path.is_file():
        raise StateDBError("找不到 state.db：{}".format(path))
    try:
        conn = sqlite3.connect("file:{}?mode=ro".format(path), uri=True)
    except sqlite3.Error as exc:  # pragma: no cover - 只有权限异常才会走到
        raise StateDBError("无法以只读方式打开 {}：{}".format(path, exc)) from exc
    conn.row_factory = sqlite3.Row
    # mode=ro 已经是只读；query_only 是第二道保险，防止将来有人换掉 URI 而忘了这件事。
    conn.execute("PRAGMA query_only = ON")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set:
    return {row["name"] for row in conn.execute("PRAGMA table_info({})".format(table))}


def _check_schema(conn: sqlite3.Connection) -> bool:
    """校验必需列，返回 messages 表是否有 ``_compressed_summary``。

    缺必需列时抛 StateDBError 并列出缺了哪些——直接报错比静默返回少几条数据更可信。
    """

    missing = [
        column
        for column in _REQUIRED_SESSION_COLUMNS
        if column not in _table_columns(conn, "sessions")
    ]
    message_columns = _table_columns(conn, "messages")
    missing += [
        "messages." + column
        for column in _REQUIRED_MESSAGE_COLUMNS
        if column not in message_columns
    ]
    if missing:
        raise StateDBError(
            "state.db 结构与预期不符，缺少列：{}（可能是更旧或更新的 Hermes 版本）".format(
                ", ".join(missing)
            )
        )
    return "_compressed_summary" in message_columns


def _session_sql(has_compressed_flag: bool, source_count: int) -> str:
    # 压缩占位行（_compressed_summary=1）不是用户真正发的话，不能算进轮次。
    compressed = "AND m._compressed_summary = 0" if has_compressed_flag else ""
    source_filter = ""
    if source_count:
        source_filter = "AND s.source NOT IN ({})".format(
            ", ".join(["?"] * source_count)
        )
    return """
SELECT
    s.id,
    s.title,
    s.display_name,
    s.source,
    s.started_at,
    s.last_activity_at,
    COALESCE(s.message_count, 0) AS message_count,
    (SELECT COUNT(*)
       FROM messages m
      WHERE m.session_id = s.id
        AND m.role = 'user'
        AND m.active = 1
        {compressed}) AS user_message_count
  FROM sessions s
 WHERE COALESCE(s.last_activity_at, s.started_at) >= ?
   AND COALESCE(s.last_activity_at, s.started_at) <= ?
   {source_filter}
 ORDER BY COALESCE(s.last_activity_at, s.started_at) DESC
""".format(
        compressed=compressed, source_filter=source_filter
    )


def list_sessions(
    days: int = 7,
    exclude_sources: Sequence[str] = EXCLUDED_SOURCES,
    db_path: Optional[Union[str, Path]] = None,
    now: Optional[float] = None,
) -> List[Session]:
    """列出最近 ``days`` 天内有活动的会话，按最后活动时间倒序。

    窗口严格是 ``[now - days, now]``：未来时间戳（时钟漂移或异常数据）不算进来。
    ``exclude_sources`` 传空元组表示不过滤来源（dry-run 核对总数时会用到）。
    """

    until = time.time() if now is None else now
    cutoff = window_start(days, until)
    sources = tuple(exclude_sources)
    with closing(connect(db_path)) as conn:
        has_compressed_flag = _check_schema(conn)
        sql = _session_sql(has_compressed_flag, len(sources))
        params = [cutoff, until] + list(sources)
        rows = conn.execute(sql, params).fetchall()

    return [
        Session(
            id=row["id"],
            title=row["title"],
            display_name=row["display_name"],
            source=row["source"],
            started_at=row["started_at"],
            last_activity_at=row["last_activity_at"],
            message_count=row["message_count"],
            user_message_count=row["user_message_count"],
        )
        for row in rows
    ]


def get_session(
    session_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> Optional[Session]:
    """按 id 取单条会话的元数据（不读正文）。找不到返回 None。"""

    with closing(connect(db_path)) as conn:
        _check_schema(conn)
        row = conn.execute(
            """
            SELECT id, title, display_name, source, started_at, last_activity_at,
                   COALESCE(message_count, 0) AS message_count,
                   (SELECT COUNT(*) FROM messages m
                     WHERE m.session_id = sessions.id
                       AND m.role = 'user' AND m.active = 1) AS user_message_count
              FROM sessions WHERE id = ?
            """,
            (session_id,),
        ).fetchone()

    if row is None:
        return None
    return Session(
        id=row["id"],
        title=row["title"],
        display_name=row["display_name"],
        source=row["source"],
        started_at=row["started_at"],
        last_activity_at=row["last_activity_at"],
        message_count=row["message_count"],
        user_message_count=row["user_message_count"],
    )


def load_messages(
    session_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> List[Message]:
    """按时间顺序取一条会话里**还活着**的 user / assistant 消息。

    - 只要 ``active = 1``：被移出上下文的历史行不参与摘要；
    - 不要 ``tool`` 角色：工具输出量大且通常是原始数据，会挤占预算；
    - 跳过压缩占位行（``_compressed_summary = 1``），它不是用户说的话。
    """

    with closing(connect(db_path)) as conn:
        has_compressed_flag = _check_schema(conn)
        compressed = "AND _compressed_summary = 0" if has_compressed_flag else ""
        sql = """
            SELECT id, role, content, timestamp
              FROM messages
             WHERE session_id = ?
               AND role IN ('user', 'assistant')
               AND active = 1
               {compressed}
             ORDER BY timestamp, id
        """.format(
            compressed=compressed
        )
        rows = conn.execute(sql, (session_id,)).fetchall()

    return [
        Message(
            id=row["id"],
            role=row["role"],
            content=(row["content"] or "").strip(),
            timestamp=row["timestamp"],
        )
        for row in rows
        if (row["content"] or "").strip()
    ]
