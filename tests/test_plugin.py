"""插件入口测试：确认 register(ctx) 注册 post_llm_call，并把 session_id 丢给后台线程。

同时确认 register 会调 autosetup.setup（安装即用）并登记 on_unload 清理；
这里把 setup 换成假的，避免测试碰真实的 ~/.hermes 和 cron。
"""

from __future__ import annotations

import importlib.util
import sys
import threading
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_plugin():
    parent = sys.modules.get("hermes_plugins")
    if parent is None:
        parent = types.ModuleType("hermes_plugins")
        parent.__path__ = []
        sys.modules["hermes_plugins"] = parent
    name = "hermes_plugins.project_ledger"
    spec = importlib.util.spec_from_file_location(
        name, str(ROOT / "__init__.py"), submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    module.__package__ = name
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class FakeContext:
    def __init__(self):
        self.hooks = {}
        self.unload_callbacks = []

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def on_unload(self, callback):
        self.unload_callbacks.append(callback)


class QuietSetupMixin:
    """把 autosetup.setup / clear_active 换成记录调用的假函数。"""

    def patch_autosetup(self, plugin):
        calls = {"setup": 0, "cleared": 0}
        original_setup = plugin.autosetup.setup
        original_clear = plugin.autosetup.clear_active

        def fake_setup(*args, **kwargs):
            calls["setup"] += 1
            return {"scripts": [], "created": [], "skipped": [], "errors": []}

        def fake_clear(*args, **kwargs):
            calls["cleared"] += 1

        plugin.autosetup.setup = fake_setup
        plugin.autosetup.clear_active = fake_clear
        self.addCleanup(setattr, plugin.autosetup, "setup", original_setup)
        self.addCleanup(setattr, plugin.autosetup, "clear_active", original_clear)
        return calls


class PluginTest(QuietSetupMixin, unittest.TestCase):
    def test_register_post_llm_call_and_dispatch_in_background(self):
        plugin = load_plugin()
        self.patch_autosetup(plugin)
        called = threading.Event()
        seen = []
        original = plugin.trigger.handle_hook_payload
        plugin.trigger.handle_hook_payload = lambda payload: (seen.append(payload), called.set())
        self.addCleanup(setattr, plugin.trigger, "handle_hook_payload", original)

        ctx = FakeContext()
        plugin.register(ctx)
        self.assertIn("post_llm_call", ctx.hooks)
        ctx.hooks["post_llm_call"](session_id="s1", user_message="hi")
        self.assertTrue(called.wait(1.0))
        self.assertEqual(seen, [{"session_id": "s1"}])

    def test_missing_session_id_is_ignored(self):
        plugin = load_plugin()
        self.patch_autosetup(plugin)
        called = []
        original = plugin.trigger.handle_hook_payload
        plugin.trigger.handle_hook_payload = lambda payload: called.append(payload)
        self.addCleanup(setattr, plugin.trigger, "handle_hook_payload", original)
        ctx = FakeContext()
        plugin.register(ctx)
        ctx.hooks["post_llm_call"](session_id="")
        self.assertEqual(called, [])

    def test_register_runs_autosetup_and_clears_marker_on_unload(self):
        plugin = load_plugin()
        calls = self.patch_autosetup(plugin)
        ctx = FakeContext()
        plugin.register(ctx)
        self.assertEqual(calls["setup"], 1)
        self.assertEqual(len(ctx.unload_callbacks), 1)
        ctx.unload_callbacks[0]()
        self.assertEqual(calls["cleared"], 1)

    def test_autosetup_failure_does_not_break_register(self):
        plugin = load_plugin()
        original_setup = plugin.autosetup.setup

        def boom(*args, **kwargs):
            raise RuntimeError("cron store broken")

        plugin.autosetup.setup = boom
        self.addCleanup(setattr, plugin.autosetup, "setup", original_setup)
        ctx = FakeContext()
        plugin.register(ctx)
        self.assertIn("post_llm_call", ctx.hooks)


if __name__ == "__main__":
    unittest.main()
