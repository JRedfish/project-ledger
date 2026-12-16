"""稳态归类测试：项目表已有内容时，逐条判断四个出口。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ledger import classify, store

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


def build_db(path: Path, session_id: str = "s1", title: str = "北京培训住宿") -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO sessions VALUES (?, ?, NULL, 'local', ?, ?, 1)",
        (session_id, title, NOW - 100, NOW),
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp, active, _compressed_summary) "
        "VALUES (?, 'user', '对比北京培训住宿酒店', ?, 1, 0)",
        (session_id, NOW - 50),
    )
    conn.commit()
    conn.close()


class FakeClient:
    def __init__(self, payload):
        self.payload = payload
        self.prompts = []

    def __call__(self, prompt, system=None, max_tokens=2000):
        self.prompts.append(prompt)
        return json.dumps(self.payload, ensure_ascii=False)


class SteadyClassifyTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db_path = root / "state.db"
        self.store = store.Store(root / "data").ensure()
        build_db(self.db_path)
        self.store.write_summary("s1", "对比北京培训住宿的酒店 A、B、C，尚未定。", 1)

    def add_project(self, slug="beijing-training-housing", name="北京培训住宿比选", readme="## 最新进展\n正在对比酒店。"):
        self.store.upsert_project(slug, name)
        self.store.ensure_project_files(slug)
        self.store.write_readme(slug, readme)

    def test_existing_project_classification_applies(self):
        self.add_project()
        client = FakeClient(
            {
                "action": "existing",
                "project": "beijing-training-housing",
                "confidence": 0.92,
                "reason": "同一住宿比选",
            }
        )
        decision = classify.classify_session(
            "s1", store_obj=self.store, client=client, db_path=self.db_path
        )
        self.assertTrue(decision.applied)
        entry = self.store.get_session("s1")
        self.assertEqual(entry.bucket, "project")
        self.assertEqual(entry.project, "beijing-training-housing")
        self.assertIn("beijing-training-housing", client.prompts[0])

    def test_low_confidence_goes_to_pending(self):
        self.add_project()
        client = FakeClient(
            {
                "action": "existing",
                "project": "beijing-training-housing",
                "confidence": 0.45,
                "reason": "有点像",
            }
        )
        decision = classify.classify_session(
            "s1", store_obj=self.store, client=client, db_path=self.db_path
        )
        self.assertEqual(decision.action, "pending")
        entry = self.store.get_session("s1")
        self.assertEqual(entry.bucket, "pending")
        self.assertEqual(entry.project, None)

    def test_new_project_is_created_when_confident(self):
        client = FakeClient(
            {
                "action": "new",
                "project_name": "露营装备清单",
                "project_slug": "camping-gear",
                "confidence": 0.9,
                "reason": "全新的露营准备任务",
            }
        )
        decision = classify.classify_session(
            "s1", store_obj=self.store, client=client, db_path=self.db_path
        )
        self.assertTrue(decision.applied)
        self.assertIsNotNone(self.store.get_project("camping-gear"))
        self.assertTrue((self.store.project_dir("camping-gear") / "README.md").exists() is False)
        self.assertEqual(self.store.get_session("s1").project, "camping-gear")

    def test_one_off_is_recorded(self):
        client = FakeClient(
            {"action": "one_off", "confidence": 0.86, "reason": "只是一次性问答"}
        )
        decision = classify.classify_session(
            "s1", store_obj=self.store, client=client, db_path=self.db_path
        )
        self.assertEqual(decision.action, "one_off")
        self.assertEqual(self.store.get_session("s1").bucket, "one_off")

    def test_manual_session_is_never_overwritten(self):
        self.add_project()
        self.add_project("other-project", "另一个项目")
        self.store.upsert_session(
            store.SessionEntry(
                session_id="s1",
                bucket="project",
                project="other-project",
                confidence=1.0,
                reason="用户手动指定",
                manual=True,
            )
        )
        client = FakeClient(
            {
                "action": "existing",
                "project": "beijing-training-housing",
                "confidence": 0.99,
                "reason": "模型想搬走",
            }
        )
        decision = classify.classify_session(
            "s1", store_obj=self.store, client=client, db_path=self.db_path
        )
        self.assertFalse(decision.applied)
        self.assertIn("手改", decision.message)
        self.assertEqual(self.store.get_session("s1").project, "other-project")

    def test_topic_drift_only_warns_and_does_not_move(self):
        self.add_project()
        self.add_project("other-project", "另一个项目")
        self.store.upsert_session(
            store.SessionEntry(
                session_id="s1", bucket="project", project="other-project", confidence=0.9
            )
        )
        client = FakeClient(
            {
                "action": "existing",
                "project": "beijing-training-housing",
                "confidence": 0.95,
                "reason": "主题漂移",
            }
        )
        decision = classify.classify_session(
            "s1", store_obj=self.store, client=client, db_path=self.db_path
        )
        self.assertFalse(decision.applied)
        self.assertTrue(decision.drift)
        self.assertEqual(self.store.get_session("s1").project, "other-project")

    def test_unknown_slug_falls_back_to_pending(self):
        self.add_project()
        client = FakeClient(
            {
                "action": "existing",
                "project": "ghost-project",
                "confidence": 0.9,
                "reason": "不存在的项目",
            }
        )
        decision = classify.classify_session(
            "s1", store_obj=self.store, client=client, db_path=self.db_path
        )
        self.assertEqual(decision.action, "pending")
        self.assertEqual(self.store.get_session("s1").bucket, "pending")

    def test_candidate_selection_prefers_keyword_match(self):
        self.add_project(
            "beijing-training-housing", "北京培训住宿比选", "酒店 住宿 北京 培训 预算"
        )
        self.add_project("xiaohongshu-rental", "小红书租房", "租房 笔记 房东 配图")
        candidates = classify.select_candidates(
            "北京培训住宿 酒店 对比", self.store.projects(), self.store
        )
        self.assertEqual(candidates[0].slug, "beijing-training-housing")


if __name__ == "__main__":
    unittest.main()
