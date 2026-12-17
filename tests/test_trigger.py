"""触发与每日校对的离线测试：用临时 sqlite 和假 client，不联网。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ledger import classify, store, summarize, trigger

NOW = 1_800_000_000.0

SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, title TEXT, display_name TEXT, source TEXT NOT NULL,
    started_at REAL NOT NULL, last_activity_at REAL, message_count INTEGER DEFAULT 0
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
    content TEXT, timestamp REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1,
    _compressed_summary INTEGER NOT NULL DEFAULT 0
);
"""


def build_db(
    path: Path,
    user_count: int,
    title: str = "北京培训住宿",
    last_activity: float = NOW,
    message_text: str = "请对比酒店选项",
) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO sessions VALUES (?, ?, NULL, 'local', ?, ?, ?)",
        ("s1", title, NOW - 500, last_activity, user_count * 2),
    )
    for index in range(user_count):
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active, _compressed_summary) "
            "VALUES ('s1', 'user', ?, ?, 1, 0)",
            ("{} {}".format(message_text, index + 1), NOW - 400 + index * 2),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active, _compressed_summary) "
            "VALUES ('s1', 'assistant', ?, ?, 1, 0)",
            ("好的，继续比较。", NOW - 399 + index * 2),
        )
    conn.commit()
    conn.close()


def add_user_messages(path: Path, count: int, last_activity: float = NOW) -> None:
    conn = sqlite3.connect(str(path))
    for index in range(count):
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active, _compressed_summary) "
            "VALUES ('s1', 'user', ?, ?, 1, 0)",
            ("再补充一条信息 {}".format(index + 1), last_activity - 1),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active, _compressed_summary) "
            "VALUES ('s1', 'assistant', '收到。', ?, 1, 0)",
            (last_activity,),
        )
    conn.execute(
        "UPDATE sessions SET last_activity_at = ?, message_count = message_count + ? WHERE id = 's1'",
        (last_activity, count * 2),
    )
    conn.commit()
    conn.close()


class RoutedClient:
    """按 system prompt 分辨摘要和归类，返回各自的内容。"""

    def __init__(self) -> None:
        self.summary_calls = 0
        self.classify_calls = 0
        self.page_calls = 0
        self.classify_payload = {
            "action": "existing",
            "project": "beijing-training-housing",
            "confidence": 0.92,
            "reason": "同一住宿比选",
        }

    def __call__(self, prompt, system=None, max_tokens=2000):
        if system == classify.STEADY_SYSTEM_PROMPT:
            self.classify_calls += 1
            return json.dumps(self.classify_payload, ensure_ascii=False)
        if system == summarize.PROJECT_SYSTEM_PROMPT:
            self.page_calls += 1
            return json.dumps(
                {
                    "latest_progress": "11-16 对比酒店选项，尚未定。",
                    "current_stage": "比选中",
                    "decisions": ["11-16 开始对比酒店"],
                    "next_steps": ["等确认最终选项"],
                },
                ensure_ascii=False,
            )
        self.summary_calls += 1
        return "会话摘要第{}次。".format(self.summary_calls)


class TriggerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db_path = root / "state.db"
        self.store = store.Store(root / "data").ensure()
        self.store.upsert_project("beijing-training-housing", "北京培训住宿比选")
        self.store.ensure_project_files("beijing-training-housing")
        self.store.write_readme("beijing-training-housing", "酒店 住宿 北京 培训")
        self.client = RoutedClient()

    def run_turn(self, **kwargs):
        return trigger.on_turn(
            "s1",
            store_obj=self.store,
            db_path=self.db_path,
            now=NOW,
            summary_client=self.client,
            classify_client=self.client,
            page_client=self.client,
        )

    def test_before_third_user_message_nothing_runs(self):
        build_db(self.db_path, 2)
        result = self.run_turn()
        self.assertEqual(result.summary, "skipped")
        self.assertIsNone(self.store.read_summary("s1"))
        self.assertEqual(self.client.summary_calls, 0)
        self.assertEqual(self.client.classify_calls, 0)

    def test_third_user_message_summarizes_and_classifies(self):
        build_db(self.db_path, 3)
        result = self.run_turn()
        self.assertEqual(result.summary, "generated")
        self.assertEqual(result.classification, "applied")
        self.assertEqual(self.store.read_summary("s1")["user_messages_covered"], 3)
        self.assertEqual(self.store.get_session("s1").project, "beijing-training-housing")
        self.assertEqual(self.client.summary_calls, 1)
        self.assertEqual(self.client.classify_calls, 1)

    def test_third_turn_auto_refreshes_project_page(self):
        build_db(self.db_path, 3)
        notes_path = self.store.notes_path("beijing-training-housing")
        notes_path.write_text("手写笔记，不要覆盖", encoding="utf-8")
        result = self.run_turn()
        self.assertEqual(result.summary, "generated")
        self.assertEqual(self.client.page_calls, 1)
        readme = self.store.read_readme("beijing-training-housing") or ""
        self.assertIn("## 最新进展", readme)
        self.assertIn("11-16 对比酒店选项", readme)
        self.assertEqual(notes_path.read_text(encoding="utf-8"), "手写笔记，不要覆盖")

    def test_eighth_user_message_refreshes_summary(self):
        build_db(self.db_path, 3)
        self.run_turn()
        add_user_messages(self.db_path, 5)
        result = self.run_turn()
        self.assertEqual(result.summary, "generated")
        self.assertEqual(self.store.read_summary("s1")["user_messages_covered"], 8)
        self.assertEqual(self.client.summary_calls, 2)

    def test_restart_does_not_retrigger_without_new_messages(self):
        build_db(self.db_path, 3)
        self.run_turn()
        fresh_store = store.Store(self.store.root)
        result = trigger.on_turn(
            "s1",
            store_obj=fresh_store,
            db_path=self.db_path,
            now=NOW,
            summary_client=self.client,
            classify_client=self.client,
            page_client=self.client,
        )
        self.assertEqual(result.summary, "skipped")
        self.assertEqual(self.client.summary_calls, 1)
        self.assertEqual(self.client.classify_calls, 1)
        self.assertEqual(self.client.page_calls, 1)

    def test_existing_summary_without_assignment_is_classified(self):
        build_db(self.db_path, 3)
        summarize.summarize_session(
            "s1", store_obj=self.store, client=self.client, db_path=self.db_path, retry_delays=()
        )
        self.assertIsNone(self.store.get_session("s1"))
        result = self.run_turn()
        self.assertEqual(result.summary, "skipped")
        self.assertEqual(result.classification, "applied")
        self.assertEqual(self.store.get_session("s1").project, "beijing-training-housing")

    def test_idle_refresh_after_ten_minutes(self):
        build_db(self.db_path, 3)
        self.run_turn()
        add_user_messages(self.db_path, 1, last_activity=NOW - 700)
        results = trigger.tick_idle(
            store_obj=self.store,
            db_path=self.db_path,
            now=NOW,
            idle_minutes=10,
            summary_client=self.client,
            classify_client=self.client,
            page_client=self.client,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(self.store.read_summary("s1")["user_messages_covered"], 4)

    def test_hook_payload_extracts_session_id(self):
        build_db(self.db_path, 3)
        payload = {"hook_event_name": "post_llm_call", "session_id": "s1", "extra": {}}
        trigger.handle_hook_payload(
            payload,
            store_obj=self.store,
            db_path=self.db_path,
            now=NOW,
            summary_client=self.client,
            classify_client=self.client,
            page_client=self.client,
        )
        self.assertIsNotNone(self.store.read_summary("s1"))

    def test_daily_fallback_marks_short_untasked_session_one_off(self):
        build_db(self.db_path, 2, title="今天天气怎么样", message_text="今天天气怎么样")
        result = trigger.daily_reconcile(
            store_obj=self.store,
            db_path=self.db_path,
            now=NOW,
            summary_client=self.client,
            classify_client=self.client,
        )
        self.assertEqual(result.one_off, 1)
        self.assertEqual(self.store.get_session("s1").bucket, "one_off")

    def test_daily_fallback_keeps_short_task_session_pending(self):
        build_db(self.db_path, 2, title="分析销售数据")
        result = trigger.daily_reconcile(
            store_obj=self.store,
            db_path=self.db_path,
            now=NOW,
            summary_client=self.client,
            classify_client=self.client,
        )
        self.assertEqual(result.one_off, 0)
        self.assertEqual(self.store.get_session("s1").bucket, "pending")


if __name__ == "__main__":
    unittest.main()
