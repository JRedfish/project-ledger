"""autosetup.py 的离线测试：临时目录 + 假 cron 函数，不碰真实 ~/.hermes 和 cron 任务。"""

from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

from ledger import autosetup

# 测试里故意制造 cron 失败，警告日志不用打到测试输出里
logging.getLogger("ledger.autosetup").setLevel(logging.CRITICAL)


class ScriptsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "hermes-home"
        self.plugin = Path(self._tmp.name) / "plugins" / "project-ledger"
        self.plugin.mkdir(parents=True)

    def test_script_checks_active_marker_and_runs_cli(self):
        spec = autosetup.JOB_SPECS[0]
        text = autosetup.script_text(self.plugin, spec)
        self.assertIn(".active", text)
        self.assertIn("[ -f ", text)
        self.assertIn("ledger.cli tick --idle-minutes 10 --quiet", text)
        self.assertTrue(text.startswith("#!/bin/bash"))

    def test_ensure_scripts_writes_executable_files_once(self):
        written = autosetup.ensure_scripts(home=self.home, plugin_root=self.plugin)
        self.assertEqual(written, ["ledger-tick.sh", "ledger-daily.sh"])
        tick = self.home / "scripts" / "ledger-tick.sh"
        self.assertTrue(tick.exists())
        self.assertTrue(tick.stat().st_mode & 0o111)
        self.assertIn("daily --quiet", (self.home / "scripts" / "ledger-daily.sh").read_text("utf-8"))
        # 第二次内容没变就不重写
        self.assertEqual(autosetup.ensure_scripts(home=self.home, plugin_root=self.plugin), [])

    def test_mark_and_clear_active(self):
        marker = autosetup.mark_active(self.plugin)
        self.assertTrue(marker.exists())
        autosetup.clear_active(self.plugin)
        self.assertFalse(marker.exists())
        autosetup.clear_active(self.plugin)  # 再删一次不报错


class CronJobsTest(unittest.TestCase):
    def setUp(self):
        self.created = []

    def fake_create(self, **kwargs):
        self.created.append(kwargs)
        return {"name": kwargs["name"]}

    def test_creates_both_script_jobs_with_no_agent(self):
        result = autosetup.ensure_cron_jobs(load_jobs=lambda: [], create_job=self.fake_create)
        self.assertEqual(result["created"], ["project-ledger tick", "project-ledger daily"])
        self.assertEqual(result["errors"], [])
        tick = self.created[0]
        self.assertEqual(tick["schedule"], "*/5 * * * *")
        self.assertEqual(tick["script"], "ledger-tick.sh")
        self.assertTrue(tick["no_agent"])
        self.assertEqual(tick["deliver"], "local")
        self.assertEqual(tick["prompt"], "")
        self.assertEqual(self.created[1]["schedule"], "0 3 * * *")

    def test_existing_jobs_are_skipped_not_duplicated(self):
        existing = [{"name": "project-ledger tick", "enabled": False}, {"name": "别的任务"}]
        result = autosetup.ensure_cron_jobs(load_jobs=lambda: existing, create_job=self.fake_create)
        self.assertEqual(result["skipped"], ["project-ledger tick"])
        self.assertEqual(result["created"], ["project-ledger daily"])
        self.assertEqual([job["name"] for job in self.created], ["project-ledger daily"])

    def test_load_failure_is_reported_not_raised(self):
        def broken():
            raise RuntimeError("no cron store")

        result = autosetup.ensure_cron_jobs(load_jobs=broken, create_job=self.fake_create)
        self.assertEqual(result["created"], [])
        self.assertTrue(any("读取 cron" in item for item in result["errors"]))

    def test_create_failure_keeps_going_and_reports(self):
        created = []

        def flaky(**kwargs):
            if "tick" in kwargs["name"]:
                raise RuntimeError("scheduler down")
            created.append(kwargs["name"])
            return {"name": kwargs["name"]}

        result = autosetup.ensure_cron_jobs(load_jobs=lambda: [], create_job=flaky)
        self.assertEqual(created, ["project-ledger daily"])
        self.assertTrue(any("project-ledger tick" in item for item in result["errors"]))


class SetupTest(unittest.TestCase):
    def test_setup_never_raises_and_reports_parts(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            plugin = Path(tmp) / "plugin"
            plugin.mkdir()
            report = autosetup.setup(
                home=home,
                plugin_root=plugin,
                load_jobs=lambda: [],
                create_job=lambda **kwargs: {"name": kwargs["name"]},
            )
            self.assertEqual(report["scripts"], ["ledger-tick.sh", "ledger-daily.sh"])
            self.assertEqual(report["created"], ["project-ledger tick", "project-ledger daily"])
            self.assertEqual(report["errors"], [])
            self.assertTrue((plugin / ".active").exists())

    def test_setup_survives_script_write_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "home"
            blocker.write_text("not a dir", encoding="utf-8")  # home 是文件 → 建 scripts 目录会失败
            report = autosetup.setup(
                home=blocker,
                plugin_root=Path(tmp) / "plugin",
                load_jobs=lambda: [],
                create_job=lambda **kwargs: {"name": kwargs["name"]},
            )
            self.assertTrue(report["errors"])
            self.assertEqual(report["created"], ["project-ledger tick", "project-ledger daily"])


if __name__ == "__main__":
    unittest.main()
