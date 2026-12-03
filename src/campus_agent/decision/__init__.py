"""决策层：优先级、置信闸门、时效标注、目标解析。

这一层的输出必须**可解释**：每个结论都带 ``reasons``，卡片可折叠展开。
不提供「只给分数不给依据」的接口。
"""

from __future__ import annotations

from .freshness import (
    DEFAULT_STALE_AFTER_HOURS,
    FreshnessReport,
    PlatformFreshness,
    build_freshness_report,
    freshness_label,
)
from .gate import (
    DEFAULT_HIGH_RISK_KINDS,
    GateDecision,
    evaluate,
    run_gate,
)
from .priority import (
    WEIGHTS,
    PriorityScore,
    apply_priority,
    score_item,
)
from .targeting import TargetDecision, resolve_targets

__all__ = [
    "DEFAULT_HIGH_RISK_KINDS",
    "DEFAULT_STALE_AFTER_HOURS",
    "FreshnessReport",
    "GateDecision",
    "PlatformFreshness",
    "PriorityScore",
    "TargetDecision",
    "WEIGHTS",
    "apply_priority",
    "build_freshness_report",
    "evaluate",
    "freshness_label",
    "resolve_targets",
    "run_gate",
    "score_item",
]
