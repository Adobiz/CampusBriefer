"""摄取流水线：RawEvent -> (events 表) -> Item -> 软键去重合并 -> 审计。

三层语义：

1. **硬键幂等**：``(platform, external_id)`` 命中 events 表即视为重复，
   整条跳过，不产生任何 item/source 写入。
2. **软键去重**：``(kind, 归一化标题, course_key, 截止时间 ±24h)`` 命中已有 item
   时不新建，把新 Source 挂上去；来源间 due_at 不一致则标 CONFLICT 并留冲突记录。
3. **审计**：每次处理的结局（created / merged / merge_conflict / duplicate_skipped /
   extract_failed）都落一条 ``action="ingest"`` 的 append-only 审计。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from .extract import Extractor, build_source, course_hint_of, item_id_for
from .models import (
    Conflict,
    ConflictValue,
    Item,
    ItemStatus,
    Platform,
    RawEvent,
    Source,
    utcnow,
)
from .store import Store

#: 软键的截止时间窗口。
MERGE_WINDOW = timedelta(hours=24)

_STRIP_RE = re.compile(r"[\s\W_]+", re.UNICODE)


# ---------------------------------------------------------------- 归一化


def normalize_title(text: str | None) -> str:
    """归一化标题：NFKC（全角→半角）+ 小写 + 去掉空白与标点。"""
    if not text:
        return ""
    folded = unicodedata.normalize("NFKC", str(text)).lower()
    return _STRIP_RE.sub("", folded)


def normalize_key(text: str | None) -> str:
    """course_key 归一化，规则与标题一致。"""
    return normalize_title(text)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        from .extract import TZ_CN

        return dt.replace(tzinfo=TZ_CN)
    return dt


# ---------------------------------------------------------------- 统计


@dataclass
class IngestStats:
    new_items: int = 0
    updated_items: int = 0
    skipped: int = 0
    duplicates: int = 0
    conflicts_detected: int = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


# ---------------------------------------------------------------- 冲突检测


def _platform_of(item: Item, fallback: Platform) -> Platform:
    if item.sources:
        return item.sources[0].platform
    return fallback


def detect_due_conflict(
    existing: Item,
    incoming: Item,
    source: Source,
    *,
    window: timedelta = MERGE_WINDOW,
) -> Conflict | None:
    """比较簇内已有时刻与本次抽取时刻。

    - 两侧都有 due_at 且相差 <= window：无冲突。
    - 相差 > window，或一侧缺失（"不一致"）：产出 due_at 冲突，取最早。
    - 同样的冲突已经记录过则不重复追加。
    """
    old_due = _aware(existing.due_at)
    new_due = _aware(incoming.due_at)

    if old_due is None and new_due is None:
        return None
    if old_due is not None and new_due is not None:
        if abs(old_due - new_due) <= window:
            return None

    values: list[ConflictValue] = []
    if old_due is not None:
        platform = _platform_of(existing, source.platform)
        values.append(
            ConflictValue(
                value=old_due.isoformat(),
                platform=platform,
                source_ref=f"{platform.value}:existing",
            )
        )
    if new_due is not None:
        values.append(
            ConflictValue(
                value=new_due.isoformat(),
                platform=source.platform,
                source_ref=f"{source.platform.value}:{source.external_id}",
            )
        )

    signature = {(v.value, v.platform.value) for v in values}
    for conflict in existing.conflicts:
        if conflict.field != "due_at":
            continue
        if {(v.value, v.platform.value) for v in conflict.values} == signature:
            return None

    return Conflict(
        field="due_at",
        values=values,
        resolution="取最早",
        needs_human=True,
    )


# ---------------------------------------------------------------- 摄取


def _event_ref(raw: RawEvent) -> str:
    return f"{raw.platform.value}:{raw.external_id}"


def _resolve_course_key(extractor: Extractor, raw: RawEvent) -> str:
    hint_getter = getattr(extractor, "course_hint", None)
    hint = hint_getter(raw) if callable(hint_getter) else None
    if hint is None:
        hint = course_hint_of(raw)
    return normalize_key(hint)


async def ingest_events(
    store: Store,
    events: list[RawEvent],
    extractor: Extractor,
    *,
    dry_run: bool = False,
) -> IngestStats:
    """吃一批 RawEvent，幂等落库并做跨平台合并。

    ``dry_run=True`` 只做判定与统计，不写 events/items/sources/audit。
    注意：dry-run 的软键去重只看已提交的库，同一批次内新建的 item 互相不可见。
    """
    stats = IngestStats()

    for raw in events:
        if not str(raw.external_id or "").strip():
            stats.skipped += 1
            continue

        raw.ensure_hash()

        # 1) 硬键幂等
        if dry_run:
            is_new = store.get_event(raw.platform, raw.external_id) is None
        else:
            is_new, _ = store.upsert_event(raw)

        if not is_new:
            stats.duplicates += 1
            if not dry_run:
                store.audit(
                    "ingest",
                    "event",
                    _event_ref(raw),
                    detail={"outcome": "duplicate_skipped"},
                )
            continue

        # 2) 抽取
        try:
            item = extractor.extract(raw)
        except Exception as exc:  # 单个事件抽取失败不拖垮整批
            stats.skipped += 1
            if not dry_run:
                store.audit(
                    "ingest",
                    "event",
                    _event_ref(raw),
                    detail={"outcome": "extract_failed", "error": repr(exc)},
                )
            continue

        item.id = item_id_for(raw) or item.id
        norm_title = normalize_title(item.title)
        course_key = normalize_key(item.course_id) or _resolve_course_key(extractor, raw)
        source = (
            item.sources[0]
            if item.sources
            else build_source(raw, excerpt=None, span=None, payload=raw.payload or {})
        )

        # 3) 软键去重：先看显式 id，再看 (kind, 标题, 课程, 时间窗)
        candidate = store.get_item(item.id) or store.find_merge_candidate(
            kind=item.kind,
            norm_title=norm_title,
            course_key=course_key,
            due_at=item.due_at,
            exclude_item_id=item.id,
        )

        if candidate is None:
            stats.new_items += 1
            if not dry_run:
                store.upsert_item(item)
                store.set_merge_key(item.id, norm_title, course_key)
                for src in item.sources:
                    store.add_source(item.id, src)
                store.mark_event(raw.platform, raw.external_id, item.id, processed=True)
                store.audit(
                    "ingest",
                    "item",
                    item.id,
                    detail={
                        "outcome": "created",
                        "event": _event_ref(raw),
                        "kind": item.kind.value,
                        "norm_title": norm_title,
                        "course_key": course_key,
                    },
                )
            continue

        # 4) 合并到已有 item
        outcome = "merged"
        conflict = detect_due_conflict(candidate, item, source)

        if not dry_run:
            store.add_source(candidate.id, source)

        if conflict is not None:
            stats.conflicts_detected += 1
            outcome = "merge_conflict"
            if not dry_run:
                candidate.conflicts.append(conflict)
                candidate.status = ItemStatus.CONFLICT
                candidate.last_updated_at = utcnow()
                store.upsert_item(candidate)
        else:
            stats.updated_items += 1
            if not dry_run:
                if candidate.due_at is None and item.due_at is not None:
                    candidate.due_at = item.due_at
                candidate.last_updated_at = utcnow()
                store.upsert_item(candidate)

        if not dry_run:
            store.mark_event(raw.platform, raw.external_id, candidate.id, processed=True)
            store.audit(
                "ingest",
                "item",
                candidate.id,
                detail={
                    "outcome": outcome,
                    "event": _event_ref(raw),
                    "kind": candidate.kind.value,
                    "conflicts": len(candidate.conflicts),
                },
            )

    return stats


# ---------------------------------------------------------------- 对账


def reconcile_items(store: Store, *, now: datetime | None = None) -> int:
    """把 ``due_at < now`` 且 ``status == OPEN`` 的 item 置为 EXPIRED。

    不碰 CONFLICT（等人工裁决），也不碰 DONE / CANCELLED。
    返回改动条数，逐条写审计。
    """
    current = _aware(now) or utcnow()
    changed = 0

    for item in store.list_items(status=ItemStatus.OPEN):
        due = _aware(item.due_at)
        if due is None or due >= current:
            continue
        item.status = ItemStatus.EXPIRED
        item.last_updated_at = current
        store.upsert_item(item)
        store.audit(
            "reconcile",
            "item",
            item.id,
            detail={
                "from": ItemStatus.OPEN.value,
                "to": ItemStatus.EXPIRED.value,
                "due_at": due.isoformat(),
                "now": current.isoformat(),
            },
        )
        changed += 1

    return changed


__all__ = [
    "IngestStats",
    "MERGE_WINDOW",
    "detect_due_conflict",
    "ingest_events",
    "normalize_key",
    "normalize_title",
    "reconcile_items",
]
