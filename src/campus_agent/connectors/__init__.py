"""平台采集适配器。每个平台一个 Connector 实现，语义层只认 RawEvent。"""

from __future__ import annotations

from .base import (
    Connector,
    ConnectorError,
    ConnectorHealth,
    dedupe_events,
    payload_field,
)

__all__ = [
    "Connector",
    "ConnectorError",
    "ConnectorHealth",
    "dedupe_events",
    "payload_field",
]
