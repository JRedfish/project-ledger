"""ledger.ui 的行为测试：界面层的聚合与手动操作（不依赖 FastAPI / state.db）。

运行：``python3 -m unittest discover -s tests -v``
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ledger import store, ui

NOW = 1_800_000_000.0


class UiTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "HermesProjects"
        self.store = store.Store(self.root).ensure()
        self.store.upsert_project("housing", "培训住宿", tags=["work"], now=NOW)
        self.store.upsert_project("gis", "GIS 选型", tags=["work"], now=NOW)
        self.store.write_readme("housing", "# 培训住宿\n\n## 最新进展\n11-10：排除 C 酒店。\n")
        self.store.upsert_session(
            store.SessionEntry(
                session_id="s1", bucket="project", project="housing",
                confidence=0.9, manual=False, last_activity_at="2026-11-10T21:40:00+08:00",
            ),
            now=NOW,
        )
        self.store.upsert_session(
            store.SessionEntry(session_id="s2", bucket="pending", last_activity_at="2026-11-09T10:00:00+08:00"),
            now=NOW,
        )
        self.store.upsert_session(
            store.SessionEntry(session_id="s3", bucket="one_off", last_activity_at="2026-11-08T10:00:00+08:00"),
            now=NOW,
        )

    def test_tree_groups_projects_with_sessions_and_bottom_buckets(self):
        tree = ui.build_tree(self.store)
        self.assertEqual([p["slug"] for p in tree["projects"]], ["housing", "gis"])
        housing = tree["projects"][0]
        self.assertEqual(housing["session_count"], 1)
        self.assertEqual(housing["sessions"][0]["session_id"], "s1")
        self.assertEqual(housing["status_label"], "进行中")
        self.assertRegex(housing["updated_text"], r"^\d{2}-\d{2} \d{2}:\d{2}$")
        self.assertEqual([s["session_id"] for s in tree["pending"]["sessions"]], ["s2"])
        self.assertEqual([s["session_id"] for s in tree["one_off"]["sessions"]], ["s3"])
        self.assertEqual(tree["pending"]["label"], "待归类")
        self.assertEqual(tree["one_off"]["label"], "短问答")

    def test_tree_prefers_ledger_display_name_over_native_title(self):
        ui.rename_session(self.store, "s1", "住宿方案（改）")
        tree = ui.build_tree(self.store)
        row = tree["projects"][0]["sessions"][0]
        self.assertEqual(row["title"], "住宿方案（改）")
        self.assertEqual(row["display_name"], "住宿方案（改）")

    def test_project_detail_returns_readme_notes_and_paths(self):
        detail = ui.project_detail(self.store, "housing")
        self.assertIn("排除 C 酒店", detail["readme"])
        self.assertEqual(detail["notes"], "")
        self.assertTrue(detail["readme_path"].endswith("housing/README.md"))
        self.assertEqual(detail["session_count"], 1)

    def test_save_notes_writes_file_without_touching_readme(self):
        before = self.store.read_readme("housing")
        ui.save_notes(self.store, "housing", "我的备注\n")
        self.assertEqual(self.store.read_notes("housing"), "我的备注\n")
        self.assertEqual(self.store.read_readme("housing"), before)

    def test_assign_session_marks_manual_and_moves(self):
        ui.assign_session(self.store, "s2", "project", "housing")
        entry = self.store.get_session("s2")
        self.assertEqual(entry.project, "housing")
        self.assertTrue(entry.manual)
        with self.assertRaises(store.ManualOverride):
            self.store.upsert_session(
                store.SessionEntry(session_id="s2", bucket="pending", confidence=0.2), now=NOW
            )

    def test_assign_to_unknown_project_is_rejected(self):
        with self.assertRaises(store.StoreError):
            ui.assign_session(self.store, "s2", "project", "nope")
        self.assertEqual(self.store.get_session("s2").bucket, "pending")

    def test_remove_session_returns_to_pending(self):
        ui.remove_session(self.store, "s1")
        entry = self.store.get_session("s1")
        self.assertEqual(entry.bucket, "pending")
        self.assertIsNone(entry.project)
        self.assertTrue(entry.manual)

    def test_rename_project_and_status(self):
        ui.rename_project(self.store, "gis", "水库 GIS 选型")
        self.assertEqual(self.store.get_project("gis").name, "水库 GIS 选型")
        ui.set_project_status(self.store, "gis", "done")
        self.assertEqual(self.store.get_project("gis").status, "done")
        with self.assertRaises(store.StoreError):
            ui.set_project_status(self.store, "gis", "waiting")

    def test_set_project_tags_switches_work_life(self):
        ui.set_project_tags(self.store, "housing", ["life"])
        self.assertEqual(self.store.get_project("housing").tags, ["life"])
        status_before = self.store.get_project("housing").status
        self.assertEqual(status_before, "active")
        with self.assertRaises(store.StoreError):
            ui.set_project_tags(self.store, "housing", ["travel"])
        self.assertEqual(self.store.get_project("housing").tags, ["life"])

    def test_merge_projects_moves_sessions_and_closes_source(self):
        result = ui.merge_projects(self.store, "gis", "housing")
        self.assertEqual(result["moved"], 0)
        self.assertEqual(self.store.get_project("gis").status, "done")
        # now move a session into gis and merge it into housing
        ui.assign_session(self.store, "s3", "project", "gis")
        result = ui.merge_projects(self.store, "gis", "housing")
        self.assertEqual(result["moved"], 1)
        moved = self.store.get_session("s3")
        self.assertEqual(moved.project, "housing")
        self.assertTrue(moved.manual)
        self.assertIn("合并自 gis", moved.reason)
        with self.assertRaises(store.StoreError):
            ui.merge_projects(self.store, "housing", "housing")

    def test_session_summary_reads_summary_json(self):
        self.store.write_summary("s1", "讨论了酒店 A/B 比选。", 4, model="m", now=NOW)
        info = ui.session_summary(self.store, "s1")
        self.assertIn("酒店 A/B", info["summary"])
        self.assertTrue(info["updated_text"])
        self.assertEqual(info["project"], "housing")

    def test_recompute_projects_dedupes_and_skips_unknown(self):
        with mock.patch("ledger.trigger.refresh_project_page", return_value="generated") as refresh:
            result = ui.recompute_projects(self.store, ["housing", None, "housing", "nope"])
        self.assertEqual(result, {"housing": "generated"})
        self.assertEqual(refresh.call_count, 1)
        args, _ = refresh.call_args
        self.assertEqual(args[0], "housing")


if __name__ == "__main__":
    unittest.main()
