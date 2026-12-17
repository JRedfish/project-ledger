"""插件入口测试：确认 register(ctx) 注册 post_llm_call，并把 session_id 丢给后台线程。"""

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

    def register_hook(self, name, callback):
        self.hooks[name] = callback


class PluginTest(unittest.TestCase):
    def test_register_post_llm_call_and_dispatch_in_background(self):
        plugin = load_plugin()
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
        called = []
        original = plugin.trigger.handle_hook_payload
        plugin.trigger.handle_hook_payload = lambda payload: called.append(payload)
        self.addCleanup(setattr, plugin.trigger, "handle_hook_payload", original)
        ctx = FakeContext()
        plugin.register(ctx)
        ctx.hooks["post_llm_call"](session_id="")
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
