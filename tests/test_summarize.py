"""summarize.py 的离线测试：注入假 client，不联网、不读真实 state.db。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Optional

from ledger import db, store, summarize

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


def build_db(path: Path, messages, session_id: str = "s1", title: str = "测试会话") -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO sessions VALUES (?, ?, NULL, 'local', ?, ?, ?)",
        (session_id, title, NOW - 100, NOW, len(messages)),
    )
    for index, (role, content) in enumerate(messages):
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active, _compressed_summary) "
            "VALUES (?, ?, ?, ?, 1, 0)",
            (session_id, role, content, NOW - 100 + index),
        )
    conn.commit()
    conn.close()


class FakeClient:
    """记录每次调用；可以整体失败、按提示词片段失败，或第一次返回空串。"""

    def __init__(
        self,
        fail_when: Optional[str] = None,
        empty_once: bool = False,
        fail_always: bool = False,
    ) -> None:
        self.calls = 0
        self.prompts = []
        self.budgets = []
        self.fail_when = fail_when
        self.empty_once = empty_once
        self.fail_always = fail_always

    def __call__(self, prompt: str, system: Optional[str] = None, max_tokens: int = 2000) -> str:
        self.calls += 1
        self.prompts.append(prompt)
        self.budgets.append(max_tokens)
        if self.fail_always or (self.fail_when and self.fail_when in prompt):
            raise summarize.SummarizeError("模拟失败")
        if self.empty_once and self.calls == 1:
            return "   "
        return "摘要第{}次".format(self.calls)


class SummarizeTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "state.db"
        self.store = store.Store(self.root / "data").ensure()

    def messages(self, session_id: str = "s1"):
        return db.load_messages(session_id, db_path=self.db_path)


class ChunkingTest(SummarizeTestCase):
    def test_splits_on_message_boundaries_and_keeps_every_message(self):
        build_db(self.db_path, [("user", "甲" * 9000), ("assistant", "乙" * 9000), ("user", "丙" * 9000)])
        messages = self.messages()
        chunks = summarize.chunk_messages(messages, limit=20000)
        self.assertEqual([chunk.chars for chunk in chunks], [18000, 9000])
        flattened = [item.id for chunk in chunks for item in chunk.messages]
        self.assertEqual(flattened, [item.id for item in messages])

    def test_no_chunk_exceeds_the_limit_except_a_single_oversized_message(self):
        build_db(self.db_path, [("user", "字" * 30000), ("assistant", "短" * 10)])
        chunks = summarize.chunk_messages(self.messages(), limit=20000)
        self.assertEqual(len(chunks), 2)
        self.assertEqual(len(chunks[0].messages), 1)  # 单条超长，自己一块

    def test_oversized_message_is_clipped_when_rendered(self):
        build_db(self.db_path, [("user", "字" * 30000)])
        chunk = summarize.chunk_messages(self.messages(), limit=20000)[0]
        text = summarize.render_chunk(chunk, limit=20000)
        self.assertIn("中段省略", text)
        self.assertLess(len(text), 21000)

    def test_hash_changes_when_content_changes(self):
        build_db(self.db_path, [("user", "原始内容")])
        first = summarize.content_hash(self.messages())
        (self.root / "state.db").unlink()
        build_db(self.db_path, [("user", "改过的内容")])
        self.assertNotEqual(first, summarize.content_hash(self.messages()))

    def test_hash_is_stable_for_same_content(self):
        build_db(self.db_path, [("user", "同样的内容")])
        self.assertEqual(
            summarize.content_hash(self.messages()), summarize.content_hash(self.messages())
        )

    def test_rejects_non_positive_limit(self):
        build_db(self.db_path, [("user", "x")])
        with self.assertRaises(ValueError):
            summarize.chunk_messages(self.messages(), limit=0)


class SingleShotTest(SummarizeTestCase):
    def test_writes_summary_and_metadata(self):
        build_db(self.db_path, [("user", "问题"), ("assistant", "回答")])
        client = FakeClient()
        result = summarize.summarize_session(
            "s1", store_obj=self.store, client=client, db_path=self.db_path,
            retry_delays=(),
        )
        self.assertEqual(result.mode, "single")
        self.assertEqual(result.calls, 1)
        payload = self.store.read_summary("s1")
        self.assertEqual(payload["summary"], "摘要第1次。")
        self.assertEqual(payload["user_messages_covered"], 1)
        self.assertEqual(payload["mode"], "single")
        self.assertTrue(payload["content_hash"])

    def test_second_run_is_skipped_without_calling_the_model(self):
        build_db(self.db_path, [("user", "问题"), ("assistant", "回答")])
        summarize.summarize_session(
            "s1", store_obj=self.store, client=FakeClient(), db_path=self.db_path, retry_delays=()
        )
        second = FakeClient()
        result = summarize.summarize_session(
            "s1", store_obj=self.store, client=second, db_path=self.db_path, retry_delays=()
        )
        self.assertEqual(result.mode, "skipped")
        self.assertEqual(second.calls, 0)

    def test_force_recomputes(self):
        build_db(self.db_path, [("user", "问题")])
        summarize.summarize_session(
            "s1", store_obj=self.store, client=FakeClient(), db_path=self.db_path, retry_delays=()
        )
        forced = FakeClient()
        result = summarize.summarize_session(
            "s1", store_obj=self.store, client=forced, db_path=self.db_path,
            force=True, retry_delays=(),
        )
        self.assertEqual(result.mode, "single")
        self.assertEqual(forced.calls, 1)

    def test_empty_session_is_skipped(self):
        build_db(self.db_path, [])
        client = FakeClient()
        result = summarize.summarize_session(
            "s1", store_obj=self.store, client=client, db_path=self.db_path, retry_delays=()
        )
        self.assertEqual(result.mode, "skipped")
        self.assertEqual(client.calls, 0)

    def test_retries_once_then_succeeds(self):
        build_db(self.db_path, [("user", "问题")])
        client = FakeClient(empty_once=True)
        result = summarize.summarize_session(
            "s1", store_obj=self.store, client=client, db_path=self.db_path, retry_delays=(0,)
        )
        self.assertEqual(result.summary, "摘要第2次。")
        self.assertEqual(client.calls, 2)

    def test_gives_up_after_retries(self):
        build_db(self.db_path, [("user", "问题")])
        client = FakeClient(fail_always=True)
        with self.assertRaises(summarize.SummarizeError):
            summarize.summarize_session(
                "s1", store_obj=self.store, client=client,
                db_path=self.db_path, retry_delays=(0, 0),
            )
        self.assertEqual(client.calls, 3)  # 首次 + 两次重试


class ChunkedTest(SummarizeTestCase):
    def setUp(self):
        super().setUp()
        build_db(
            self.db_path,
            [("user", "甲" * 10000), ("assistant", "乙" * 10000), ("user", "丙" * 10000),
             ("assistant", "丁" * 10000), ("user", "戊" * 10000)],
        )

    def test_three_chunks_four_calls_then_cleanup(self):
        client = FakeClient()
        result = summarize.summarize_session(
            "s1", store_obj=self.store, client=client, db_path=self.db_path,
            limit=20000, retry_delays=(),
        )
        self.assertEqual(result.chunks, 3)
        self.assertEqual(result.calls, 4)
        self.assertEqual(client.calls, 4)
        self.assertEqual(self.store.read_summary("s1")["mode"], "chunked")
        self.assertIsNone(self.store.read_chunks("s1"))  # 合并成功后清掉中间产物

    def test_block_prompts_ask_for_more_detail_than_the_final_one(self):
        client = FakeClient()
        summarize.summarize_session(
            "s1", store_obj=self.store, client=client, db_path=self.db_path,
            limit=20000, retry_delays=(),
        )
        self.assertIn("不超过 {} 字".format(summarize.BLOCK_CAP), client.prompts[0])
        self.assertIn("不超过 {} 字".format(summarize.FINAL_CAP), client.prompts[-1])
        self.assertIn("第 1/3 段", client.prompts[0])

    def test_resume_after_failure_reuses_finished_blocks(self):
        with self.assertRaises(summarize.SummarizeError):
            summarize.summarize_session(
                "s1", store_obj=self.store, client=FakeClient(fail_when="第 3/3 段"),
                db_path=self.db_path, limit=20000, retry_delays=(),
            )
        saved = self.store.read_chunks("s1")
        self.assertEqual(len(saved["chunks"]), 2)  # 前两块已落盘

        resumed = FakeClient()
        result = summarize.summarize_session(
            "s1", store_obj=self.store, client=resumed, db_path=self.db_path,
            limit=20000, retry_delays=(),
        )
        self.assertEqual(resumed.calls, 2)  # 只补第 3 块 + 合并
        self.assertEqual(result.mode, "chunked")

    def test_changed_content_invalidates_cached_blocks(self):
        with self.assertRaises(summarize.SummarizeError):
            summarize.summarize_session(
                "s1", store_obj=self.store, client=FakeClient(fail_when="第 3/3 段"),
                db_path=self.db_path, limit=20000, retry_delays=(),
            )
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE messages SET content = '改过了' WHERE id = 1")
        conn.commit()
        conn.close()

        client = FakeClient()
        summarize.summarize_session(
            "s1", store_obj=self.store, client=client, db_path=self.db_path,
            limit=20000, retry_delays=(),
        )
        self.assertEqual(client.calls, 4)  # 旧块全部作废，重算


class PlanTest(SummarizeTestCase):
    def test_plan_counts_calls_and_skips_empty_sessions(self):
        build_db(self.db_path, [("user", "短会话")], session_id="short")
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            "INSERT INTO sessions VALUES ('empty', '空壳', NULL, 'gui', ?, ?, 0)", (NOW - 10, NOW)
        )
        conn.commit()
        conn.close()

        plans = summarize.plan_sessions(
            days=7, store_obj=self.store, db_path=self.db_path, now=NOW
        )
        by_id = {plan.session_id: plan for plan in plans}
        self.assertNotIn("empty", by_id)  # 空会话不参与
        self.assertEqual(by_id["short"].chunks, 1)
        self.assertEqual(by_id["short"].calls, 1)

    def test_unchanged_state_is_reported(self):
        build_db(self.db_path, [("user", "短会话")])
        summarize.summarize_session(
            "s1", store_obj=self.store, client=FakeClient(), db_path=self.db_path, retry_delays=()
        )
        plans = summarize.plan_sessions(
            days=7, store_obj=self.store, db_path=self.db_path, now=NOW
        )
        self.assertEqual(plans[0].state, "unchanged")


class NormalizeTest(unittest.TestCase):
    def test_strips_markdown_and_joins_lines(self):
        raw = "**第一段**\n\n- 要点一\n- 要点二\n### 小标题\n第二段"
        self.assertEqual(
            summarize.normalize_summary(raw), "第一段 要点一 要点二 小标题 第二段。"
        )

    def test_keeps_plain_text_untouched(self):
        self.assertEqual(summarize.normalize_summary("讨论住宿比选。"), "讨论住宿比选。")

    def test_dangling_semicolon_becomes_a_period(self):
        self.assertEqual(
            summarize.normalize_summary("结论一；结论二；"), "结论一；结论二。"
        )

    def test_missing_terminal_mark_gets_one(self):
        self.assertEqual(summarize.normalize_summary("没有句号"), "没有句号。")

    def test_truncates_at_sentence_boundary(self):
        text = "甲乙丙丁戊。" * 20  # 每 6 个字一个句号
        cut = summarize.truncate_at_sentence(text, 60)
        self.assertLessEqual(len(cut), 60)
        self.assertTrue(cut.endswith("。"))

    def test_falls_back_to_ellipsis_when_the_only_stop_is_too_early(self):
        text = "短。" + "填" * 300
        cut = summarize.truncate_at_sentence(text, 60)
        self.assertLessEqual(len(cut), 60)
        self.assertTrue(cut.endswith("…"))


class ScriptedClient:
    """按脚本依次返回给定内容，用来测长度重写。"""

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = 0
        self.prompts = []

    def __call__(self, prompt, system=None, max_tokens=2000):
        self.calls += 1
        self.prompts.append(prompt)
        return self.outputs.pop(0)


class LengthGuardTest(unittest.TestCase):
    def test_overlong_summary_is_rewritten_once(self):
        client = ScriptedClient(["长" * 400, "压缩后的摘要。"])
        text = summarize._call_summary(client, "原始提示", 260, retry_delays=())
        self.assertEqual(text, "压缩后的摘要。")
        self.assertEqual(client.calls, 2)
        # 第二次的提示词里带了实测字数和上限，模型才知道要压到多少
        self.assertIn("401 字", client.prompts[1])
        self.assertIn("260 字上限", client.prompts[1])

    def test_still_overlong_falls_back_to_truncation(self):
        client = ScriptedClient(["长" * 400, "一句话。" * 200])
        text = summarize._call_summary(client, "提示", 260, retry_delays=())
        self.assertLessEqual(len(text), 260)
        self.assertTrue(text.endswith("。"))

    def test_token_budget_escalates_when_reply_is_empty(self):
        class EmptyFirst:
            def __init__(self):
                self.budgets = []

            def __call__(self, prompt, system=None, max_tokens=2000):
                self.budgets.append(max_tokens)
                return "" if len(self.budgets) == 1 else "补上来的摘要"

        client = EmptyFirst()
        text = summarize._call_with_retry(client, "提示", retry_delays=())
        self.assertEqual(text, "补上来的摘要")
        self.assertEqual(client.budgets, list(summarize.TOKEN_BUDGETS[:2]))


class ProjectPageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "state.db"
        conn = sqlite3.connect(str(self.db_path))
        conn.executescript(SCHEMA)
        for index, (session_id, title) in enumerate((("s1", "第一次"), ("s2", "第二次"))):
            conn.execute(
                "INSERT INTO sessions VALUES (?, ?, NULL, 'local', ?, ?, 3)",
                (session_id, title, NOW - 1000 + index * 100, NOW - 500 + index * 100),
            )
        conn.commit()
        conn.close()

        self.store = store.Store(self.root / "data").ensure()
        self.store.upsert_project("housing", "住宿比选")
        for session_id, stamp in (("s1", "2026-11-10T10:00:00+08:00"), ("s2", "2026-11-15T10:00:00+08:00")):
            self.store.upsert_session(
                store.SessionEntry(
                    session_id=session_id, bucket="project", project="housing",
                    confidence=0.9, last_activity_at=stamp,
                )
            )
            self.store.write_summary(session_id, "摘要 " + session_id, 2, mode="single")

    def test_builds_page_from_member_summaries(self):
        client = ScriptedClient([
            json.dumps(
                {
                    "latest_progress": "11-15 确定 A、B 两家进入比价。",
                    "current_stage": "等 B 的协议价。",
                    "decisions": ["11-10 排除 C：超预算 40%。"],
                    "next_steps": ["等 B 协议价", "确认 A 能否免费取消"],
                },
                ensure_ascii=False,
            )
        ])
        page = summarize.build_project_page(
            "housing", store_obj=self.store, client=client, db_path=self.db_path, now=NOW
        )
        self.assertEqual(page.name, "住宿比选")
        self.assertEqual(page.latest_progress, "11-15 确定 A、B 两家进入比价。")
        self.assertEqual(len(page.decisions), 1)
        self.assertEqual([item[2] for item in page.related], ["s2", "s1"])  # 按时间倒序
        self.assertIn("摘要 s2", client.prompts[0])

    def test_missing_required_field_raises(self):
        client = ScriptedClient([json.dumps({"current_stage": "只有阶段"}, ensure_ascii=False)])
        with self.assertRaises(summarize.SummarizeError):
            summarize.build_project_page(
                "housing", store_obj=self.store, client=client, db_path=self.db_path, now=NOW
            )

    def test_unknown_project_raises(self):
        with self.assertRaises(summarize.SummarizeError):
            summarize.build_project_page("nope", store_obj=self.store, client=ScriptedClient(["{}"]))

    def test_rendered_markdown_follows_the_spec_template(self):
        page = summarize.ProjectPage(
            name="住宿比选",
            tags=[],
            status="active",
            updated_at="2026-11-16T10:30:00+08:00",
            latest_progress="最新进展一句话。",
            current_stage="等协议价。",
            decisions=["11-10 排除 C。"],
            next_steps=["等 B 协议价。"],
            related=[("11-15", "第二次", "s2")],
        )
        text = summarize.render_project_readme(page)
        self.assertTrue(text.startswith("# 住宿比选\n"))
        self.assertIn("标签：未分类 · 进行中", text)
        self.assertIn("## 最新进展\n最新进展一句话。", text)
        self.assertIn("## 结论\n- 11-10 排除 C。", text)
        self.assertIn("## 下一步 / 卡点\n- 等 B 协议价。", text)
        self.assertIn("## 相关会话\n- 11-15 第二次（s2）", text)

    def test_readingme_never_touches_notes(self):
        self.store.write_notes("housing", "我的笔记\n")
        page = summarize.ProjectPage(
            name="住宿比选", tags=[], status="active", updated_at="2026-11-16T10:30:00+08:00",
            latest_progress="进展。", current_stage="阶段。", decisions=[], next_steps=[],
            related=[],
        )
        self.store.write_readme("housing", summarize.render_project_readme(page))
        self.assertEqual(self.store.read_notes("housing"), "我的笔记\n")


class PageStatusTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = store.Store(Path(self._tmp.name) / "data").ensure()
        self.store.upsert_project("housing", "住宿比选")
        for session_id, stamp in (
            ("s1", "2026-11-10T10:00:00+08:00"),
            ("s2", "2026-11-12T10:00:00+08:00"),
        ):
            self.store.upsert_session(
                store.SessionEntry(
                    session_id=session_id, bucket="project", project="housing",
                    last_activity_at=stamp,
                )
            )

    def write_page(self, listed: int, updated: str = "2026-11-16T10:00:00+08:00") -> None:
        page = summarize.ProjectPage(
            name="住宿比选", tags=[], status="active", updated_at=updated,
            latest_progress="进展。", current_stage="阶段。",
            decisions=[], next_steps=[],
            related=[("11-10", "会话{}".format(i), "s{}".format(i)) for i in range(listed)],
        )
        self.store.write_readme("housing", summarize.render_project_readme(page))

    def test_missing_readme(self):
        status = summarize.page_status("housing", self.store)
        self.assertEqual(status.state, "missing")
        self.assertTrue(status.needs_refresh)

    def test_fresh_page_is_ok(self):
        self.write_page(listed=2)
        status = summarize.page_status("housing", self.store)
        self.assertEqual(status.state, "ok", status.reason)
        self.assertEqual(status.members, 2)
        self.assertEqual(status.listed, 2)

    def test_stale_when_session_count_differs(self):
        self.write_page(listed=1)
        status = summarize.page_status("housing", self.store)
        self.assertEqual(status.state, "stale")
        self.assertIn("实际 2 条", status.reason)

    def test_stale_when_a_member_was_active_after_the_page(self):
        self.store.upsert_session(
            store.SessionEntry(
                session_id="s1", bucket="project", project="housing",
                last_activity_at="2026-11-17T09:00:00+08:00",
            )
        )
        self.write_page(listed=2, updated="2026-11-16T10:00:00+08:00")
        status = summarize.page_status("housing", self.store)
        self.assertEqual(status.state, "stale")
        self.assertIn("之后更新过", status.reason)

    def test_meta_parser_reads_updated_and_bullets(self):
        self.write_page(listed=2)
        text = self.store.read_readme("housing")
        updated, listed = summarize.read_readme_meta(text)
        self.assertEqual(updated, "2026-11-16T10:00:00+08:00")
        self.assertEqual(listed, 2)

    def test_statuses_cover_every_project(self):
        self.write_page(listed=2)
        self.store.upsert_project("other", "另一个")
        states = {item.slug: item.state for item in summarize.page_statuses(self.store)}
        self.assertEqual(states["housing"], "ok")
        self.assertEqual(states["other"], "missing")


if __name__ == "__main__":
    unittest.main()
