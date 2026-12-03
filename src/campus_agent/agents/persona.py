"""角色感知事务规划器（PersonaPlanner）：一套底座同时服务学生与商务/行政人士。

核心思路：
- 复用 ``decision/priority.py`` 的 6 因子可解释框架，但按角色策略（``PersonaPolicy``）
  动态调整权重、类型影响度与提醒节奏；
- 输出结构化 ``ActionPlan``（逾期 / 今日 / 72h 内 / 稍后 / 需人工确认 / 公告 / 时效预警），
  直接对接现有 ``delivery/digest.py`` 与 ``delivery/card.py``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum

from ..decision import gate
from ..decision.priority import (
    KIND_LABEL,
    PriorityScore,
    TZ_CN,
    _authority,
    _aware,
    _clip,
    _freshness_gap,
    _personal_relevance,
    _staleness,
    _urgency,
    apply_priority,
)
from ..models import Account, EvidenceType, Item, ItemKind, ItemStatus, Platform, SourceTier, SyncState, utcnow

_EXPORT_EVIDENCE = {EvidenceType.EXPORT, EvidenceType.EXPORT_AUTOMATION}


class PersonaMode(str, Enum):
    STUDENT = "student"
    BUSINESS = "business"
    HYBRID = "hybrid"


@dataclass(frozen=True)
class PersonaPolicy:
    """角色维度决策策略。"""

    mode: PersonaMode
    label: str
    weights: dict[str, float]
    kind_impact: dict[ItemKind, float]
    before_due_hours: tuple[int, ...]
    high_risk_kinds: frozenset[ItemKind]
    confidence_threshold: float = 0.75
    stale_export_hours: float = 48.0


PERSONA_PROFILES: dict[PersonaMode, PersonaPolicy] = {
    PersonaMode.STUDENT: PersonaPolicy(
        mode=PersonaMode.STUDENT,
        label="学生事务模式",
        weights={
            "urgency": 0.35,
            "impact": 0.25,
            "staleness": 0.15,
            "authority": 0.08,
            "personal_relevance": 0.07,
            "freshness_gap": 0.10,
        },
        kind_impact={
            ItemKind.EXAM: 1.00,
            ItemKind.ASSIGNMENT: 0.88,
            ItemKind.QUIZ: 0.75,
            ItemKind.ATTENDANCE: 0.70,
            ItemKind.HOMEWORK_REVIEW: 0.65,
            ItemKind.LIVE: 0.55,
            ItemKind.NOTICE: 0.45,
            ItemKind.ADMIN: 0.40,
            ItemKind.OTHER: 0.30,
        },
        before_due_hours=(72, 24, 2),
        high_risk_kinds=frozenset({ItemKind.EXAM, ItemKind.ADMIN, ItemKind.HOMEWORK_REVIEW}),
    ),
    PersonaMode.BUSINESS: PersonaPolicy(
        mode=PersonaMode.BUSINESS,
        label="商务 / 行政 / HR 事务模式",
        weights={
            "urgency": 0.28,
            "impact": 0.28,
            "staleness": 0.16,
            "authority": 0.14,
            "personal_relevance": 0.09,
            "freshness_gap": 0.05,
        },
        kind_impact={
            ItemKind.ADMIN: 0.95,        # 审批 / 报销 / 合同 / 会议行动项
            ItemKind.LIVE: 0.82,         # 商务会议 / 线上评审
            ItemKind.EXAM: 0.80,         # 资质考核 / 培训考试
            ItemKind.NOTICE: 0.65,       # 重要制度与跨部门通知
            ItemKind.ASSIGNMENT: 0.70,   # 交付物 / 方案提交
            ItemKind.ATTENDANCE: 0.55,
            ItemKind.QUIZ: 0.45,
            ItemKind.HOMEWORK_REVIEW: 0.50,
            ItemKind.OTHER: 0.40,
        },
        before_due_hours=(48, 12, 4, 1),
        # 个人/商务助理模式下，普通行政待办需要直接提醒；仅重大冲突/低置信/考试进人工复核
        high_risk_kinds=frozenset({ItemKind.EXAM}),
    ),
    PersonaMode.HYBRID: PersonaPolicy(
        mode=PersonaMode.HYBRID,
        label="学生 + 商务双轨模式",
        weights={
            "urgency": 0.30,
            "impact": 0.25,
            "staleness": 0.15,
            "authority": 0.10,
            "personal_relevance": 0.10,
            "freshness_gap": 0.10,
        },
        kind_impact={
            ItemKind.EXAM: 1.00,
            ItemKind.ADMIN: 0.88,
            ItemKind.ASSIGNMENT: 0.85,
            ItemKind.LIVE: 0.72,
            ItemKind.QUIZ: 0.70,
            ItemKind.ATTENDANCE: 0.65,
            ItemKind.HOMEWORK_REVIEW: 0.62,
            ItemKind.NOTICE: 0.55,
            ItemKind.OTHER: 0.35,
        },
        before_due_hours=(72, 24, 6, 2),
        high_risk_kinds=frozenset({ItemKind.EXAM, ItemKind.HOMEWORK_REVIEW}),
    ),
}


def get_persona_policy(mode: PersonaMode | str) -> PersonaPolicy:
    resolved = mode if isinstance(mode, PersonaMode) else PersonaMode(str(mode).strip().lower())
    return PERSONA_PROFILES[resolved]


def _persona_impact(item: Item, policy: PersonaPolicy) -> tuple[float, str]:
    base = policy.kind_impact.get(item.kind, 0.40)
    imp = _clip(item.importance)
    score = _clip(0.75 * base + 0.25 * imp)
    label = KIND_LABEL.get(item.kind, item.kind.value)
    return (
        score,
        f"影响度 {score:.2f}（{policy.label}）：类型 {label}（基线 {base:.2f}），事务重要度 {imp:.2f}",
    )


def score_for_persona(
    item: Item,
    policy: PersonaPolicy,
    *,
    now: datetime,
    audience: Account | None = None,
    data_as_of: datetime | None = None,
) -> PriorityScore:
    """按指定 PersonaPolicy 计算可解释优先级。"""
    current = _aware(now)
    assert current is not None

    components: dict[str, float] = {}
    reasons: list[str] = []
    for name, fn in (
        ("urgency", lambda: _urgency(item, current)),
        ("impact", lambda: _persona_impact(item, policy)),
        ("staleness", lambda: _staleness(item, current)),
        ("authority", lambda: _authority(item)),
        ("personal_relevance", lambda: _personal_relevance(item, audience)),
        ("freshness_gap", lambda: _freshness_gap(item, current, data_as_of)),
    ):
        val, reason = fn()
        components[name] = round(_clip(val), 4)
        reasons.append(reason)

    total = sum(policy.weights[k] * v for k, v in components.items())
    return PriorityScore(total=round(_clip(total), 4), components=components, reasons=reasons)


@dataclass
class ActionPlan:
    """面向用户的统一事务行动视图。"""

    mode: PersonaMode
    generated_at: datetime
    headline: str
    overdue: list[Item] = field(default_factory=list)
    due_today: list[Item] = field(default_factory=list)
    due_soon_72h: list[Item] = field(default_factory=list)
    upcoming: list[Item] = field(default_factory=list)
    needs_review: list[Item] = field(default_factory=list)
    notices: list[Item] = field(default_factory=list)
    stale_warnings: list[str] = field(default_factory=list)


class PersonaPlanner:
    """根据当前角色策略对统一事务库进行排序、分桶与滞后预警。"""

    def __init__(self, mode: PersonaMode | str = PersonaMode.HYBRID) -> None:
        self.policy = get_persona_policy(mode)

    def build_plan(
        self,
        items: list[Item],
        *,
        now: datetime | None = None,
        audience: Account | None = None,
        sync_states: list[SyncState] | None = None,
    ) -> ActionPlan:
        current = _aware(now) or utcnow().astimezone(TZ_CN)
        today_end = current.replace(hour=23, minute=59, second=59, microsecond=0)
        soon_end = current + timedelta(hours=72)

        overdue: list[Item] = []
        due_today: list[Item] = []
        due_soon: list[Item] = []
        upcoming: list[Item] = []
        needs_review: list[Item] = []
        notices: list[Item] = []
        stale_warnings: list[str] = []

        for raw_item in items:
            if raw_item.status in {ItemStatus.DONE, ItemStatus.CANCELLED}:
                continue

            score = score_for_persona(raw_item, self.policy, now=current, audience=audience)
            scored = apply_priority(raw_item, score)

            # 检查批量源是否滞后（同时兼容内存态 source_tier 与库内 item_sources.evidence_type）
            is_export = scored.source_tier == SourceTier.EXPORT or any(
                s.evidence_type in _EXPORT_EVIDENCE for s in scored.sources
            )
            as_of = _aware(scored.data_as_of)
            if as_of is None and scored.sources:
                as_of = _aware(scored.sources[0].fetched_at)
            if is_export and as_of is not None:
                if (current - as_of).total_seconds() / 3600 > self.policy.stale_export_hours:
                    platforms = "、".join(sorted({s.platform.value for s in scored.sources})) or "批量源"
                    warn = f"{platforms} 数据截至 {as_of.strftime('%m-%d %H:%M')}，已超过 {int(self.policy.stale_export_hours)} 小时未更新"
                    if warn not in stale_warnings:
                        stale_warnings.append(warn)

            decision = gate.evaluate(
                scored,
                threshold=self.policy.confidence_threshold,
                high_risk_kinds=set(self.policy.high_risk_kinds),
            )
            if decision.action in {gate.ACTION_REVIEW, gate.ACTION_BLOCK} or scored.status == ItemStatus.CONFLICT:
                needs_review.append(scored)
                continue

            if scored.kind == ItemKind.NOTICE and scored.due_at is None:
                notices.append(scored)
                continue

            due = _aware(scored.due_at)
            if due is None:
                upcoming.append(scored)
            elif due < current or scored.status == ItemStatus.EXPIRED:
                overdue.append(scored)
            elif due <= today_end:
                due_today.append(scored)
            elif due <= soon_end:
                due_soon.append(scored)
            else:
                upcoming.append(scored)

        # 补充 SyncState 级别的源健康预警
        for st in sync_states or []:
            if st.health != "ok":
                stale_warnings.append(
                    f"平台 {st.platform.value} 同步状态为 {st.health}（失败率 {st.parse_failure_rate:.0%}），部分数据可能暂缺"
                )

        sort_key = lambda it: (-it.priority_score, _aware(it.due_at) or datetime.max.replace(tzinfo=TZ_CN))
        for bucket in (overdue, due_today, due_soon, upcoming, needs_review, notices):
            bucket.sort(key=sort_key)

        parts: list[str] = []
        if overdue:
            parts.append(f"已逾期 {len(overdue)} 项")
        if due_today:
            parts.append(f"今日截止 {len(due_today)} 项")
        if due_soon:
            parts.append(f"72h 内 {len(due_soon)} 项")
        if needs_review:
            parts.append(f"待确认/冲突 {len(needs_review)} 项")
        if not parts:
            headline = f"[{self.policy.label}] 当前无紧迫待办"
        else:
            headline = f"[{self.policy.label}] " + "，".join(parts)

        return ActionPlan(
            mode=self.policy.mode,
            generated_at=current,
            headline=headline,
            overdue=overdue,
            due_today=due_today,
            due_soon_72h=due_soon,
            upcoming=upcoming,
            needs_review=needs_review,
            notices=notices,
            stale_warnings=stale_warnings,
        )


__all__ = [
    "ActionPlan",
    "PERSONA_PROFILES",
    "PersonaMode",
    "PersonaPlanner",
    "PersonaPolicy",
    "get_persona_policy",
    "score_for_persona",
]
