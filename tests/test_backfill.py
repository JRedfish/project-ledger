"""backfill.py 的离线测试：临时 sqlite + 假 client，不联网、不碰真实台账。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from ledger import backfill, classify, store, summarize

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


def build_db(path: Path, sessions) -> None:
    """sessions: [(session_id, title), ...]；每条 2 条用户消息 + 2 条助手回复。"""

    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    for index, (session_id, title) in enumerate(sessions):
        conn.execute(
            "INSERT INTO sessions VALUES (?, ?, NULL, 'local', ?, ?, 4)",
            (session_id, title, NOW - 300 + index, NOW - 60 + index),
        )
        for turn in range(2):
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, active, _compressed_summary) "
                "VALUES (?, 'user', ?, ?, 1, 0)",
                (session_id, "{} 第 {} 条".format(title, turn + 1), NOW - 200 + turn * 2),
            )
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, active, _compressed_summary) "
                "VALUES (?, 'assistant', '好，继续。', ?, 1, 0)",
                (session_id, NOW - 199 + turn * 2),
            )
    conn.commit()
    conn.close()


class RoutedClient:
    """按 system prompt 分辨摘要 / 聚类 / 稳态归类 / 项目页。"""

    def __init__(self, session_ids):
        self.session_ids = list(session_ids)
        self.summary_calls = 0
        self.cluster_calls = 0
        self.steady_calls = 0
        self.page_calls = 0

    def __call__(self, prompt, system=None, max_tokens=2000):
        if system == classify.SYSTEM_PROMPT:
            self.cluster_calls += 1
            return json.dumps(
                {
                    "projects": [
                        {
                            "name": "北京培训住宿",
                            "slug": "beijing-housing",
                            "sessions": [
                                {"session_id": sid, "confidence": 0.92, "reason": "同一件事"}
                                for sid in self.session_ids
                            ],
                        }
                    ],
                    "one_off": [],
                    "pending": [],
                },
                ensure_ascii=False,
            )
        if system == classify.STEADY_SYSTEM_PROMPT:
            self.steady_calls += 1
            return json.dumps(
                {
                    "action": "existing",
                    "project": "housing",
                    "confidence": 0.9,
                    "reason": "同一住宿比选",
                },
                ensure_ascii=False,
            )
        if system == summarize.PROJECT_SYSTEM_PROMPT:
            self.page_calls += 1
            return json.dumps(
                {
                    "latest_progress": "已对比两家酒店。",
                    "current_stage": "比选中",
                    "decisions": ["先排除太远的"],
                    "next_steps": ["等最终报价"],
                },
                ensure_ascii=False,
            )
        self.summary_calls += 1
        return "这是会话摘要。"


class BackfillTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db_path = root / "state.db"
        build_db(self.db_path, [("s1", "北京培训住宿"), ("s2", "酒店比选")])
        self.store = store.Store(root / "HermesProjects").ensure()
        self.client = RoutedClient(["s1", "s2"])

    def test_plan_counts_calls_without_calling_model(self):
        plan = backfill.plan_backfill(
            days=7, store_obj=self.store, db_path=self.db_path, now=NOW
        )
        self.assertTrue(plan["needed"])
        self.assertEqual(plan["sessions"], 2)
        self.assertEqual(plan["to_summarize"], 2)
        self.assertEqual(plan["summary_calls"], 2)
        self.assertEqual(plan["classify_mode"], "cluster")
        self.assertEqual(plan["classify_calls"], 1)
        self.assertIsNone(plan["page_calls"])
        self.assertEqual(plan["total_calls"], 3)
        self.assertEqual(self.client.summary_calls + self.client.cluster_calls, 0)

    def test_run_backfill_fresh_install_summarizes_clusters_and_pages(self):
        state = backfill.run_backfill(
            days=7,
            store_obj=self.store,
            db_path=self.db_path,
            now=NOW,
            summary_client=self.client,
            classify_client=self.client,
            page_client=self.client,
        )
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["summary_done"], 2)
        self.assertEqual(state["classified"], 2)
        self.assertEqual(state["pages"], 1)
        self.assertEqual(state["errors"], [])
        self.assertEqual(self.client.summary_calls, 2)
        self.assertEqual(self.client.cluster_calls, 1)
        self.assertEqual(self.client.steady_calls, 0)
        self.assertEqual(self.client.page_calls, 1)

        projects = self.store.projects()
        self.assertEqual([p.slug for p in projects], ["beijing-housing"])
        self.assertEqual(len(self.store.sessions_of("beijing-housing")), 2)
        readme = self.store.read_readme("beijing-housing") or ""
        self.assertIn("已对比两家酒店", readme)

        info = backfill.backfill_info(store_obj=self.store, days=7, db_path=self.db_path, now=NOW)
        self.assertEqual(info["state"]["status"], "done")
        self.assertFalse(info["show"])
        self.assertFalse(info["plan"]["needed"])

    def test_existing_projects_take_steady_classify_path(self):
        self.store.upsert_project("housing", "培训住宿")
        state = backfill.run_backfill(
            days=7,
            store_obj=self.store,
            db_path=self.db_path,
            now=NOW,
            summary_client=self.client,
            classify_client=self.client,
            page_client=self.client,
        )
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["classified"], 2)
        self.assertEqual(self.client.steady_calls, 2)
        self.assertEqual(self.client.cluster_calls, 0)
        self.assertEqual(len(self.store.sessions_of("housing")), 2)

    def test_dismiss_hides_banner_and_persists(self):
        before = backfill.backfill_info(store_obj=self.store, days=7, db_path=self.db_path, now=NOW)
        self.assertTrue(before["show"])
        backfill.dismiss_backfill(self.store)
        after = backfill.backfill_info(store_obj=self.store, days=7, db_path=self.db_path, now=NOW)
        self.assertFalse(after["show"])
        self.assertTrue(after["state"]["dismissed"])
        self.assertTrue(self.store.read_ui_state()["backfill"]["dismissed"])

    def test_stale_running_state_is_reported_as_interrupted(self):
        self.store.write_ui_state(
            {
                "backfill": {
                    "status": "running",
                    "phase": "summary",
                    "done": 1,
                    "total": 2,
                    "updated_at": store.now_iso(NOW - backfill.STALE_RUNNING_SECONDS - 60),
                }
            }
        )
        info = backfill.backfill_info(store_obj=self.store, days=7, db_path=self.db_path, now=NOW)
        self.assertEqual(info["state"]["status"], "interrupted")
        self.assertFalse(info["running"])
        self.assertTrue(info["show"])

    def test_run_reports_failure_without_raising(self):
        def broken_client(prompt, system=None, max_tokens=2000):
            raise RuntimeError("模型不可用")

        state = backfill.run_backfill(
            days=7,
            store_obj=self.store,
            db_path=self.db_path,
            now=NOW,
            summary_client=broken_client,
            classify_client=broken_client,
            page_client=broken_client,
            retry_delays=(),
        )
        self.assertIn(state["status"], ("done", "failed"))
        # 两条摘要都失败 → 没有可归类的会话，但状态仍是 done（失败数写在 summary_failed）
        self.assertEqual(state["summary_failed"], 2)
        self.assertGreaterEqual(len(state["errors"]), 1)

    def test_missing_state_db_does_not_raise_from_info(self):
        info = backfill.backfill_info(
            store_obj=self.store,
            days=7,
            db_path=Path(self._tmp.name) / "missing.db",
            now=NOW,
        )
        self.assertTrue(info["error"])
        self.assertFalse(info["show"])
        self.assertIsNone(info["plan"])


if __name__ == "__main__":
    unittest.main()
