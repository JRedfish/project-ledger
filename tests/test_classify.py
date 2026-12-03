"""classify.py 的离线测试：注入假 client，不联网。"""

from __future__ import annotations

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


def build_db(path: Path, sessions) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    for index, session_id in enumerate(sessions):
        conn.execute(
            "INSERT INTO sessions VALUES (?, ?, NULL, 'local', ?, ?, 1)",
            (session_id, "会话 " + session_id, NOW - 100 + index, NOW),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active, _compressed_summary) "
            "VALUES (?, 'user', '内容', ?, 1, 0)",
            (session_id, NOW - 100 + index),
        )
    conn.commit()
    conn.close()


class FakeClient:
    def __init__(self, payload_text: str) -> None:
        self.payload_text = payload_text
        self.prompts = []
        self.budgets = []

    def __call__(self, prompt, system=None, max_tokens=2000):
        self.prompts.append(prompt)
        self.budgets.append(max_tokens)
        return self.payload_text


class SlugTest(unittest.TestCase):
    def test_valid_slug_is_untouched(self):
        self.assertEqual(
            classify.sanitize_slug("beijing-training-housing", "x"), ("beijing-training-housing", False)
        )

    def test_uppercase_and_spaces_are_fixed(self):
        self.assertEqual(
            classify.sanitize_slug("Beijing Training Housing", "x"),
            ("beijing-training-housing", True),
        )

    def test_chinese_falls_back(self):
        self.assertEqual(classify.sanitize_slug("北京培训住宿", "project-1"), ("project-1", True))

    def test_empty_falls_back(self):
        self.assertEqual(classify.sanitize_slug("", "project-2"), ("project-2", True))


class ParseTest(unittest.TestCase):
    def parse(self, payload):
        return classify.parse_clustering(payload, ["s1", "s2", "s3"])

    def test_basic_grouping(self):
        result = self.parse(
            {
                "projects": [
                    {
                        "name": "住宿",
                        "slug": "housing",
                        "tags": ["work"],
                        "sessions": [
                            {"session_id": "s1", "confidence": 0.9, "reason": "同一件事"},
                            {"session_id": "s2", "confidence": 0.85},
                        ],
                    }
                ],
                "one_off": [],
                "pending": [],
            }
        )
        self.assertEqual(len(result.projects), 1)
        self.assertEqual(len(result.projects[0].members), 2)
        self.assertAlmostEqual(result.projects[0].average_confidence, 0.875)

    def test_duplicate_session_keeps_first_and_warns(self):
        result = self.parse(
            {
                "projects": [
                    {"name": "A", "slug": "a", "sessions": [{"session_id": "s1", "confidence": 0.9}]},
                    {"name": "B", "slug": "b", "sessions": [{"session_id": "s1", "confidence": 0.5}]},
                ]
            }
        )
        self.assertEqual([m.session_id for p in result.projects for m in p.members], ["s1"])
        self.assertEqual(result.projects[0].name, "A")
        self.assertTrue(any("重复" in warning for warning in result.warnings))

    def test_unknown_session_is_dropped(self):
        result = self.parse(
            {"projects": [{"name": "A", "slug": "a", "sessions": [{"session_id": "ghost"}]}]}
        )
        self.assertEqual(result.projects, [])
        self.assertTrue(any("不在本次列表" in warning for warning in result.warnings))

    def test_missing_sessions_go_to_pending(self):
        result = self.parse(
            {"projects": [{"name": "A", "slug": "a", "sessions": [{"session_id": "s1"}]}]}
        )
        pending = sorted(member.session_id for member in result.pending)
        self.assertEqual(pending, ["s2", "s3"])
        self.assertTrue(all(member.confidence == 0.0 for member in result.pending))

    def test_project_without_name_is_skipped(self):
        result = self.parse(
            {"projects": [{"slug": "a", "sessions": [{"session_id": "s1"}]}]}
        )
        self.assertEqual(result.projects, [])
        self.assertTrue(any("没有名字" in warning for warning in result.warnings))

    def test_empty_project_is_removed(self):
        result = self.parse({"projects": [{"name": "空", "slug": "empty", "sessions": []}]})
        self.assertEqual(result.projects, [])

    def test_invalid_slug_is_replaced_with_fallback(self):
        result = self.parse(
            {
                "projects": [
                    {"name": "住宿", "slug": "北京住宿", "sessions": [{"session_id": "s1"}]}
                ]
            }
        )
        self.assertEqual(result.projects[0].slug, "project-1")
        self.assertTrue(any("slug" in warning for warning in result.warnings))

    def test_confidence_is_clamped(self):
        result = self.parse(
            {
                "projects": [
                    {"name": "A", "slug": "a", "sessions": [
                        {"session_id": "s1", "confidence": 1.7},
                        {"session_id": "s2", "confidence": -3},
                    ]}
                ]
            }
        )
        values = sorted(member.confidence for member in result.projects[0].members)
        self.assertEqual(values, [0.0, 1.0])


class ClusterTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "state.db"
        build_db(self.db_path, ["s1", "s2"])
        self.store = store.Store(self.root / "data").ensure()
        for session_id in ("s1", "s2"):
            self.store.write_summary(session_id, "摘要 " + session_id, 1, mode="single")

    def test_prompt_contains_every_session(self):
        client = FakeClient('{"projects": [], "one_off": [], "pending": []}')
        classify.cluster(store_obj=self.store, client=client, db_path=self.db_path, now=NOW)
        self.assertIn("id: s1", client.prompts[0])
        self.assertIn("id: s2", client.prompts[0])
        self.assertIn("摘要 s1", client.prompts[0])
        self.assertEqual(client.budgets, [classify.MAX_TOKENS])

    def test_result_is_parsed_and_nothing_is_written(self):
        before = (self.store.root / "index.json").read_bytes()
        payload = (
            '{"projects": [{"name": "测试项目", "slug": "test-project", '
            '"sessions": [{"session_id": "s1", "confidence": 0.95}]}], '
            '"one_off": [], "pending": []}'
        )
        result = classify.cluster(
            store_obj=self.store, client=FakeClient(payload), db_path=self.db_path, now=NOW
        )
        self.assertEqual(result.projects[0].name, "测试项目")
        self.assertEqual([m.session_id for m in result.pending], ["s2"])
        self.assertEqual(before, (self.store.root / "index.json").read_bytes())

    def test_sessions_without_summaries_are_reported(self):
        self.db_path.unlink()  # 重建一个多一条会话的库
        build_db(self.db_path, ["s1", "s2", "s3"])
        client = FakeClient('{"projects": [], "one_off": [], "pending": []}')
        result = classify.cluster(
            store_obj=self.store, client=client, db_path=self.db_path, now=NOW
        )
        self.assertTrue(any("没有摘要" in warning for warning in result.warnings))
        self.assertNotIn("id: s3", client.prompts[0])


class PayloadTest(unittest.TestCase):
    def test_round_trip_keeps_names_slugs_and_members(self):
        payload = {
            "projects": [
                {
                    "name": "A",
                    "slug": "a",
                    "sessions": [{"session_id": "s1", "confidence": 0.9, "reason": "r"}],
                }
            ],
            "one_off": [{"session_id": "s2", "reason": "x"}],
            "pending": [],
        }
        result = classify.from_payload(payload)
        again = classify.to_payload(result)
        self.assertEqual(again["projects"][0]["name"], "A")
        self.assertEqual(again["projects"][0]["slug"], "a")
        self.assertEqual(classify.from_payload(again).assigned_ids, ["s1", "s2"])


class WriteTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store = store.Store(self.root / "data").ensure()

    def make(self, projects, one_off=(), pending=()):
        return classify.ClusteringResult(
            projects=[
                classify.ProjectProposal(
                    name=name,
                    slug=slug,
                    members=[classify.Member(session_id=s, confidence=c) for s, c in members],
                )
                for name, slug, members in projects
            ],
            one_off=[classify.Member(session_id=s) for s in one_off],
            pending=[classify.Member(session_id=s) for s in pending],
        )

    def test_writes_projects_sessions_and_project_dirs(self):
        result = self.make(
            [("住宿", "housing", [("s1", 0.9), ("s2", 0.8)])],
            one_off=["s3"],
            pending=["s4"],
        )
        written = classify.apply_to_store(result, self.store)
        self.assertEqual(written.projects, 1)
        self.assertEqual(written.assigned, 2)
        self.assertEqual(written.one_off, 1)
        self.assertEqual(written.pending, 1)
        self.assertEqual(self.store.get_project("housing").name, "住宿")
        self.assertEqual(self.store.get_session("s1").project, "housing")
        self.assertEqual(self.store.get_session("s3").bucket, "one_off")
        self.assertEqual(self.store.get_session("s4").bucket, "pending")
        self.assertTrue((self.root / "data" / "housing" / "notes.md").is_file())

    def test_tags_are_empty_in_v1(self):
        result = self.make([("住宿", "housing", [("s1", 0.9)])])
        classify.apply_to_store(result, self.store)
        self.assertEqual(self.store.get_project("housing").tags, [])

    def test_manual_assignment_wins_and_is_marked(self):
        result = self.make(
            [("住宿", "housing", [("s1", 0.9)])], pending=["s2"]
        )
        written = classify.apply_to_store(result, self.store, {"s2": "housing"})
        session = self.store.get_session("s2")
        self.assertEqual(session.project, "housing")
        self.assertTrue(session.manual)
        self.assertEqual(written.manual, 1)
        self.assertEqual(written.pending, 0)

    def test_manual_assignment_moves_session_out_of_auto_project(self):
        result = self.make(
            [("A", "a", [("s1", 0.9)]), ("B", "b", [("s2", 0.9)])]
        )
        classify.apply_to_store(result, self.store, {"s2": "a"})
        self.assertEqual(self.store.get_session("s2").project, "a")
        self.assertEqual(self.store.get_session("s2").manual, True)
        self.assertEqual(len(self.store.sessions_of("b")), 0)

    def test_unknown_manual_target_raises(self):
        result = self.make([("住宿", "housing", [("s1", 0.9)])])
        with self.assertRaises(ValueError):
            classify.apply_to_store(result, self.store, {"s1": "nope"})

    def test_duplicate_slugs_get_suffix(self):
        result = self.make(
            [("A", "same", [("s1", 0.9)]), ("B", "same", [("s2", 0.9)])]
        )
        classify.apply_to_store(result, self.store)
        slugs = sorted(project.slug for project in self.store.projects())
        self.assertEqual(slugs, ["same", "same-2"])

    def test_low_confidence_member_goes_to_pending(self):
        result = self.make([("住宿", "housing", [("s1", 0.9), ("s2", 0.6)])])
        written = classify.apply_to_store(result, self.store)
        self.assertEqual(self.store.get_session("s1").bucket, "project")
        low = self.store.get_session("s2")
        self.assertEqual(low.bucket, "pending")
        self.assertEqual(low.project, None)
        self.assertIn("低于", low.reason)
        self.assertEqual(written.assigned, 1)
        self.assertEqual(written.pending, 1)

    def test_manual_assignment_overrides_the_confidence_gate(self):
        result = self.make([("住宿", "housing", [("s1", 0.9)])], pending=["s2"])
        classify.apply_to_store(result, self.store, {"s2": "housing"})
        self.assertEqual(self.store.get_session("s2").project, "housing")

    def test_manual_assignment_survives_automatic_rerun(self):
        result = self.make([("住宿", "housing", [("s1", 0.9)])], pending=["s2"])
        classify.apply_to_store(result, self.store, {"s2": "housing"})

        second = self.make([("住宿", "housing", [("s1", 0.9)])], one_off=["s2"])
        with self.assertRaises(store.ManualOverride):
            classify.apply_to_store(second, self.store)
        self.assertEqual(self.store.get_session("s2").project, "housing")


class AssignTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "state.db"
        build_db(self.db_path, ["s1", "s2"])
        self.store = store.Store(self.root / "data").ensure()
        self.store.upsert_project("housing", "住宿比选")
        self.store.upsert_project("other", "另一个项目")
        self.store.upsert_session(
            store.SessionEntry(session_id="s1", bucket="pending", confidence=0.6)
        )
        self.store.upsert_session(
            store.SessionEntry(session_id="s2", bucket="pending")
        )

    def test_moves_one_session_and_marks_manual(self):
        before, after = classify.assign_session(
            "s1", "housing", self.store, db_path=self.db_path
        )
        self.assertEqual(before.bucket, "pending")
        session = self.store.get_session("s1")
        self.assertEqual(session.project, "housing")
        self.assertTrue(session.manual)
        self.assertEqual(session.confidence, 1.0)
        self.assertEqual(session.reason, "用户手动指定")
        # 其它会话不受影响
        self.assertEqual(self.store.get_session("s2").bucket, "pending")

    def test_unknown_slug_raises(self):
        with self.assertRaises(ValueError):
            classify.assign_session("s1", "nope", self.store, db_path=self.db_path)

    def test_can_reassign_an_already_manual_session(self):
        classify.assign_session("s1", "housing", self.store, db_path=self.db_path)
        classify.assign_session("s1", "other", self.store, db_path=self.db_path)
        self.assertEqual(self.store.get_session("s1").project, "other")

    def test_last_activity_is_filled_from_state_db(self):
        classify.assign_session("s1", "housing", self.store, db_path=self.db_path)
        self.assertTrue(self.store.get_session("s1").last_activity_at)


if __name__ == "__main__":
    unittest.main()
