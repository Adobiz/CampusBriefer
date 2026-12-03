"""时效标注与覆盖度报告。

两条产品要求（架构文档 D9 / §6）：

- 每条推送都要能说清「这是截至什么时候的数据」。
- 每个平台每天要能说清「该源是否可能滞后」，而不是假装自己什么都知道。

平台分组按「item 的来源平台」计算：一条跨平台合并的事务会同时出现在多个
平台的覆盖度里，因为每个平台都为它贡献过证据。``item_count`` 是「该平台有
证据的 item 数」，不是全库 item 数。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ..models import Item, Platform, SourceTier
from ..store import Store

TZ_CN = timezone(timedelta(hours=8))

#: 各平台默认滞后阈值（小时）。钉钉是实时源，半小时没同步就算异常；
#: 教学平台只有导出，48 小时内都算正常。
DEFAULT_STALE_AFTER_HOURS: dict[Platform, float] = {
    Platform.DINGTALK: 0.5,
    Platform.XXT: 48.0,
    Platform.ZHIDAO: 48.0,
    Platform.YBK: 48.0,
    Platform.MANUAL: 48.0,
}

#: 教学平台的展示名，写进 note 方便人读。
PLATFORM_LABEL: dict[Platform, str] = {
    Platform.DINGTALK: "钉钉",
    Platform.XXT: "学习通",
    Platform.ZHIDAO: "知到",
    Platform.YBK: "云班课",
    Platform.MANUAL: "人工录入",
}


# ---------------------------------------------------------------- 工具


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_CN)
    return dt


def _fmt_num(value: float) -> str:
    text = f"{value:.1f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _fmt_dt(dt: datetime) -> str:
    return _aware(dt).astimezone(TZ_CN).strftime("%m-%d %H:%M")


def _human_age(delta: timedelta) -> str:
    seconds = abs(int(delta.total_seconds()))
    if seconds < 60:
        return "不到 1 分钟"
    if seconds < 3600:
        return f"{seconds // 60} 分钟"
    if seconds < 86400:
        return f"{_fmt_num(seconds / 3600)} 小时"
    return f"{_fmt_num(seconds / 86400)} 天"


def _thresholds(
    stale_after_hours: dict[Platform, float] | None,
) -> dict[Platform, float]:
    merged = dict(DEFAULT_STALE_AFTER_HOURS)
    for platform, hours in (stale_after_hours or {}).items():
        key = platform if isinstance(platform, Platform) else Platform(str(platform))
        merged[key] = float(hours)
    return merged


# ---------------------------------------------------------------- 数据结构


@dataclass
class PlatformFreshness:
    """单个平台的覆盖度与时效。"""

    platform: Platform
    item_count: int
    latest_data_as_of: datetime | None
    sync_health: str
    is_stale: bool
    note: str


@dataclass
class FreshnessReport:
    """某个时刻的全局时效报告。"""

    generated_at: datetime
    per_platform: list[PlatformFreshness] = field(default_factory=list)
    stale_sources: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 构建


def _sync_health(store: Store, platform: Platform, group: list[Item]) -> str:
    """从同步水位推断健康度。

    ``get_sync_state`` 需要 account_id，而 item 只带归属人。这里用该平台下
    出现过的归属人逐个查，取最近一次拉取的水位；查不到就返回 unknown。
    """
    candidates: list[str] = []
    for item in group:
        owner = item.owner_account_id
        if owner and owner not in candidates:
            candidates.append(owner)

    best_health: str | None = None
    best_pull: datetime | None = None
    for account_id in candidates:
        state = store.get_sync_state(platform, account_id)
        if state is None:
            continue
        pulled = _aware(state.last_pull_at)
        if best_health is None or (
            pulled is not None and (best_pull is None or pulled > best_pull)
        ):
            best_health = state.health
            best_pull = pulled
    return best_health or "unknown"


def _latest_data_as_of(group: list[Item], platform: Platform) -> datetime | None:
    """该平台证据里最新的 data_as_of；缺失时退回 source.fetched_at。"""
    stamps: list[datetime] = []
    for item in group:
        canonical = _aware(item.data_as_of)
        if canonical is not None:
            stamps.append(canonical)
            continue
        fetched = [
            _aware(source.fetched_at)
            for source in item.sources
            if source.platform == platform and source.fetched_at is not None
        ]
        stamps.extend(stamp for stamp in fetched if stamp is not None)
    return max(stamps) if stamps else None


def _judge(
    platform: Platform,
    latest: datetime | None,
    threshold_hours: float,
    health: str,
    now: datetime,
) -> tuple[bool, str]:
    label = PLATFORM_LABEL.get(platform, platform.value)
    threshold_text = f"{_fmt_num(threshold_hours)} 小时"

    if latest is None:
        if platform == Platform.DINGTALK:
            note = (
                f"{label}为实时源，无 data_as_of，按最新处理，未发现滞后；"
                "同步健康度 "
                + health
            )
            return False, note
        note = (
            f"{label}批量源缺少数据截至时间，该源数据可能滞后，"
            "无法确认覆盖度"
        )
        if health not in ("ok", "unknown"):
            note += f"；同步健康度 {health}"
        return True, note

    age = now - latest
    if age.total_seconds() < 0:
        age = timedelta(0)
    age_hours = age.total_seconds() / 3600
    is_stale = age_hours > threshold_hours

    if is_stale:
        prefix = f"该源数据可能滞后（{label}）"
    else:
        prefix = f"{label}数据新鲜，无明显滞后"
    note = (
        f"{prefix}：最新数据截至 {_fmt_dt(latest)}，"
        f"滞后 {_human_age(age)}，阈值 {threshold_text}"
    )
    if health == "unknown":
        note += "；同步水位未知"
    elif health != "ok":
        note += f"；同步健康度 {health}"
    return is_stale, note


def build_freshness_report(
    store: Store,
    items: list[Item],
    *,
    now: datetime,
    stale_after_hours: dict[Platform, float] | None = None,
) -> FreshnessReport:
    """生成各平台覆盖度与时效报告。"""
    current = _aware(now)
    if current is None:
        raise ValueError("now 不能为空")
    thresholds = _thresholds(stale_after_hours)

    # 按来源平台分组；同一 item 在同一平台只计一次。
    groups: dict[Platform, list[Item]] = {}
    for item in items:
        platforms = {source.platform for source in item.sources}
        for platform in platforms:
            groups.setdefault(platform, []).append(item)

    per_platform: list[PlatformFreshness] = []
    for platform in sorted(groups, key=lambda p: p.value):
        group = groups[platform]
        # 同一 item 理论上不会重复，按 id 去重后再计数。
        unique_items = {item.id: item for item in group}
        group_items = list(unique_items.values())
        latest = _latest_data_as_of(group_items, platform)
        health = _sync_health(store, platform, group_items)
        threshold = thresholds.get(platform, 48.0)
        is_stale, note = _judge(
            platform, latest, threshold, health, current
        )
        per_platform.append(
            PlatformFreshness(
                platform=platform,
                item_count=len(group_items),
                latest_data_as_of=latest,
                sync_health=health,
                is_stale=is_stale,
                note=note,
            )
        )

    return FreshnessReport(
        generated_at=current,
        per_platform=per_platform,
        stale_sources=sorted(
            {entry.platform.value for entry in per_platform if entry.is_stale}
        ),
    )


def freshness_label(item: Item) -> str | None:
    """卡片上的短时效标签。

    实时源不显示标签（返回 None）；批量源返回 ``数据截至 09-01 08:00``。
    没有 ``data_as_of`` 时退回最新来源的 ``fetched_at``。
    """
    if item.source_tier == SourceTier.REALTIME:
        return None

    timestamp = _aware(item.data_as_of)
    if timestamp is None:
        fetched = [
            _aware(source.fetched_at)
            for source in item.sources
            if source.fetched_at is not None
        ]
        timestamp = max((stamp for stamp in fetched if stamp is not None), default=None)
    if timestamp is None:
        return None
    return f"数据截至 {_fmt_dt(timestamp)}"


__all__ = [
    "DEFAULT_STALE_AFTER_HOURS",
    "FreshnessReport",
    "PlatformFreshness",
    "build_freshness_report",
    "freshness_label",
]
