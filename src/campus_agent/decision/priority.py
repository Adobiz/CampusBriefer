"""可解释优先级评分。

模型（与 ``docs/ARCHITECTURE.md`` §6 一致）::

    score = 0.30·urgency
          + 0.20·impact
          + 0.15·staleness
          + 0.10·authority
          + 0.10·personal_relevance
          + 0.15·freshness_gap

每个分量都归一化到 0–1，并**必须**附带一句中文依据。理由不是日志装饰：
卡片上的「为什么排前面」直接展开这些字符串，禁止只给一个黑箱分数。

时间处理：所有 datetime 统一按 ``Asia/Shanghai``（固定 +08:00）比较；
naive datetime 视为中国本地时间。中国无夏令时，因此不依赖 tzdata。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ..models import Account, Item, ItemKind, Platform, SourceTier

TZ_CN = timezone(timedelta(hours=8))

#: 评分权重。键名与 ``PriorityScore.components`` 一致。
WEIGHTS: dict[str, float] = {
    "urgency": 0.30,
    "impact": 0.20,
    "staleness": 0.15,
    "authority": 0.10,
    "personal_relevance": 0.10,
    "freshness_gap": 0.15,
}

#: 事务类型的基础影响度（考试 > 作业 > 测验 > 考勤 > 公告 > 行政）。
#: 行政类在这里分低，不代表可以自动推送——高风险由 ``gate`` 单独拦截。
KIND_IMPACT: dict[ItemKind, float] = {
    ItemKind.EXAM: 1.00,
    ItemKind.ASSIGNMENT: 0.85,
    ItemKind.QUIZ: 0.70,
    ItemKind.HOMEWORK_REVIEW: 0.65,
    ItemKind.ATTENDANCE: 0.60,
    ItemKind.LIVE: 0.50,
    ItemKind.NOTICE: 0.45,
    ItemKind.ADMIN: 0.35,
    ItemKind.OTHER: 0.30,
}

KIND_LABEL: dict[ItemKind, str] = {
    ItemKind.EXAM: "考试",
    ItemKind.ASSIGNMENT: "作业",
    ItemKind.QUIZ: "测验",
    ItemKind.HOMEWORK_REVIEW: "作业批改",
    ItemKind.ATTENDANCE: "考勤",
    ItemKind.LIVE: "直播",
    ItemKind.NOTICE: "公告",
    ItemKind.ADMIN: "行政",
    ItemKind.OTHER: "其他",
}

#: 来源平台权威度：钉钉官方实时源 > 教学平台导出文件 > 人工录入。
PLATFORM_AUTHORITY: dict[Platform, float] = {
    Platform.DINGTALK: 0.90,
    Platform.XXT: 0.60,
    Platform.ZHIDAO: 0.55,
    Platform.YBK: 0.50,
    Platform.MANUAL: 0.40,
}

PLATFORM_LABEL: dict[Platform, str] = {
    Platform.DINGTALK: "钉钉",
    Platform.XXT: "学习通",
    Platform.ZHIDAO: "知到",
    Platform.YBK: "云班课",
    Platform.MANUAL: "人工录入",
}

#: 未知信息的中位值。不把「不知道」当成「不重要」，也不当成「很重要」。
NEUTRAL = 0.50

#: 发布者角色未知时的中位值。系统没有可靠的「发布者是否教师」字段，
#: 只能靠 ``Source.authoritative`` 推断，因此这里显式写死中位并标注理由。
UNKNOWN_PUBLISHER = NEUTRAL

#: 课程学分未知时的中位值。Item 目前不携带学分，一律按中位折算。
UNKNOWN_CREDIT = NEUTRAL


# ---------------------------------------------------------------- 工具


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_CN)
    return dt


def _clip(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def _fmt_num(value: float, digits: int = 1) -> str:
    """0.5 -> '0.5'，3.0 -> '3'，避免理由里出现 '3.0 天'。"""
    text = f"{value:.{digits}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _human_delta(delta: timedelta) -> str:
    """把时间差写成中文：'45 分钟' / '3 小时' / '5 天'。"""
    seconds = abs(int(delta.total_seconds()))
    if seconds < 60:
        return "不到 1 分钟"
    if seconds < 3600:
        return f"{seconds // 60} 分钟"
    if seconds < 86400:
        return f"{_fmt_num(seconds / 3600)} 小时"
    days = seconds / 86400
    if days < 100:
        return f"{_fmt_num(days)} 天"
    return f"{int(days)} 天"


@dataclass
class PriorityScore:
    """一条事务的优先级结论。``reasons`` 与 ``components`` 一一对应。"""

    total: float
    components: dict[str, float] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 六个分量


def _urgency(item: Item, now: datetime) -> tuple[float, str]:
    due = _aware(item.due_at)
    if due is None:
        return 0.10, "紧迫度 0.10：无明确截止时间"

    delta = due - now
    if delta.total_seconds() <= 0:
        return 1.00, f"紧迫度 1.00：已逾期 {_human_delta(delta)}"

    seconds = delta.total_seconds()
    if seconds <= 2 * 3600:
        score, band = 0.95, "≤2 小时档"
    elif seconds <= 24 * 3600:
        score, band = 0.80, "≤24 小时档"
    elif seconds <= 3 * 86400:
        score, band = 0.60, "≤3 天档"
    elif seconds <= 7 * 86400:
        score, band = 0.40, "≤7 天档"
    else:
        score, band = 0.20, ">7 天档"
    return score, f"紧迫度 {score:.2f}：截止时间 {_human_delta(delta)}后（{band}）"


def _impact(item: Item) -> tuple[float, str]:
    base = KIND_IMPACT.get(item.kind, 0.30)
    label = KIND_LABEL.get(item.kind, "其他")
    # 类型决定主要影响；学分未知时按中位折算，避免把「未知」当成「不重要」。
    score = 0.70 * base + 0.30 * UNKNOWN_CREDIT
    return score, (
        f"影响度 {score:.2f}：{label}类（基础权重 {base:.2f}）；"
        f"课程学分未知，按中位 {UNKNOWN_CREDIT:.2f} 折算"
    )


def _staleness(item: Item, now: datetime) -> tuple[float, str]:
    due = _aware(item.due_at)
    if due is None:
        return 0.0, "逾期度 0.00：无截止时间，不计算逾期"
    overdue = now - due
    if overdue.total_seconds() <= 0:
        return 0.0, "逾期度 0.00：未逾期"
    days = overdue.total_seconds() / 86400
    score = _clip(days / 7.0)  # 逾期 7 天封顶
    return score, f"逾期度 {score:.2f}：已逾期 {_human_delta(overdue)}"


def _authority(item: Item) -> tuple[float, str]:
    if not item.sources:
        return 0.10, "权威度 0.10：无来源证据"

    best = max(
        item.sources,
        key=lambda s: PLATFORM_AUTHORITY.get(s.platform, 0.50),
    )
    platform_weight = PLATFORM_AUTHORITY.get(best.platform, 0.50)
    platform_label = PLATFORM_LABEL.get(best.platform, best.platform.value)
    authoritative = any(bool(s.authoritative) for s in item.sources)
    publisher = 1.0 if authoritative else UNKNOWN_PUBLISHER

    score = 0.65 * platform_weight + 0.35 * publisher
    if authoritative:
        publisher_text = "来源标记为机构/教师发布"
    else:
        publisher_text = f"发布者角色未知，按中位 {UNKNOWN_PUBLISHER:.2f}"
    return score, (
        f"权威度 {score:.2f}：来源平台 {platform_label}"
        f"（权重 {platform_weight:.2f}）；{publisher_text}"
    )


def _personal_relevance(item: Item, audience: Account | None) -> tuple[float, str]:
    if audience is None:
        return (
            NEUTRAL,
            f"相关度 {NEUTRAL:.2f}：未提供受众账号，按中位 {NEUTRAL:.2f}",
        )

    if item.owner_account_id and item.owner_account_id == audience.id:
        return 1.00, f"相关度 1.00：归属账号本人（{audience.display_name}）"
    if audience.id in item.audience_account_ids:
        return 0.90, f"相关度 0.90：账号在受众名单中（{audience.display_name}）"
    if audience.role in item.audience_roles:
        return 0.70, f"相关度 0.70：账号角色 {audience.role.value} 命中受众角色"
    return 0.20, "相关度 0.20：与受众无直接关系"


def _freshness_gap(
    item: Item, now: datetime, data_as_of: datetime | None
) -> tuple[float, str]:
    timestamp = _aware(data_as_of) if data_as_of is not None else _aware(item.data_as_of)

    if timestamp is None:
        if item.source_tier == SourceTier.REALTIME:
            return 0.0, "时效缺口 0.00：实时源无 data_as_of"
        return (
            0.40,
            "时效缺口 0.40：批量源缺少数据截至时间，按中位 0.40 估算",
        )

    gap = now - timestamp
    if gap.total_seconds() <= 0:
        return 0.0, "时效缺口 0.00：数据时间不早于当前时间"

    hours = gap.total_seconds() / 3600
    if hours <= 1:
        score, band = 0.05, "≤1 小时档"
    elif hours <= 6:
        score, band = 0.20, "≤6 小时档"
    elif hours <= 24:
        score, band = 0.40, "≤24 小时档"
    elif hours <= 72:
        score, band = 0.60, "≤3 天档"
    elif hours <= 168:
        score, band = 0.80, "≤7 天档"
    else:
        score, band = 1.00, ">7 天档"
    return score, f"时效缺口 {score:.2f}：数据滞后 {_human_delta(gap)}（{band}）"


# ---------------------------------------------------------------- 入口


def score_item(
    item: Item,
    *,
    now: datetime,
    audience: Account | None = None,
    data_as_of: datetime | None = None,
) -> PriorityScore:
    """计算一条事务的可解释优先级。

    ``audience`` 用于判断「是否与我直接相关」；不传则该项按中位 0.50。
    ``data_as_of`` 显式指定数据的截至时间（优先级高于 ``item.data_as_of``），
    用于日报等「以某个快照时刻为准」的场景。
    """
    current = _aware(now)
    if current is None:
        raise ValueError("now 不能为空")

    components: dict[str, float] = {}
    reasons: list[str] = []

    for name, scorer in (
        ("urgency", lambda: _urgency(item, current)),
        ("impact", lambda: _impact(item)),
        ("staleness", lambda: _staleness(item, current)),
        ("authority", lambda: _authority(item)),
        (
            "personal_relevance",
            lambda: _personal_relevance(item, audience),
        ),
        (
            "freshness_gap",
            lambda: _freshness_gap(item, current, data_as_of),
        ),
    ):
        value, reason = scorer()
        components[name] = round(_clip(value), 4)
        reasons.append(reason)

    total = sum(WEIGHTS[name] * value for name, value in components.items())
    return PriorityScore(
        total=round(_clip(total), 4),
        components=components,
        reasons=reasons,
    )


def apply_priority(item: Item, score: PriorityScore) -> Item:
    """把评分写回 item 的**副本**，原对象保持不变。

    返回的副本带 ``priority_score`` 与 ``priority_reasons``，可直接
    ``store.upsert_item()``；不改原对象是为了让调用方能安全地做 dry-run 比较。
    """
    updated = item.model_copy(deep=True)
    updated.priority_score = round(_clip(score.total), 4)
    updated.priority_reasons = list(score.reasons)
    return updated


__all__ = [
    "KIND_IMPACT",
    "PLATFORM_AUTHORITY",
    "PriorityScore",
    "WEIGHTS",
    "apply_priority",
    "score_item",
]
