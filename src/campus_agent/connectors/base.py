"""采集层契约。

每个平台一个 Adapter，实现同样的三个方法。语义层只认 RawEvent，不认平台。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

from ..models import Platform, RawEvent


class Connector(ABC):
    """平台适配器。

    三种模式对应架构文档 §3.2 的采集层级：
      pull       增量拉取，日常主力
      reconcile  周期对账，查漏补缺
      push_events 接收回调（云班课直播/签到、钉钉事件订阅）

    实现约定：
      - 不要在 Adapter 里做语义判断（这是作业还是公告），那是语义层的事。
      - 尽量把平台原始字段塞进 RawEvent.payload，别丢。
      - 解析失败要抛 ConnectorError，由上层记入 SyncState.parse_failure_rate。
    """

    platform: Platform

    @abstractmethod
    async def pull(self, since: datetime | None, account_id: str | None = None) -> list[RawEvent]:
        """增量拉取。since 为 None 表示首次全量。"""

    async def reconcile(self, account_id: str | None = None) -> list[RawEvent]:
        """周期对账。默认退化为全量 pull；平台支持变更列表时覆写。"""
        return await self.pull(None, account_id)

    async def push_events(self) -> list[RawEvent]:
        """接收推送/回调。默认无。"""
        return []


class ConnectorError(RuntimeError):
    """采集失败。上层据此更新健康度并决定是否熔断。"""


class ConnectorHealth:
    """简单的失败率统计，用于熔断与日报明示缺失。"""

    def __init__(self, window: int = 20) -> None:
        self.window = window
        self.results: list[bool] = []

    def record(self, ok: bool) -> None:
        self.results.append(ok)
        if len(self.results) > self.window:
            self.results.pop(0)

    @property
    def failure_rate(self) -> float:
        if not self.results:
            return 0.0
        return 1.0 - sum(self.results) / len(self.results)

    @property
    def status(self) -> str:
        r = self.failure_rate
        if r >= 0.5:
            return "broken"
        if r >= 0.2:
            return "degraded"
        return "ok"


def dedupe_events(events: list[RawEvent]) -> list[RawEvent]:
    """按 (platform, external_id) 去重，保留先出现的。"""
    seen: set[tuple[str, str]] = set()
    out: list[RawEvent] = []
    for e in events:
        key = (e.platform.value, e.external_id)
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def payload_field(payload: dict[str, Any], *names: str, default: Any = None) -> Any:
    """从平台原始 payload 里按多个候选键名取值。

    各平台叫法不同（due/dueAt/deadline/end_time），采集层用它抹平差异，
    但不要在语义层用。
    """
    for n in names:
        if n in payload and payload[n] not in (None, "", []):
            return payload[n]
    return default
