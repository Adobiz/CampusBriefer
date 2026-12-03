"""语义层最小核心：RawEvent -> Item 的规则抽取 + 溯源片段。

这里不依赖任何外部模型。`RuleExtractor` 是启发式兜底，
`PassthroughExtractor` 用于已经结构化的平台（如钉钉待办）。

工程约束（docs/ARCHITECTURE.md §5）：
- 溯源片段 `excerpt` 必须能从 `body_raw` 里原样切回来（`span` = "start:end"）。
- 时间统一归一化为带时区 datetime；解析不出来的原文表述留在 `due_expr_raw`。
- 平台私有 payload 原样留在 `events.payload_json`，本层只做映射。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, ClassVar, Protocol, runtime_checkable

from .connectors.base import payload_field
from .models import EvidenceType, Item, ItemKind, RawEvent, Source

TZ_CN = timezone(timedelta(hours=8))

EXCERPT_LIMIT = 120

_EPOCH_RE = re.compile(r"^[+-]?\d{10,}$")

_ISO_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d",
    "%Y年%m月%d日 %H:%M",
    "%Y年%m月%d日",
)

# event_type -> kind。payload 里的 type/kind/category 优先。
_EVENT_KIND: dict[str, ItemKind] = {
    "assignment": ItemKind.ASSIGNMENT,
    "homework": ItemKind.ASSIGNMENT,
    "homework_review": ItemKind.HOMEWORK_REVIEW,
    "exam": ItemKind.EXAM,
    "quiz": ItemKind.QUIZ,
    "attendance": ItemKind.ATTENDANCE,
    "checkin": ItemKind.ATTENDANCE,
    "check_in": ItemKind.ATTENDANCE,
    "live": ItemKind.LIVE,
    "notice": ItemKind.NOTICE,
    "announcement": ItemKind.NOTICE,
    "message": ItemKind.NOTICE,
    "todo": ItemKind.OTHER,
    "task": ItemKind.OTHER,
    "admin": ItemKind.ADMIN,
    "grade": ItemKind.OTHER,
}


# ---------------------------------------------------------------- 时间解析


def _from_epoch(value: float) -> datetime | None:
    if abs(value) >= 1e11:  # 毫秒时间戳
        value = value / 1000.0
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc).astimezone(TZ_CN)
    except (OverflowError, OSError, ValueError):
        return None


def _from_iso(text: str) -> datetime | None:
    raw = text.strip()
    if not raw:
        return None
    candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        return datetime.fromisoformat(candidate)
    except ValueError:
        pass
    for fmt in _ISO_FORMATS:
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def parse_datetime(value: Any) -> datetime | None:
    """ISO 8601 / 日期字符串 / epoch 秒 / epoch 毫秒 -> 带时区 datetime。

    解析不出来返回 None；naive 时间按 Asia/Shanghai 解释（项目默认时区）。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        dt: datetime | None = value
    elif isinstance(value, (int, float)):
        dt = _from_epoch(float(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if _EPOCH_RE.match(text):
            dt = _from_epoch(float(text))
        else:
            dt = _from_iso(text)
    else:
        return None

    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_CN)
    return dt


# ---------------------------------------------------------------- 字段工具


def stringify(value: Any) -> str | None:
    """把任意 payload 值变成非空字符串；dict/list 走 JSON。"""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, default=str)
    else:
        text = str(value)
    return text if text.strip() else None


def coerce_kind(value: Any) -> ItemKind | None:
    if value is None:
        return None
    if isinstance(value, ItemKind):
        return value
    text = str(value).strip().lower()
    if not text:
        return None
    try:
        return ItemKind(text)
    except ValueError:
        pass
    return _EVENT_KIND.get(text)


def resolve_kind(event_type: str, payload: dict[str, Any] | None = None) -> ItemKind:
    payload = payload or {}
    for key in ("type", "kind", "category", "itemType"):
        override = coerce_kind(payload.get(key))
        if override is not None:
            return override
    return _EVENT_KIND.get(str(event_type or "").strip().lower(), ItemKind.OTHER)


def course_hint_of(raw: RawEvent) -> str | None:
    """payload 里的课程提示，去重软键用。"""
    payload = raw.payload or {}
    return stringify(payload_field(payload, "courseName", "course_name", "courseId"))


def item_id_for(raw: RawEvent) -> str:
    """稳定可复现的 item id：优先用 payload 的 itemId/item_id。"""
    payload = raw.payload or {}
    explicit = payload_field(payload, "itemId", "item_id")
    if explicit is not None and str(explicit).strip():
        return str(explicit)
    platform = raw.platform.value if hasattr(raw.platform, "value") else str(raw.platform)
    digest = hashlib.sha256(f"{platform}:{raw.external_id}".encode()).hexdigest()[:16]
    return f"itm_{digest}"


