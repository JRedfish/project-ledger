"""store.py 的行为测试：临时目录里跑，不碰真实的 ~/HermesProjects。

重点验证三条硬保证：原子写、幂等、notes.md 永不覆盖。
运行：``python3 -m unittest discover -s tests -v``
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ledger import store

NOW = 1_800_000_000.0  # 固定时间，保证写入内容可逐字节比较


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "HermesProjects"
        self.store = store.Store(self.root).ensure()


class RootOverrideTest(unittest.TestCase):
    def test_env_var_overrides_default_data_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {store.DEFAULT_ROOT_ENV: tmp}):
                self.assertEqual(store.default_root(), Path(tmp))
                self.assertEqual(store.Store().root, Path(tmp))

    def test_explicit_root_beats_env_var(self):
        with tempfile.TemporaryDirectory() as tmp:
            explicit = Path(tmp) / "other"
            with mock.patch.dict(os.environ, {store.DEFAULT_ROOT_ENV: str(Path(tmp) / "env")}):
                self.assertEqual(store.Store(explicit).root, explicit)


class EnsureTest(StoreTestCase):
    def test_creates_expected_layout(self):
        self.assertTrue((self.root / "index.json").is_file())
        self.assertTrue((self.root / "sessions.json").is_file())
        self.assertTrue((self.root / "summaries").is_dir())
        self.assertTrue((self.root / "logs").is_dir())

    def test_empty_index_has_schema_version(self):
        payload = json.loads((self.root / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["schema_version"], store.SCHEMA_VERSION)
        self.assertEqual(payload["projects"], [])

    def test_rerun_does_not_clear_existing_data(self):
        self.store.upsert_project("beijing-housing", "北京培训住宿", now=NOW)
        store.Store(self.root).ensure()  # 模拟第二次启动
        self.assertEqual(len(self.store.projects()), 1)
        self.assertEqual(self.store.projects()[0].name, "北京培训住宿")


class ProjectTest(StoreTestCase):
    def test_upsert_creates_then_updates_without_duplicating(self):
        first = self.store.upsert_project("beijing-housing", "北京培训住宿", now=NOW)
        second = self.store.upsert_project(
            "beijing-housing", "北京培训住宿（改）", tags=["work"], now=NOW + 60
        )
        projects = self.store.projects()
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0].name, "北京培训住宿（改）")
        self.assertEqual(projects[0].tags, ["work"])
        self.assertEqual(first.created_at, second.created_at)  # 创建时间不被覆盖
        self.assertNotEqual(first.updated_at, second.updated_at)

    def test_upsert_is_byte_identical_when_nothing_changes(self):
        self.store.upsert_project("beijing-housing", "北京培训住宿", now=NOW)
        before = (self.root / "index.json").read_bytes()
        self.store.upsert_project("beijing-housing", "北京培训住宿", now=NOW)
        self.assertEqual(before, (self.root / "index.json").read_bytes())

    def test_set_status_marks_done_without_deleting(self):
        self.store.upsert_project("beijing-housing", "北京培训住宿", now=NOW)
        self.store.set_project_status("beijing-housing", "done", now=NOW + 60)
        project = self.store.get_project("beijing-housing")
        self.assertIsNotNone(project)
        self.assertEqual(project.status, "done")

    def test_bad_slug_is_rejected_before_touching_disk(self):
        for bad in ("中文项目", "Beijing-Housing", "trailing-", "-leading", "a--b", ""):
            with self.assertRaises(store.StoreError):
                self.store.upsert_project(bad, "随便")
        self.assertEqual(self.store.projects(), [])


class SessionTest(StoreTestCase):
    def test_round_trip_and_bucket_queries(self):
        self.store.upsert_session(
            store.SessionEntry(
                session_id="s1", bucket="project", project="beijing-housing", confidence=0.91
            ),
            now=NOW,
        )
        self.store.upsert_session(
            store.SessionEntry(session_id="s2", bucket="pending"), now=NOW
        )
        self.store.upsert_session(
            store.SessionEntry(session_id="s3", bucket="one_off"), now=NOW
        )
        self.assertEqual([item.session_id for item in self.store.sessions_of("beijing-housing")], ["s1"])
        self.assertEqual([item.session_id for item in self.store.sessions_in_bucket("pending")], ["s2"])
        self.assertEqual(len(self.store.sessions_in_bucket("one_off")), 1)

    def test_project_bucket_requires_slug(self):
        with self.assertRaises(store.StoreError):
            store.SessionEntry(session_id="s1", bucket="project")

    def test_confidence_outside_range_is_rejected(self):
        with self.assertRaises(store.StoreError):
            store.SessionEntry(session_id="s1", bucket="pending", confidence=1.5)

    def test_manual_assignment_is_not_overwritten_by_automation(self):
        self.store.upsert_session(
            store.SessionEntry(
                session_id="s1", bucket="project", project="beijing-housing", manual=True
            ),
            now=NOW,
        )
        with self.assertRaises(store.ManualOverride):
            self.store.upsert_session(
                store.SessionEntry(
                    session_id="s1", bucket="project", project="other-project", confidence=0.99
                ),
                now=NOW,
            )
        self.assertEqual(self.store.get_session("s1").project, "beijing-housing")

    def test_sessions_of_sorts_by_last_activity_desc(self):
        for session_id, stamp in (("old", "2026-11-01T10:00:00+08:00"), ("new", "2026-11-15T10:00:00+08:00")):
            self.store.upsert_session(
                store.SessionEntry(
                    session_id=session_id,
                    bucket="project",
                    project="beijing-housing",
                    last_activity_at=stamp,
                ),
                now=NOW,
            )
        self.assertEqual(
            [item.session_id for item in self.store.sessions_of("beijing-housing")],
            ["new", "old"],
        )


class FileGuaranteeTest(StoreTestCase):
    def test_notes_survives_repeated_project_writes(self):
        self.store.upsert_project("beijing-housing", "北京培训住宿", now=NOW)
        self.store.ensure_project_files("beijing-housing")
        self.store.write_notes("beijing-housing", "我自己的手写笔记，不能丢\n")

        self.store.write_readme("beijing-housing", "# 北京培训住宿\n\n## 最新进展\n自动生成\n")
        self.store.write_readme("beijing-housing", "# 北京培训住宿\n\n## 最新进展\n又生成一次\n")
        self.store.ensure_project_files("beijing-housing")

        self.assertEqual(
            self.store.read_notes("beijing-housing"), "我自己的手写笔记，不能丢\n"
        )

    def test_readme_round_trip(self):
        self.store.upsert_project("beijing-housing", "北京培训住宿", now=NOW)
        self.store.write_readme("beijing-housing", "# 北京培训住宿\n")
        self.assertEqual(self.store.read_readme("beijing-housing"), "# 北京培训住宿\n")

    def test_summary_round_trip(self):
        payload = self.store.write_summary(
            "s1", "会话摘要", user_messages_covered=5, model="test-model", now=NOW
        )
        self.assertEqual(payload["user_messages_covered"], 5)
        self.assertEqual(self.store.read_summary("s1")["summary"], "会话摘要")
        self.assertIsNone(self.store.read_summary("missing"))

    def test_no_temp_files_left_behind(self):
        self.store.upsert_project("beijing-housing", "北京培训住宿", now=NOW)
        self.store.write_readme("beijing-housing", "# x\n")
        self.store.write_summary("s1", "摘要", 1, now=NOW)
        leftovers = list(self.root.rglob(".*.tmp-*"))
        self.assertEqual(leftovers, [])

    def test_corrupt_json_raises_instead_of_resetting(self):
        (self.root / "index.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(store.StoreError):
            self.store.projects()
        # 坏文件必须原样留在磁盘上，等人工处理
        self.assertEqual((self.root / "index.json").read_text(encoding="utf-8"), "{not json")

    def test_log_appends_without_raising(self):
        self.store.append_log("测试一行")
        text = (self.root / "logs" / "ledger.log").read_text(encoding="utf-8")
        self.assertIn("测试一行", text)


class LockTest(StoreTestCase):
    def test_second_lock_times_out_without_waiting_forever(self):
        with self.store.locked():
            other = store.Store(self.root)
            with self.assertRaises(store.LockBusy):
                with other.locked(timeout=0.1):
                    self.fail("不该拿到锁")

    def test_lock_is_released_after_use(self):
        with self.store.locked():
            pass
        with self.store.locked(timeout=0.1):
            pass


class WindowsLockTest(StoreTestCase):
    """Windows 分支（msvcrt）在 macOS 上用假模块验证调用序列。"""

    class _FakeMsvcrt:
        LK_NBLCK = 2
        LK_UNLCK = 0

        def __init__(self, busy_times: int = 0):
            self.calls = []
            self.busy_times = busy_times

        def locking(self, fd, mode, nbytes):
            self.calls.append((mode, nbytes))
            if mode == self.LK_NBLCK and self.busy_times > 0:
                self.busy_times -= 1
                raise OSError("locked by another process")

    def test_msvcrt_fallback_locks_and_unlocks(self):
        fake = self._FakeMsvcrt()
        with mock.patch.object(store, "fcntl", None), mock.patch.object(store, "msvcrt", fake):
            with self.store.locked(timeout=0.2):
                self.assertEqual(fake.calls, [(fake.LK_NBLCK, 1)])
        self.assertEqual(fake.calls[-1], (fake.LK_UNLCK, 1))
        self.assertEqual(self.store.lock_path.read_text(encoding="utf-8"), "\n")

    def test_msvcrt_fallback_retries_then_times_out(self):
        fake = self._FakeMsvcrt(busy_times=1000)
        with mock.patch.object(store, "fcntl", None), mock.patch.object(store, "msvcrt", fake):
            with self.assertRaises(store.LockBusy):
                with self.store.locked(timeout=0.05):
                    self.fail("不该拿到锁")
        self.assertGreater(len(fake.calls), 1)
        # 超时前只尝试加锁；finally 里对未拿到的锁也会做一次 unlock 尝试（无害）
        self.assertTrue(all(mode == fake.LK_NBLCK for mode, _ in fake.calls[:-1]))
        self.assertEqual(fake.calls[-1][0], fake.LK_UNLCK)


class UiStateTest(StoreTestCase):
    def test_missing_state_reads_empty(self):
        self.assertEqual(self.store.read_ui_state(), {})

    def test_write_merges_top_level_keys(self):
        self.store.write_ui_state({"backfill": {"status": "running"}})
        self.store.write_ui_state({"backfill": {"status": "done"}, "other": 1})
        state = self.store.read_ui_state()
        self.assertEqual(state["backfill"]["status"], "done")
        self.assertEqual(state["other"], 1)
        self.assertIn("updated_at", state)
        self.assertEqual(state["schema_version"], 1)

    def test_broken_state_file_is_treated_as_empty(self):
        self.store.ui_state_path.write_text("{坏文件", encoding="utf-8")
        self.assertEqual(self.store.read_ui_state(), {})
        self.store.write_ui_state({"backfill": {"status": "done"}})
        self.assertEqual(self.store.read_ui_state()["backfill"]["status"], "done")


if __name__ == "__main__":
    unittest.main()
