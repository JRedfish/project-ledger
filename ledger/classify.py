"""把会话归类到项目。

两种模式，对应两个不同的问题：

- **bootstrap**（``cluster``）：项目表还是空的，一次把所有摘要一起发给模型，
  让它提出「分成哪几个项目、谁归谁」。逐条分类在这个阶段会得到 19 个碎片项目，
  因为它看不到别人。
- **steady state**（后面接）：项目已经有了，逐条分类到现有项目 / 新建 / 待归类 / 短问答，
  带置信度，≥0.8 才自动归位。

本文件现在只实现 bootstrap，并且只产出「提案」，不写盘——先看聚类效果，
确认后再接 store。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from ledger import db, llm, store, summarize

#: 置信度门槛：低于它进「待归类」，不自动归位（SPEC 第 4 节）。
CONFIDENCE_THRESHOLD = 0.8

#: 归类要输出结构化的 JSON，推理模型也要留足预算。
MAX_TOKENS = 6000

SYSTEM_PROMPT = (
    "你是 Hermes 项目台账的归类助手。你会收到一批对话摘要，每条带 session_id、"
    "标题、来源和用户消息数。\n"
    "你的任务：把它们组织成尽可能少的项目，并说明每条属于哪个项目。\n"
    "规则：\n"
    "1. 一条会话只能进一个项目。\n"
    "2. 同一个项目内的会话必须主题一致（同一件事、同一批对象）。"
    "只因为都用过 Hermes 不算同一主题。\n"
    "3. 没有明确任务对象、没有后续推进的一两轮问答，放进 one_off（短问答）。\n"
    "4. 拿不准放 pending（待归类），不要硬塞进某个项目。\n"
    "5. 项目名用中文，简洁具体；slug 用英文小写单词和连字符，如 beijing-training-housing。\n"
    "6. confidence 是 0 到 1 的小数，表示你对这条归属的把握。\n"
    "7. 只输出 JSON，不要解释、不要代码块。\n"
)

_SLUG_CLEAN = re.compile(r"[^a-z0-9]+")


@dataclass
class Member:
    session_id: str
    confidence: float = 0.0
    reason: str = ""
    manual: bool = False
    last_activity_at: str = ""


@dataclass
class ProjectProposal:
    name: str
    slug: str
    members: List[Member] = field(default_factory=list)

    @property
    def average_confidence(self) -> float:
        if not self.members:
            return 0.0
        return sum(item.confidence for item in self.members) / len(self.members)


@dataclass
class ClusteringResult:
    projects: List[ProjectProposal] = field(default_factory=list)
    one_off: List[Member] = field(default_factory=list)
    pending: List[Member] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def assigned_ids(self) -> List[str]:
        ids = [item.session_id for project in self.projects for item in project.members]
        ids += [item.session_id for item in self.one_off]
        ids += [item.session_id for item in self.pending]
        return ids


@dataclass
class SessionInput:
    session_id: str
    label: str
    source: str
    user_messages: int
    summary: str
    activity_iso: str = ""


def sanitize_slug(raw: str, fallback: str) -> Tuple[str, bool]:
    """把模型给的 slug 压成合法格式。返回 (slug, 是否改动过)。"""

    cleaned = _SLUG_CLEAN.sub("-", (raw or "").strip().lower()).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)[:60].strip("-")
    if cleaned and store.SLUG_PATTERN.match(cleaned):
        return cleaned, cleaned != (raw or "").strip()
    return fallback, True


def load_inputs(
    days: int = 7,
    store_obj: Optional[store.Store] = None,
    db_path=None,
    now: Optional[float] = None,
) -> Tuple[List[SessionInput], List[str]]:
    """读窗口内有摘要的会话。返回 (输入列表, 缺摘要的会话 id)。"""

    store_obj = store_obj or store.Store()
    inputs: List[SessionInput] = []
    missing: List[str] = []
    for session in db.list_sessions(days=days, db_path=db_path, now=now):
        summary = store_obj.read_summary(session.id)
        if not summary or not summary.get("summary"):
            missing.append(session.id)
            continue
        inputs.append(
            SessionInput(
                session_id=session.id,
                label=session.label,
                source=session.source,
                user_messages=session.user_message_count,
                summary=summary["summary"],
                activity_iso=store.now_iso(session.activity_at),
            )
        )
    return inputs, missing


def build_prompt(inputs: Sequence[SessionInput]) -> str:
    blocks = []
    for item in inputs:
        blocks.append(
            "[[SESSION]]\nid: {id}\n标题: {label}\n来源: {source}\n用户消息数: {count}\n"
            "摘要: {summary}".format(
                id=item.session_id,
                label=item.label,
                source=item.source,
                count=item.user_messages,
                summary=item.summary,
            )
        )
    body = "\n\n".join(blocks)
    schema = (
        "{\n"
        '  "projects": [\n'
        '    {"name": "中文项目名", "slug": "english-slug",\n'
        '     "sessions": [{"session_id": "…", "confidence": 0.9, "reason": "一句话理由"}]}\n'
        "  ],\n"
        '  "one_off": [{"session_id": "…", "reason": "…"}],\n'
        '  "pending": [{"session_id": "…", "reason": "…"}]\n'
        "}"
    )
    return (
        "以下是 {count} 条会话摘要。请归类，并严格按这个 JSON 结构输出：\n{schema}\n\n"
        "会话列表：\n<<<\n{body}\n>>>".format(count=len(inputs), schema=schema, body=body)
    )


def _member(raw: Dict, warnings: List[str], where: str) -> Optional[Member]:
    session_id = str(raw.get("session_id") or "").strip()
    if not session_id:
        warnings.append("{} 里有一条没有 session_id，已忽略".format(where))
        return None
    try:
        confidence = float(raw.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = min(max(confidence, 0.0), 1.0)
    return Member(
        session_id=session_id,
        confidence=confidence,
        reason=str(raw.get("reason") or "").strip(),
        last_activity_at=str(raw.get("last_activity_at") or "").strip(),
    )


def parse_clustering(payload: Dict, valid_ids: Sequence[str]) -> ClusteringResult:
    """校验模型输出：去重、丢未知 id、补齐漏掉的会话、修正非法 slug。"""

    result = ClusteringResult()
    seen = set()
    valid = set(valid_ids)

    def take(items, where):
        kept = []
        for raw in items or []:
            member = _member(raw, result.warnings, where)
            if member is None:
                continue
            if member.session_id not in valid:
                result.warnings.append(
                    "{} 里的 {} 不在本次列表里，已忽略".format(where, member.session_id[:12])
                )
                continue
            if member.session_id in seen:
                result.warnings.append(
                    "{} 重复出现在 {}，保留第一次".format(member.session_id[:12], where)
                )
                continue
            seen.add(member.session_id)
            kept.append(member)
        return kept

    for index, raw in enumerate(payload.get("projects") or []):
        name = str(raw.get("name") or "").strip()
        if not name:
            result.warnings.append("第 {} 个项目没有名字，已跳过".format(index + 1))
            continue
        slug, changed = sanitize_slug(raw.get("slug", ""), "project-{}".format(index + 1))
        if changed:
            result.warnings.append("项目「{}」的 slug 不合法，已改成 {}".format(name, slug))
        result.projects.append(
            ProjectProposal(
                name=name,
                slug=slug,
                members=take(raw.get("sessions"), "项目「{}」".format(name)),
            )
        )

    result.one_off = take(payload.get("one_off"), "one_off")
    result.pending = take(payload.get("pending"), "pending")

    for session_id in valid_ids:
        if session_id not in seen:
            result.pending.append(
                Member(session_id=session_id, confidence=0.0, reason="模型没有覆盖到，先放待归类")
            )

    # 空项目没有意义，去掉
    result.projects = [project for project in result.projects if project.members]
    return result


@dataclass
class WriteSummary:
    projects: int = 0
    assigned: int = 0
    one_off: int = 0
    pending: int = 0
    manual: int = 0


def to_payload(result: ClusteringResult) -> Dict:
    """把提案序列化成 JSON，供人工确认后原样写盘。"""

    def member(item: Member) -> Dict:
        return {
            "session_id": item.session_id,
            "confidence": item.confidence,
            "reason": item.reason,
            "last_activity_at": item.last_activity_at,
        }

    return {
        "projects": [
            {
                "name": project.name,
                "slug": project.slug,
                "sessions": [member(item) for item in project.members],
            }
            for project in result.projects
        ],
        "one_off": [member(item) for item in result.one_off],
        "pending": [member(item) for item in result.pending],
    }


def from_payload(payload: Dict) -> ClusteringResult:
    """从磁盘上的提案文件还原。会话 id 全部来自文件本身，不重新问模型。"""

    ids = [item["session_id"] for project in payload.get("projects", []) for item in project.get("sessions", [])]
    ids += [item["session_id"] for item in payload.get("one_off", [])]
    ids += [item["session_id"] for item in payload.get("pending", [])]
    return parse_clustering(payload, ids)


def _unique_slug(slug: str, used: set) -> str:
    """同一批里两个项目抢同一个 slug 时，第二个加 -2、-3。"""

    candidate = slug
    index = 2
    while candidate in used:
        candidate = "{}-{}".format(slug, index)
        index += 1
    used.add(candidate)
    return candidate


def assign_session(
    session_id: str,
    slug: str,
    store_obj: store.Store,
    db_path=None,
    reason: str = "",
    now: Optional[float] = None,
) -> Tuple[Optional[store.SessionEntry], store.SessionEntry]:
    """把一条会话手动归到某个项目，标记 manual=True（以后自动分类不覆盖）。

    返回 (改之前, 改之后)。只改这一条，其它归属不动。
    """

    if store_obj.get_project(slug) is None:
        raise ValueError("没有这个项目：{}".format(slug))

    before = store_obj.get_session(session_id)
    meta = db.get_session(session_id, db_path=db_path)

    if meta is not None:
        source = meta.source
        last_activity = store.now_iso(meta.activity_at)
    else:
        source = before.source if before else ""
        last_activity = before.last_activity_at if before else None

    entry = store.SessionEntry(
        session_id=session_id,
        bucket="project",
        project=slug,
        confidence=1.0,
        reason=reason.strip() or "用户手动指定",
        manual=True,
        source=source,
        last_activity_at=last_activity,
    )
    # force=True：用户明确要求改，就算是之前手改过的也允许重设
    store_obj.upsert_session(entry, force=True, now=now)
    return before, entry


def apply_to_store(
    result: ClusteringResult,
    store_obj: store.Store,
    manual_assignments: Optional[Dict[str, str]] = None,
) -> WriteSummary:
    """写 index.json 与 sessions.json。

    手动指定（``session_id -> slug``）优先：先把它从自动结果里摘掉，再放到目标项目，
    并标记 ``manual=True``——以后自动分类不会覆盖（store 会抛 ManualOverride）。
    """

    manual_assignments = dict(manual_assignments or {})
    summary = WriteSummary()

    # 手动指定的目标项目必须已经存在，避免打错 slug 悄悄建出一个空项目
    for session_id, slug in manual_assignments.items():
        if store_obj.get_project(slug) is None and not any(
            project.slug == slug for project in result.projects
        ):
            raise ValueError(
                "手动指定的项目不存在：{}（会话 {}）".format(slug, session_id[:12])
            )

    # 把手动指定的会话从自动结果里摘出来
    for project in result.projects:
        for member in list(project.members):
            if member.session_id in manual_assignments:
                project.members.remove(member)
    for bucket in (result.one_off, result.pending):
        for member in list(bucket):
            if member.session_id in manual_assignments:
                bucket.remove(member)

    used_slugs: set = set()

    for project in result.projects:
        if not project.members:
            continue
        project.slug = _unique_slug(project.slug, used_slugs)
        store_obj.upsert_project(project.slug, project.name, status="active", tags=[])
        store_obj.ensure_project_files(project.slug)
        summary.projects += 1
        for member in project.members:
            if member.confidence < CONFIDENCE_THRESHOLD:
                # SPEC 第 4 节：置信度不到 0.8 不自动归位，进「待归类」等人工判断
                store_obj.upsert_session(
                    store.SessionEntry(
                        session_id=member.session_id,
                        bucket="pending",
                        confidence=member.confidence,
                        reason="置信度 {:.2f} 低于 {:.1f}：{}".format(
                            member.confidence, CONFIDENCE_THRESHOLD, member.reason
                        ),
                    )
                )
                summary.pending += 1
                continue
            store_obj.upsert_session(
                store.SessionEntry(
                    session_id=member.session_id,
                    bucket="project",
                    project=project.slug,
                    confidence=member.confidence,
                    reason=member.reason,
                    last_activity_at=member.last_activity_at or None,
                )
            )
            summary.assigned += 1

    for member in result.one_off:
        store_obj.upsert_session(
            store.SessionEntry(
                session_id=member.session_id,
                bucket="one_off",
                confidence=member.confidence,
                reason=member.reason,
            )
        )
        summary.one_off += 1

    for member in result.pending:
        store_obj.upsert_session(
            store.SessionEntry(
                session_id=member.session_id,
                bucket="pending",
                confidence=member.confidence,
                reason=member.reason,
            )
        )
        summary.pending += 1

    for session_id, slug in manual_assignments.items():
        store_obj.upsert_session(
            store.SessionEntry(
                session_id=session_id,
                bucket="project",
                project=slug,
                confidence=1.0,
                reason="用户手动指定",
                manual=True,
            )
        )
        summary.assigned += 1
        summary.manual += 1

    return summary


def cluster(
    days: int = 7,
    store_obj: Optional[store.Store] = None,
    client: Optional[summarize.Client] = None,
    db_path=None,
    now: Optional[float] = None,
    max_tokens: int = MAX_TOKENS,
) -> ClusteringResult:
    """一次聚类，只返回提案，不写盘。"""

    store_obj = store_obj or store.Store()
    inputs, missing = load_inputs(days=days, store_obj=store_obj, db_path=db_path, now=now)
    if not inputs:
        return ClusteringResult(
            warnings=["窗口内没有可归类的会话（缺摘要：{} 条）".format(len(missing))]
        )

    def default_call(prompt: str, system: Optional[str], budget: int) -> str:
        return llm.complete(prompt, system=system, max_tokens=budget)

    call = client or default_call
    text = call(build_prompt(inputs), SYSTEM_PROMPT, max_tokens)
    payload = llm.extract_json(text)
    if not isinstance(payload, dict):
        raise llm.LLMError(
            "归类结果顶层应该是 JSON 对象，实际是 {}".format(type(payload).__name__)
        )

    result = parse_clustering(payload, [item.session_id for item in inputs])
    if missing:
        result.warnings.append("有 {} 条会话没有摘要，未参与归类".format(len(missing)))
    return result