def _evidence_type(payload: dict[str, Any]) -> EvidenceType:
    value = payload_field(payload, "evidence_type", "evidenceType")
    if value is None:
        return EvidenceType.API
    try:
        return EvidenceType(str(value).strip().lower())
    except ValueError:
        return EvidenceType.API


def _source_url(payload: dict[str, Any]) -> str | None:
    return stringify(payload_field(payload, "url", "link", "href"))


def _excerpt_and_span(body: str | None) -> tuple[str | None, str | None]:
    if not body:
        return None, None
    excerpt = body[:EXCERPT_LIMIT]
    if not excerpt.strip():
        return None, None
    return excerpt, f"0:{len(excerpt)}"


# ---------------------------------------------------------------- Extractor


@runtime_checkable
class Extractor(Protocol):
    """抽取器契约：RawEvent -> Item（含 sources 与溯源片段）。"""

    extractor_name: str

    def extract(self, raw: RawEvent) -> Item:  # pragma: no cover - 协议声明
        ...


class RuleExtractor:
    """不依赖外部模型的启发式抽取。字段候选名可通过类属性覆盖。"""

    extractor_name: ClassVar[str] = "rule"

    title_keys: ClassVar[tuple[str, ...]] = ("title", "name", "subject", "taskName")
    body_keys: ClassVar[tuple[str, ...]] = ("content", "body", "description", "summary")
    due_keys: ClassVar[tuple[str, ...]] = ("due", "dueAt", "deadline", "endTime", "end_time")
    start_keys: ClassVar[tuple[str, ...]] = ("start", "startAt", "beginTime", "start_time")
    course_keys: ClassVar[tuple[str, ...]] = ("courseName", "course_name", "courseId")

    structured_confidence: ClassVar[float] = 0.85
    title_confidence: ClassVar[float] = 0.5
    fallback_confidence: ClassVar[float] = 0.3
    low_confidence_threshold: ClassVar[float] = 0.5

    # -- 供 ingest 复用（不改变 Extractor 协议：协议仍只要求 extract） --

    def course_hint(self, raw: RawEvent) -> str | None:
        payload = raw.payload or {}
        return stringify(payload_field(payload, *self.course_keys))

    def extract(self, raw: RawEvent) -> Item:
        payload = raw.payload or {}

        title_value = payload_field(payload, *self.title_keys)
        title = stringify(title_value) or f"{raw.event_type}:{raw.external_id}"

        body_raw = stringify(payload_field(payload, *self.body_keys))

        due_value = payload_field(payload, *self.due_keys)
        due_at = parse_datetime(due_value)
        start_at = parse_datetime(payload_field(payload, *self.start_keys))

        if due_at is not None:
            confidence = self.structured_confidence
        elif title_value is not None:
            confidence = self.title_confidence
        else:
            confidence = self.fallback_confidence

        excerpt, span = _excerpt_and_span(body_raw)
        raw.ensure_hash()

        return Item(
            id=item_id_for(raw),
            kind=resolve_kind(raw.event_type, payload),
            title=title,
            body_raw=body_raw,
            due_at=due_at,
            due_expr_raw=stringify(due_value) if isinstance(due_value, str) else None,
            start_at=start_at,
            confidence=confidence,
            requires_confirmation=confidence < self.low_confidence_threshold,
            sources=[
                build_source(raw, excerpt=excerpt, span=span, payload=payload)
            ],
        )


def build_source(
    raw: RawEvent,
    *,
    excerpt: str | None,
    span: str | None,
    payload: dict[str, Any] | None = None,
) -> Source:
    """构造一条证据。单独抽出来，Passthrough 复用同一套溯源规则。"""
    payload = payload if payload is not None else (raw.payload or {})
    return Source(
        platform=raw.platform,
        external_id=raw.external_id,
        evidence_type=_evidence_type(payload),
        url=_source_url(payload),
        published_at=raw.occurred_at,
        fetched_at=raw.fetched_at,
        raw_hash=raw.ensure_hash(),
        excerpt=excerpt,
        span=span,
        snapshot_ref=raw.raw_ref,
    )


class PassthroughExtractor(RuleExtractor):
    """已结构化平台的直通抽取（钉钉待办等）：认更多归一化键名，命中即高置信。"""

    extractor_name = "passthrough"

    title_keys = ("title", "name", "subject", "taskName", "itemName", "summary")
    body_keys = ("content", "body", "description", "detail", "remark")
    due_keys = ("due", "due_at", "dueAt", "deadline", "endTime", "end_time", "finishTime")
    start_keys = ("start", "start_at", "startAt", "beginTime", "start_time")
    course_keys = ("courseName", "course_name", "courseId", "course_id")

    structured_confidence = 0.9
    title_confidence = 0.7
    fallback_confidence = 0.3
