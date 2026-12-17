"""db.py 的行为测试：用临时 sqlite 文件模拟 state.db，不碰真实数据。

用标准库 unittest，不引入 pytest——系统 Python 是 3.9.6，没装第三方包。
运行：``python3 -m unittest discover -s tests -v``
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from ledger import db

NOW = 1_800_000_000.0
DAY = 86400.0

SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    title TEXT,
    display_name TEXT,
    source TEXT NOT NULL,
    started_at REAL NOT NULL,
    last_activity_at REAL,
    message_count INTEGER DEFAULT 0
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    _compressed_summary INTEGER NOT NULL DEFAULT 0
);
"""

# (id, title, display_name, source, started_at, last_activity_at, message_count)
SESSIONS = [
    ("s-recent-local", "最近的一次", None, "local", NOW - 7200, NOW - 3600, 9),
    ("s-input-gone", "来源缺失", None, "local", NOW - 3 * DAY, None, 3),
    ("s-weixin", None, "微信来的", "weixin", NOW - 4 * DAY, NOW - 2 * DAY, 5),
    ("s-gui", "桌面新窗", None, "gui", NOW - DAY, NOW - 600, 0),
    ("s-cron", "定时任务", None, "cron", NOW - DAY, NOW - 300, 4),
    ("s-subagent", "派生子任务", None, "subagent", NOW - DAY, NOW - 200, 6),
    ("s-old", "30 天前", None, "local", NOW - 31 * DAY, NOW - 30 * DAY, 8),
    ("s-old-null", "更早且无活动时间", None, "local", NOW - 20 * DAY, None, 2),
    ("s-future", "时钟漂移", None, "local", NOW + 10 * DAY, NOW + 10 * DAY, 1),
]

# (session_id, role, active, _compressed_summary)
MESSAGES = [
    ("s-recent-local", "user", 1, 0),
    ("s-recent-local", "user", 1, 0),
    ("s-recent-local", "user", 0, 0),          # 被移出上下文，不算
    ("s-recent-local", "user", 1, 1),          # 压缩占位行，不算
    ("s-recent-local", "assistant", 1, 0),
    ("s-recent-local", "tool", 1, 0),
]


def build_database(path: Path, sessions=SESSIONS, messages=MESSAGES) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    conn.executemany(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)", sessions
    )
    conn.executemany(
        "INSERT INTO messages (session_id, role, active, _compressed_summary) "
        "VALUES (?, ?, ?, ?)",
        messages,
    )
    conn.commit()
    conn.close()


class ListSessionsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "state.db"
        build_database(self.db_path)

    def ids(self, **kwargs):
        kwargs.setdefault("db_path", self.db_path)
        kwargs.setdefault("now", NOW)
        return [session.id for session in db.list_sessions(**kwargs)]

    def test_excludes_cron_and_subagent(self):
        ids = self.ids(days=7)
        self.assertNotIn("s-cron", ids)
        self.assertNotIn("s-subagent", ids)

    def test_keeps_user_sources_including_gui(self):
        ids = self.ids(days=7)
        self.assertIn("s-recent-local", ids)
        self.assertIn("s-weixin", ids)
        self.assertIn("s-gui", ids)

    def test_window_uses_last_activity(self):
        self.assertNotIn("s-old", self.ids(days=7))
        self.assertIn("s-old", self.ids(days=60))

    def test_falls_back_to_started_at_when_activity_missing(self):
        ids = self.ids(days=7)
        self.assertIn("s-input-gone", ids)
        self.assertNotIn("s-old-null", ids)

    def test_ordered_by_activity_desc(self):
        ids = self.ids(days=7)
        self.assertEqual(ids[0], "s-gui")

    def test_future_timestamp_is_outside_the_window(self):
        self.assertNotIn("s-future", self.ids(days=7))

    def test_user_message_count_ignores_other_roles_and_inactive_rows(self):
        sessions = {
            session.id: session
            for session in db.list_sessions(db_path=self.db_path, now=NOW)
        }
        self.assertEqual(sessions["s-recent-local"].user_message_count, 2)
        self.assertEqual(sessions["s-recent-local"].message_count, 9)

    def test_label_prefers_title_then_display_name(self):
        sessions = {
            session.id: session
            for session in db.list_sessions(db_path=self.db_path, now=NOW)
        }
        self.assertEqual(sessions["s-recent-local"].label, "最近的一次")
        self.assertEqual(sessions["s-weixin"].label, "微信来的")
        self.assertEqual(sessions["s-gui"].label, "桌面新窗")

    def test_empty_exclude_sources_returns_everything(self):
        ids = self.ids(days=7, exclude_sources=())
        self.assertIn("s-cron", ids)
        self.assertIn("s-subagent", ids)

    def test_days_must_be_positive(self):
        with self.assertRaises(ValueError):
            db.list_sessions(days=0, db_path=self.db_path, now=NOW)


class ConnectionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "state.db"
        build_database(self.db_path)

    def test_connection_rejects_writes(self):
        conn = db.connect(self.db_path)
        self.addCleanup(conn.close)
        with self.assertRaises(sqlite3.Error):
            conn.execute("DELETE FROM sessions")

    def test_missing_database_raises(self):
        with self.assertRaises(db.StateDBError):
            db.connect(Path(self._tmp.name) / "nope.db")

    def test_missing_column_raises_instead_of_silently_returning_rows(self):
        broken = Path(self._tmp.name) / "broken.db"
        conn = sqlite3.connect(str(broken))
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, title TEXT, source TEXT, started_at REAL
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, active INTEGER
            );
            """
        )
        conn.close()
        with self.assertRaises(db.StateDBError):
            db.list_sessions(db_path=broken, now=NOW)


class HermesHomeTest(unittest.TestCase):
    """state.db 位置解析：HERMES_HOME 优先，其次平台默认。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "custom-hermes-home"
        self.home.mkdir()
        build_database(self.home / "state.db")

    def test_env_var_selects_the_database(self):
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)}):
            self.assertEqual(db.hermes_home(), self.home)
            self.assertEqual(db.default_db_path(), self.home / "state.db")
            # 不传 db_path 时，list_sessions 应该读到这个库
            ids = [row.id for row in db.list_sessions(days=7, now=NOW)]
            self.assertIn("s-recent-local", ids)

    def test_runtime_home_override_wins_over_env_var(self):
        fake = types.ModuleType("hermes_constants")
        fake.get_hermes_home = lambda: self.home
        with mock.patch.dict(sys.modules, {"hermes_constants": fake}), mock.patch.dict(
            os.environ, {"HERMES_HOME": str(self.home / "nope")}
        ):
            self.assertEqual(db.hermes_home(), self.home)

    def test_tilde_in_env_var_is_expanded(self):
        with mock.patch.dict(os.environ, {"HERMES_HOME": "~/somewhere"}):
            self.assertEqual(db.hermes_home(), Path("~/somewhere").expanduser())

    @unittest.skipIf(sys.platform == "win32", "平台默认值在 Windows 上是 LOCALAPPDATA")
    def test_falls_back_to_dot_hermes_without_env_var(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(db.hermes_home(), Path("~/.hermes").expanduser())

    def test_explicit_path_wins_over_env_var(self):
        explicit = Path(self._tmp.name) / "explicit.db"
        build_database(explicit)
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home / "nope")}):
            ids = [row.id for row in db.list_sessions(days=7, now=NOW, db_path=explicit)]
            self.assertIn("s-recent-local", ids)


if __name__ == "__main__":
    unittest.main()
