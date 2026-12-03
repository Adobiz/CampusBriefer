"""钉钉互动卡片渲染：统一事务 -> ``DeliveryEnvelope``（内含卡片 JSON）。

设计原则（对应 docs/DELIVERY-SPEC.md）：

1. **可追溯**：每张卡至少一个按钮指向源平台 URL；没有 URL 时按钮文案
   「查看原文」、url 为空，绝不伪造链接。
2. **时效标注**：``source_tier == export`` 时摘要末尾追加
   ``数据截至 MM-DD HH:MM``；realtime 不加。
3. **冲突显式**：``status == conflict`` 或 ``conflicts`` 非空 -> 冲突卡，
   不允许降级成普通事务卡。
4. **不推无溯源内容**：所有 source 都没有 excerpt 时，摘要行改成
   「摘要不可用，仅原文」。
5. 时间统一 Asia/Shanghai，``MM-DD HH:MM``；跨年带年份。
6. ``summary_l1`` 缺失用 title + 截止时间拼；超过 100 字截断加省略号。

卡片 JSON 是纯 dict（钉钉互动卡片 / 飞书卡片同形），不依赖钉钉 SDK。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from ..models import (
    Conflict,
    Item,
    ItemKind,
    ItemStatus,
    Platform,
    Source,
    SourceTier,
    utcnow,
)
from .sender import Action, DeliveryEnvelope

TZ_CN = timezone(timedelta(hours=8))

# 固定 +08:00：中国无夏令时，不依赖 tzdata。
PLATFORM_LABELS: dict[Platform, str] = {
    Platform.DINGTALK: "钉钉",
    Platform.XXT: "学习通",
    Platform.ZHIDAO: "知到",
    Platform.YBK: "云班课",
    Platform.MANUAL: "手工",
}

TRANSACTION_KINDS: frozenset[ItemKind] = frozenset(
    {
        ItemKind.ASSIGNMENT,
        ItemKind.EXAM,
        ItemKind.QUIZ,
        ItemKind.ATTENDANCE,
        ItemKind.LIVE,
        ItemKind.ADMIN,
        ItemKind.HOMEWORK_REVIEW,
    }
)

MAX_SUMMARY_CHARS = 100
ELLIPSIS = "…"

_TEMPLATES = {
    "transaction": "blue",
    "notice": "turquoise",
    "conflict": "red",
    "digest": "indigo",
}


# ---------------------------------------------------------------- 时间/文本


def _aware(dt: datetime) -> datetime:
    """naive 视为 Asia/Shanghai；aware 转成 +08:00。"""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_CN)
    return dt.astimezone(TZ_CN)


def _now(now: datetime | None) -> datetime:
    return _aware(now) if now is not None else utcnow().astimezone(TZ_CN)


def format_dt(dt: datetime | None, now: datetime | None = None, *, with_year: bool | None = None) -> str:
    """统一时间显示：``MM-DD HH:MM``，跨年带年份。"""
    if dt is None:
        return "—"
    local = _aware(dt)
    if with_year is None:
        with_year = local.year != _now(now).year
    return local.strftime("%Y-%m-%d %H:%M" if with_year else "%m-%d %H:%M")


def format_hm(dt: datetime | None) -> str:
    return _aware(dt).strftime("%H:%M") if dt is not None else "—"


def clip_text(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    """按字符截断。总长（含省略号）不超过 limit。"""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)] + ELLIPSIS


def platform_label(platform: Platform | str) -> str:
    try:
        return PLATFORM_LABELS[Platform(platform)]
    except (ValueError, KeyError):
        return str(platform)


def _platforms_text(sources: list[Source]) -> str:
    labels: list[str] = []
    for source in sources:
        label = platform_label(source.platform)
        if label not in labels:
            labels.append(label)
    return "、".join(labels) if labels else "未知来源"


def _first_url(sources: list[Source]) -> str | None:
    for source in sources:
        if source.url:
            return source.url
    return None


def _has_excerpt(sources: list[Source]) -> bool:
    return any((s.excerpt or "").strip() for s in sources)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


# ---------------------------------------------------------------- 摘要


def summary_for(item: Item, sources: list[Source], now: datetime | None = None) -> str:
    """生成卡片摘要行。已包含时效标注 / 无溯源降级。"""
    now = _now(now)
    if not _has_excerpt(sources):
        summary = "摘要不可用，仅原文"
    elif item.summary_l1 and item.summary_l1.strip():
        summary = clip_text(item.summary_l1)
    else:
        due = format_dt(item.due_at, now) if item.due_at else "截止时间未识别"
        summary = clip_text(f"{item.title}，截止 {due}")

    if item.source_tier == SourceTier.EXPORT:
        as_of = item.data_as_of or item.last_updated_at
        # 硬规则：export 来源必须在摘要末尾交代数据截止时间。
        summary = f"{summary}，数据截至 {format_dt(as_of, now)}"
    return summary


def action_required_for(item: Item) -> str:
    if item.summary_l1 and item.summary_l1.strip():
        return clip_text(item.summary_l1)
    return clip_text(item.title)


# ---------------------------------------------------------------- 卡片 JSON


def _header(card_type: str, title: str) -> dict[str, Any]:
    return {
        "template": _TEMPLATES.get(card_type, "blue"),
        "title": {"tag": "plain_text", "content": title},
    }


def _markdown(content: str) -> dict[str, Any]:
    return {"tag": "markdown", "content": content}


def _button(title: str, url: str | None) -> dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": title},
        "type": "primary" if url else "default",
        "url": url or "",
    }


def _action_element(actions: list[Action]) -> dict[str, Any]:
    return {"tag": "action", "actions": [_button(a.title, a.url) for a in actions]}


def _source_buttons(sources: list[Source]) -> list[Action]:
    """每个有 URL 的 source 一个按钮；全无 URL 时给一个空链接兜底。"""
    buttons: list[Action] = []
    seen: set[str] = set()
    for source in sources:
        if not source.url or source.url in seen:
            continue
        seen.add(source.url)
        buttons.append(Action(title=f"查看原文 · {platform_label(source.platform)}", url=source.url))
    if not buttons:
        buttons.append(Action(title="查看原文", url=""))
    return buttons


def _base_card(card_type: str, title: str, elements: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "config": {"wide_screen_mode": True, "enable_forward": False},
        "header": _header(card_type, title),
        "elements": elements,
    }


def _source_meta(item: Item, sources: list[Source]) -> dict[str, Any]:
    return {
        "item_id": item.id,
        "kind": item.kind.value,
        "status": item.status.value,
        "source_count": len(sources),
        "source_tier": item.source_tier.value,
        "due_at": _iso(item.due_at),
        "data_as_of": _iso(item.data_as_of),
        "has_url": _first_url(sources) is not None,
        "has_excerpt": _has_excerpt(sources),
        "sources": [
            {
                "platform": s.platform.value,
                "external_id": s.external_id,
                "url": s.url or "",
                "has_excerpt": bool((s.excerpt or "").strip()),
            }
            for s in sources
        ],
    }


# ---------------------------------------------------------------- 事务/公告


def _transaction_card(
    item: Item,
    sources: list[Source],
    now: datetime,
    *,
    course_name: str | None = None,
) -> DeliveryEnvelope:
    course = course_name or item.course_id or "未标注课程"
    due = format_dt(item.due_at, now) if item.due_at else "未识别（以原文为准）"
    action_required = action_required_for(item)
    summary = summary_for(item, sources, now)
    source_line = f"来源：{len(sources)} 条（{_platforms_text(sources)}）"

    body = "\n".join(
        [
            f"**课程**：{course}",
            f"**截止**：{due}",
            f"**动作要求**：{action_required}",
        ]
    )
    elements = [
        _markdown(body),
        _markdown(f"**{source_line}**"),
        _markdown(f"摘要：{summary}"),
    ]
    tags = [item.kind.value, f"source_tier:{item.source_tier.value}"]
    tags.extend(dict.fromkeys(platform_label(s.platform) for s in sources))
    if item.requires_confirmation:
        tags.append("需人工确认")
        elements.append(_markdown("⚠ 此条需人工确认"))

    buttons = _source_buttons(sources)
    elements.append({"tag": "hr"})
    elements.append(_action_element(buttons))

    card = _base_card("transaction", item.title, elements)
    subtitle = f"{item.kind.value} · {course} · 来源 {len(sources)} 条"
    meta = _source_meta(item, sources)
    meta["card"] = card

    return DeliveryEnvelope(
        title=item.title,
        subtitle=subtitle,
        lines=[
            f"课程：{course}",
            f"截止：{due}",
            f"动作要求：{action_required}",
            source_line,
            f"摘要：{summary}",
            *(["⚠ 此条需人工确认"] if item.requires_confirmation else []),
        ],
        actions=buttons,
        tags=tags,
        card_type="transaction",
        audience_account_ids=list(item.audience_account_ids),
        meta=meta,
    )


def _notice_card(item: Item, sources: list[Source], now: datetime) -> DeliveryEnvelope:
    summary = summary_for(item, sources, now)
    source_line = f"来源：{len(sources)} 条（{_platforms_text(sources)}）"
    elements = [
        _markdown(f"**{item.title}**"),
        _markdown(f"摘要：{summary}"),
        _markdown(f"**{source_line}**"),
    ]
    buttons = _source_buttons(sources)
    elements.append({"tag": "hr"})
    elements.append(_action_element(buttons))

    card = _base_card("notice", item.title, elements)
    tags = ["notice", f"source_tier:{item.source_tier.value}"]
    tags.extend(dict.fromkeys(platform_label(s.platform) for s in sources))
    if item.requires_confirmation:
        tags.append("需人工确认")

    meta = _source_meta(item, sources)
    meta["card"] = card
    return DeliveryEnvelope(
        title=item.title,
        subtitle=f"公告 · 来源 {len(sources)} 条",
        lines=[
            f"摘要：{summary}",
            source_line,
            *(["⚠ 此条需人工确认"] if item.requires_confirmation else []),
        ],
        actions=buttons,
        tags=tags,
        card_type="notice",
        audience_account_ids=list(item.audience_account_ids),
        meta=meta,
    )


# ---------------------------------------------------------------- 冲突


def _parse_iso(value: str) -> datetime | None:
    try:
        return _aware(datetime.fromisoformat(str(value)))
    except ValueError:
        return None


def _conflict_value_text(value: str, now: datetime) -> str:
    parsed = _parse_iso(value)
    return format_dt(parsed, now) if parsed is not None else str(value)


def _suggestion(conflict: Conflict, now: datetime) -> str:
    resolution = (conflict.resolution or "").strip()
    if not resolution:
        resolution = "取最早"

    parsed: list[tuple[datetime, str, Platform]] = []
    for cv in conflict.values:
        dt = _parse_iso(cv.value)
        if dt is not None:
            parsed.append((dt, cv.value, cv.platform))

    if "最早" in resolution and parsed:
        earliest = min(parsed, key=lambda entry: entry[0])
        return f"{resolution} → {platform_label(earliest[2])}（{format_dt(earliest[0], now)}）"
    if "为准" in resolution:
        for cv in conflict.values:
            if platform_label(cv.platform) in resolution:
                return f"{resolution} → {platform_label(cv.platform)}（{_conflict_value_text(cv.value, now)}）"
    return resolution


def _conflict_card(
    item: Item,
    sources: list[Source],
    now: datetime,
    *,
    course_name: str | None = None,
) -> DeliveryEnvelope:
    lines: list[str] = []
    elements: list[dict[str, Any]] = []

    if not item.conflicts:
        lines.append("冲突字段：未标注（status=conflict）")
        elements.append(_markdown("**冲突字段**：未标注（status=conflict）"))
    else:
        for conflict in item.conflicts:
            lines.append(f"冲突字段：{conflict.field}")
            elements.append(_markdown(f"**冲突字段**：{conflict.field}"))
            for cv in conflict.values:
                text = _conflict_value_text(cv.value, now)
                line = f"{platform_label(cv.platform)}（{cv.platform.value}）：{text}"
                lines.append(line)
                elements.append(_markdown(f"**{platform_label(cv.platform)}（{cv.platform.value}）**：{text}"))
            suggestion = _suggestion(conflict, now)
            lines.append(f"建议：{suggestion}")
            elements.append(_markdown(f"**建议**：{suggestion}"))

    queue_line = "此条需人工确认，已进入人工队列（review_tasks，state=pending）"
    lines.append(queue_line)
    elements.append(_markdown(f"**⚠ 此条需人工确认**，已进入人工队列（review_tasks，state=pending）"))

    source_line = f"来源：{len(sources)} 条（{_platforms_text(sources)}）"
    lines.append(source_line)
    elements.append(_markdown(f"**{source_line}**"))

    buttons = _source_buttons(sources)
    elements.append({"tag": "hr"})
    elements.append(_action_element(buttons))

    card = _base_card("conflict", f"冲突 · {item.title}", elements)
    tags = ["conflict", "需人工确认", item.kind.value]
    tags.extend(dict.fromkeys(platform_label(s.platform) for s in sources))

    meta = _source_meta(item, sources)
    meta["conflict_fields"] = [c.field for c in item.conflicts]
    meta["needs_human"] = any(c.needs_human for c in item.conflicts) or item.requires_confirmation
    meta["card"] = card

    course = course_name or item.course_id or "未标注课程"
    return DeliveryEnvelope(
        title=f"冲突 · {item.title}",
        subtitle=f"需人工确认 · {course} · 来源 {len(sources)} 条",
        lines=lines,
        actions=buttons,
        tags=tags,
        card_type="conflict",
        audience_account_ids=list(item.audience_account_ids),
        meta=meta,
    )


# ---------------------------------------------------------------- 入口


def render_card(
    item: Item,
    sources: list[Source] | None = None,
    *,
    now: datetime | None = None,
    course_name: str | None = None,
) -> DeliveryEnvelope:
    """把一条统一事务渲染成卡片信封。

    ``sources`` 省略时用 ``item.sources``。冲突优先级最高：
    只要 ``status == conflict`` 或 ``conflicts`` 非空，就输出冲突卡。
    """
    now = _now(now)
    sources = list(sources) if sources is not None else list(item.sources)

    if item.status == ItemStatus.CONFLICT or item.conflicts:
        return _conflict_card(item, sources, now, course_name=course_name)
    if item.kind == ItemKind.NOTICE or (item.kind == ItemKind.OTHER and item.due_at is None):
        return _notice_card(item, sources, now)
    return _transaction_card(item, sources, now, course_name=course_name)


def render_digest_card(
    title: str,
    groups: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    subtitle: str = "",
    footer_lines: list[str] | None = None,
    actions: list[Action] | None = None,
    tags: list[str] | None = None,
    audience_account_ids: list[str] | None = None,
    card_type_tag: str = "digest",
    meta: dict[str, Any] | None = None,
) -> DeliveryEnvelope:
    """渲染日报/周报卡。

    ``groups`` 是 ``[{"title": "今日待办", "lines": ["...", ...]}, ...]``。
    空分组请在调用方就跳过，这里不再造分组。
    """
    now = _now(now)
    footer_lines = list(footer_lines or [])
    actions = list(actions or [])

    lines: list[str] = []
    elements: list[dict[str, Any]] = []
    clean_groups: list[dict[str, Any]] = []
    for group in groups:
        group_title = str(group.get("title") or "").strip()
        group_lines = [str(line) for line in (group.get("lines") or [])]
        if not group_title or not group_lines:
            continue
        clean_groups.append({"title": group_title, "lines": group_lines})
        lines.append(f"【{group_title}】")
        lines.extend(group_lines)
        elements.append(_markdown(f"**▌ {group_title}**"))
        elements.append(_markdown("\n".join(f"- {line}" for line in group_lines)))

    if footer_lines:
        lines.extend(footer_lines)
        elements.append({"tag": "hr"})
        elements.append(_markdown("\n".join(footer_lines)))

    if not actions and (clean_groups or footer_lines):
        # 硬规则：卡片必须可追溯；简报无任何源链接时给空链接兜底，不伪造。
        actions = [Action(title="查看原文", url="")]

    if actions:
        elements.append(_action_element(actions))

    card = _base_card(card_type_tag, title, elements)
    env_meta: dict[str, Any] = {
        "digest": card_type_tag,
        "now": _iso(now),
        "groups": clean_groups,
        "card": card,
    }
    if meta:
        env_meta.update(meta)

    return DeliveryEnvelope(
        title=title,
        subtitle=subtitle,
        lines=lines,
        actions=actions,
        tags=list(tags or []),
        card_type=card_type_tag,
        audience_account_ids=list(audience_account_ids or []),
        meta=env_meta,
    )
