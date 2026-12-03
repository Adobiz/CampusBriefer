"""日报 / 晚报 / 周报简报。

所有简报都输出 ``DeliveryEnvelope``，并通过 ``card.render_digest_card``
同时带上互动卡片 JSON 与纯 Markdown 两副面孔。

硬性要求：

- 每份简报都带"数据截止说明"；若涉及 export 档来源，必须写
  ``数据截至 MM-DD HH:MM，{平台} 侧数据可能滞后``。
- 空分组直接跳过（例如数据里没有课表条目，不报错、不造占位）。
- 冲突条目不进普通待办组，单独进"需人工确认"组。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ..models import (
    EvidenceType,
    Item,
    ItemKind,
    ItemStatus,
    Platform,
    Source,
    SourceTier,
    utcnow,
)
from .card import (
    _aware,
    _now,
    clip_text,
    format_dt,
    format_hm,
    platform_label,
    render_digest_card,
)
from .sender import Action, DeliveryEnvelope

MAX_DIGEST_ACTIONS = 8
STALE_AFTER = timedelta(hours=24)
EXPORT_EVIDENCE = {EvidenceType.EXPORT, EvidenceType.EXPORT_AUTOMATION}
SCHEDULE_KINDS = {ItemKind.LIVE, ItemKind.ATTENDANCE}


# ---------------------------------------------------------------- 小工具


def _items_of(items: list[Item]) -> list[Item]:
    return list(items)


def _sources_of(item: Item, sources_by_item: dict[str, list[Source]]) -> list[Source]:
    if item.id in sources_by_item:
        return list(sources_by_item[item.id])
    return list(item.sources)


def _due_key(item: Item) -> tuple[datetime, str]:
    return (_aware(item.due_at) if item.due_at else datetime.max.replace(tzinfo=_aware(utcnow()).tzinfo), item.id)


def _course(item: Item) -> str:
    return item.course_id or ""


def _due_line(item: Item, now: datetime, *, overdue: bool = False, prefix: str = "") -> str:
    due = format_dt(item.due_at, now)
    course = f"（{_course(item)}）" if _course(item) else ""
    marks = "".join(["[已逾期] " if overdue else "", prefix])
    return f"{marks}{due} {item.title}{course}"


def _priority_line(item: Item, now: datetime) -> str:
    due = format_dt(item.due_at, now) if item.due_at else "未识别"
    course = f"（{_course(item)}）" if _course(item) else ""
    return f"{item.priority_score:.2f} {item.title}{course}，截止 {due}"


def _schedule_line(item: Item) -> str:
    course = f"（{_course(item)}）" if _course(item) else ""
    return f"{format_hm(item.start_at)} {item.title}{course}"


def _conflict_line(item: Item, now: datetime) -> str:
    fields = "、".join(c.field for c in item.conflicts) or "未标注"
    return f"{item.title}（冲突字段：{fields}）"


def _action_text(item: Item) -> str:
    return f"查看原文 · {clip_text(item.title, 16)}"


def _build_actions(
    shown_items: list[Item],
    sources_by_item: dict[str, list[Source]],
) -> list[Action]:
    """给简报挂可追溯按钮：每条业务最多一个 URL，去重后截断。"""
    actions: list[Action] = []
    seen: set[str] = set()
    for item in shown_items:
        for source in _sources_of(item, sources_by_item):
            if source.url and source.url not in seen:
                seen.add(source.url)
                actions.append(Action(title=_action_text(item), url=source.url))
                break
        if len(actions) >= MAX_DIGEST_ACTIONS:
            break
    return actions


def _export_platforms(
    items: list[Item],
    sources_by_item: dict[str, list[Source]],
) -> list[Platform]:
    platforms: list[Platform] = []
    for item in items:
        sources = _sources_of(item, sources_by_item)
        is_export = item.source_tier == SourceTier.EXPORT or any(
            s.evidence_type in EXPORT_EVIDENCE for s in sources
        )
        if not is_export:
            continue
        for source in sources:
            if source.platform not in platforms:
                platforms.append(source.platform)
    return platforms


def _data_cutoff_note(
    items: list[Item],
    sources_by_item: dict[str, list[Source]],
    now: datetime,
) -> str:
    now_text = format_dt(now, now)
    platforms = _export_platforms(items, sources_by_item)
    if not platforms:
        return f"数据截至 {now_text}"
    labels = "、".join(platform_label(p) for p in platforms)
    return f"数据截至 {now_text}，{labels} 侧数据可能滞后"


# ---------------------------------------------------------------- 组 -> 信封


def _groups_envelope(
    *,
    digest_key: str,
    title: str,
    groups: list[dict[str, Any]],
    shown_items: list[Item],
    sources_by_item: dict[str, list[Source]],
    now: datetime,
) -> DeliveryEnvelope:
    note = _data_cutoff_note(shown_items, sources_by_item, now)
    actions = _build_actions(shown_items, sources_by_item)
    export_platforms = _export_platforms(shown_items, sources_by_item)
    tags = ["digest", digest_key]
    tags.extend(platform_label(p) for p in export_platforms)
    if export_platforms:
        tags.append("数据可能滞后")

    envelope = render_digest_card(
        title,
        groups,
        now=now,
        subtitle=f"{format_dt(now, now)} 生成",
        footer_lines=[note],
        actions=actions,
        tags=tags,
        card_type_tag="digest",
        meta={
            "digest": digest_key,
            "item_ids": [item.id for item in shown_items],
            "data_cutoff_note": note,
            "export_platforms": [p.value for p in export_platforms],
            "data_as_of": now.isoformat(),
        },
    )
    return envelope


def _collect_actions(items: list[Item]) -> list[Item]:
    """保持首次出现顺序去重（同一 item 不因多个分组重复计数）。"""
    seen: set[str] = set()
    out: list[Item] = []
    for item in items:
        if item.id in seen:
            continue
        seen.add(item.id)
        out.append(item)
    return out


# ---------------------------------------------------------------- 早报


def build_morning_digest(
    items: list[Item],
    sources_by_item: dict[str, list[Source]],
    now: datetime,
) -> DeliveryEnvelope:
    """今日待办 + 24h 内截止 + 今日课表（可缺省） + 逾期未完成。"""
    now = _now(now)
    today = now.date()
    open_items = [i for i in _items_of(items) if i.status == ItemStatus.OPEN]

    overdue: list[Item] = []
    today_items: list[Item] = []
    within_24h: list[Item] = []
    for item in sorted(open_items, key=_due_key):
        if item.due_at is None:
            continue
        due = _aware(item.due_at)
        if due < now:
            overdue.append(item)
        elif due.date() == today:
            today_items.append(item)
        elif due <= now + timedelta(hours=24):
            within_24h.append(item)

    schedule: list[Item] = [
        item
        for item in sorted(open_items, key=_due_key)
        if item.start_at is not None
        and _aware(item.start_at).date() == today
        and item.kind in SCHEDULE_KINDS
    ]
    conflicts = [i for i in _items_of(items) if i.status == ItemStatus.CONFLICT]

    groups: list[dict[str, Any]] = []
    if today_items:
        groups.append(
            {"title": "今日待办", "lines": [_due_line(i, now) for i in today_items]}
        )
    if within_24h:
        groups.append(
            {"title": "24 小时内截止", "lines": [_due_line(i, now) for i in within_24h]}
        )
    if schedule:
        groups.append({"title": "今日课表", "lines": [_schedule_line(i) for i in schedule]})
    if overdue:
        groups.append(
            {
                "title": "逾期未完成",
                "lines": [_due_line(i, now, overdue=True) for i in overdue],
            }
        )
    if conflicts:
        groups.append(
            {"title": "需人工确认（冲突）", "lines": [_conflict_line(i, now) for i in conflicts]}
        )

    shown = _collect_actions(today_items + within_24h + schedule + overdue + conflicts)
    return _groups_envelope(
        digest_key="morning",
        title="今日早报",
        groups=groups,
        shown_items=shown,
        sources_by_item=sources_by_item,
        now=now,
    )


# ---------------------------------------------------------------- 晚报


def build_evening_digest(
    items: list[Item],
    sources_by_item: dict[str, list[Source]],
    now: datetime,
) -> DeliveryEnvelope:
    """明日待办 + 48h 内即将到期（与明日去重） + 逾期未完成。"""
    now = _now(now)
    tomorrow = (now + timedelta(days=1)).date()
    open_items = [i for i in _items_of(items) if i.status == ItemStatus.OPEN]

    overdue: list[Item] = []
    tomorrow_items: list[Item] = []
    upcoming: list[Item] = []
    shown_tomorrow: set[str] = set()
    for item in sorted(open_items, key=_due_key):
        if item.due_at is None:
            continue
        due = _aware(item.due_at)
        if due < now:
            overdue.append(item)
        elif due.date() == tomorrow:
            tomorrow_items.append(item)
            shown_tomorrow.add(item.id)
        elif due <= now + timedelta(hours=48):
            upcoming.append(item)

    upcoming = [i for i in upcoming if i.id not in shown_tomorrow]
    conflicts = [i for i in _items_of(items) if i.status == ItemStatus.CONFLICT]

    groups: list[dict[str, Any]] = []
    if tomorrow_items:
        groups.append(
            {"title": "明日待办", "lines": [_due_line(i, now) for i in tomorrow_items]}
        )
    if upcoming:
        groups.append(
            {"title": "即将到期（48 小时内）", "lines": [_due_line(i, now) for i in upcoming]}
        )
    if overdue:
        groups.append(
            {
                "title": "逾期未完成",
                "lines": [_due_line(i, now, overdue=True) for i in overdue],
            }
        )
    if conflicts:
        groups.append(
            {"title": "需人工确认（冲突）", "lines": [_conflict_line(i, now) for i in conflicts]}
        )

    shown = _collect_actions(tomorrow_items + upcoming + overdue + conflicts)
    return _groups_envelope(
        digest_key="evening",
        title="今晚简报",
        groups=groups,
        shown_items=shown,
        sources_by_item=sources_by_item,
        now=now,
    )


# ---------------------------------------------------------------- 周报


def _coverage_lines(
    items: list[Item],
    sources_by_item: dict[str, list[Source]],
    now: datetime,
) -> list[str]:
    counts: dict[Platform, int] = {}
    as_of: dict[Platform, datetime | None] = {}

    for item in items:
        sources = _sources_of(item, sources_by_item)
        platforms = {s.platform for s in sources}
        for platform in platforms:
            counts[platform] = counts.get(platform, 0) + 1
        for source in sources:
            candidate = source.fetched_at
            if item.source_tier == SourceTier.EXPORT and item.data_as_of is not None:
                candidate = item.data_as_of
            previous = as_of.get(source.platform)
            if candidate is not None and (previous is None or _aware(candidate) > _aware(previous)):
                as_of[source.platform] = candidate

    lines: list[str] = []
    for platform in sorted(counts, key=lambda p: p.value):
        count = counts[platform]
        moment = as_of.get(platform)
        if moment is None:
            lines.append(f"{platform_label(platform)}：{count} 条，数据截至 未知，是否滞后：未知")
            continue
        lagging = (_aware(now) - _aware(moment)) > STALE_AFTER
        lines.append(
            f"{platform_label(platform)}：{count} 条，数据截至 "
            f"{format_dt(moment, now)}，是否滞后：{'是' if lagging else '否'}"
        )
    return lines


def build_weekly_digest(
    items: list[Item],
    sources_by_item: dict[str, list[Source]],
    now: datetime,
    *,
    limit: int = 5,
) -> DeliveryEnvelope:
    """本周重点（priority 前 N） + 逾期追踪 + 各来源覆盖度。"""
    now = _now(now)
    open_items = [i for i in _items_of(items) if i.status == ItemStatus.OPEN]
    overdue = sorted(
        [i for i in open_items if i.due_at is not None and _aware(i.due_at) < now],
        key=_due_key,
    )
    prioritized = sorted(
        open_items,
        key=lambda i: (
            -float(i.priority_score),
            _aware(i.due_at) if i.due_at else datetime.max.replace(tzinfo=now.tzinfo),
            i.id,
        ),
    )[: max(int(limit), 0)]
    conflicts = [i for i in _items_of(items) if i.status == ItemStatus.CONFLICT]
    coverage = _coverage_lines(_items_of(items), sources_by_item, now)

    groups: list[dict[str, Any]] = []
    if prioritized:
        groups.append(
            {"title": "本周重点", "lines": [_priority_line(i, now) for i in prioritized]}
        )
    if overdue:
        groups.append(
            {
                "title": "逾期追踪",
                "lines": [_due_line(i, now, overdue=True) for i in overdue],
            }
        )
    if conflicts:
        groups.append(
            {"title": "需人工确认（冲突）", "lines": [_conflict_line(i, now) for i in conflicts]}
        )
    if coverage:
        groups.append({"title": "各来源覆盖度", "lines": coverage})

    shown = _collect_actions(prioritized + overdue + conflicts)
    return _groups_envelope(
        digest_key="weekly",
        title="本周简报",
        groups=groups,
        shown_items=shown,
        sources_by_item=sources_by_item,
        now=now,
    )


# ---------------------------------------------------------------- Markdown


def to_markdown(envelope: DeliveryEnvelope) -> str:
    """把信封渲染成纯 Markdown，便于贴群公告或邮件。

    分组标题（``【...】``）渲染成 ``##``，其余正文行渲染成列表项。
    """
    out: list[str] = [f"# {envelope.title}"]
    if envelope.subtitle:
        out.append(f"> {envelope.subtitle}")
    if envelope.tags:
        out.append(" ".join(f"`{tag}`" for tag in envelope.tags))
    out.append("")
    for line in envelope.lines:
        if line.startswith("【") and line.endswith("】"):
            out.append(f"## {line[1:-1]}")
        else:
            out.append(f"- {line}")
    if envelope.actions:
        out.append("")
        for action in envelope.actions:
            if action.url:
                out.append(f"- [{action.title}]({action.url})")
            else:
                out.append(f"- {action.title}（无链接）")
    return "\n".join(out)
