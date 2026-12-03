"""触达层：统一事务 -> 钉钉卡片 / Markdown 简报。

- ``sender``  信封、发送器协议、本地演练发送器
- ``card``    事务卡 / 公告卡 / 冲突卡 / 日报卡渲染
- ``digest``  早报 / 晚报 / 周报 + Markdown
"""

from __future__ import annotations

from .card import (
    MAX_SUMMARY_CHARS,
    PLATFORM_LABELS,
    action_required_for,
    clip_text,
    format_dt,
    format_hm,
    platform_label,
    render_card,
    render_digest_card,
    summary_for,
)
from .digest import (
    build_evening_digest,
    build_morning_digest,
    build_weekly_digest,
    to_markdown,
)
from .sender import (
    Action,
    DeliveryEnvelope,
    LoggingSender,
    NoopSender,
    SendReceipt,
    Sender,
)

__all__ = [
    "Action",
    "DeliveryEnvelope",
    "LoggingSender",
    "MAX_SUMMARY_CHARS",
    "NoopSender",
    "PLATFORM_LABELS",
    "SendReceipt",
    "Sender",
    "action_required_for",
    "build_evening_digest",
    "build_morning_digest",
    "build_weekly_digest",
    "clip_text",
    "format_dt",
    "format_hm",
    "platform_label",
    "render_card",
    "render_digest_card",
    "summary_for",
    "to_markdown",
]
