"""置信闸门：决定一条事务能不能自动推送。

四个复核条件（任一命中即进人工队列）：

1. 整体置信度低于阈值（默认 0.75）。
2. 高风险类型（考试 / 行政 / 作业批改）。
3. 多来源冲突未消解（``status == CONFLICT``）。
4. 抽取结果显式要求人工确认（``requires_confirmation``）。

一个阻断条件（无溯源不推）：

- 没有任何 source，或所有 source 都没有 ``excerpt``。

阻断优先于复核：没有原文片段的结论连「推给人看」都不该发生；但审计里仍会
记录它本可以命中的复核理由，方便回溯为什么这条被丢掉。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..models import Item, ItemKind, ItemStatus
from ..store import Store

#: 默认高风险类型。这些事务错推的代价远大于晚推，必须人工确认。
DEFAULT_HIGH_RISK_KINDS: frozenset[ItemKind] = frozenset(
    {
        ItemKind.EXAM,
        ItemKind.ADMIN,
        ItemKind.HOMEWORK_REVIEW,
    }
)

#: 推送 / 复核 / 阻断三个动作。
ACTION_PUSH = "push"
ACTION_REVIEW = "review"
ACTION_BLOCK = "block"


@dataclass
class GateDecision:
    """单条事务的闸门结论。"""

    pass_through: bool
    reasons: list[str] = field(default_factory=list)
    action: str = ACTION_REVIEW


def _normalize_kinds(
    high_risk_kinds: set[ItemKind] | None,
) -> frozenset[ItemKind]:
    if high_risk_kinds is None:
        return DEFAULT_HIGH_RISK_KINDS
    normalized: set[ItemKind] = set()
    for kind in high_risk_kinds:
        normalized.add(kind if isinstance(kind, ItemKind) else ItemKind(str(kind)))
    return frozenset(normalized)


def _traceability_reason(item: Item) -> str | None:
    """返回阻断理由；可溯源时返回 None。"""
    if not item.sources:
        return "无来源证据，禁止推送"
    excerpts = [
        (source.excerpt or "").strip() for source in item.sources
    ]
    if not any(excerpts):
        return "来源均无原文片段（excerpt），无法溯源，禁止推送"
    return None


def evaluate(
    item: Item,
    *,
    threshold: float = 0.75,
    high_risk_kinds: set[ItemKind] | None = None,
) -> GateDecision:
    """评估单条事务。纯函数，不写库。"""
    risky_kinds = _normalize_kinds(high_risk_kinds)

    review_reasons: list[str] = []
    if item.confidence < threshold:
        review_reasons.append(
            f"整体置信度 {item.confidence:.2f} 低于阈值 {threshold:.2f}"
        )
    if item.kind in risky_kinds:
        review_reasons.append("考试/行政类事务需人工确认")
    if item.status == ItemStatus.CONFLICT:
        review_reasons.append("多来源字段冲突未消解")
    if item.requires_confirmation:
        review_reasons.append("抽取结果标记为需人工确认")

    block_reason = _traceability_reason(item)

    if block_reason is not None:
        # 阻断优先，但保留复核理由，审计时能看出它还触发了哪些规则。
        return GateDecision(
            pass_through=False,
            reasons=[block_reason, *review_reasons],
            action=ACTION_BLOCK,
        )

    if review_reasons:
        return GateDecision(
            pass_through=False,
            reasons=review_reasons,
            action=ACTION_REVIEW,
        )

    excerpt_count = sum(1 for s in item.sources if (s.excerpt or "").strip())
    return GateDecision(
        pass_through=True,
        reasons=[
            f"整体置信度 {item.confidence:.2f} 达到阈值 {threshold:.2f}",
            f"来源 {len(item.sources)} 条，其中 {excerpt_count} 条含原文片段，可溯源",
            f"类型 {item.kind.value} 不在高风险清单，状态 {item.status.value}，无需人工确认",
        ],
        action=ACTION_PUSH,
    )


async def run_gate(
    store: Store,
    items: list[Item],
    *,
    threshold: float = 0.75,
) -> dict[str, list[str]]:
    """批量过闸门，并把复核项写入人工队列。

    返回 ``{"push": [...], "review": [...], "block": [...]}``（item_id）。
    同一 item 已存在 pending 复核任务时不再重复入队；每次判定都写一条
    ``action="gate"`` 的 append-only 审计。
    """
    outcome: dict[str, list[str]] = {
        ACTION_PUSH: [],
        ACTION_REVIEW: [],
        ACTION_BLOCK: [],
    }

    # 一次性把 pending 队列读进来，随后在内存里维护，避免同一批内重复入队。
    pending_item_ids = {
        str(task["item_id"])
        for task in store.list_review_tasks(state="pending")
    }

    for item in items:
        decision = evaluate(item, threshold=threshold)
        outcome[decision.action].append(item.id)

        queued = False
        if decision.action == ACTION_REVIEW and item.id not in pending_item_ids:
            store.add_review_task(
                item.id,
                "；".join(decision.reasons),
                suggested_action="人工确认后决定是否推送",
            )
            pending_item_ids.add(item.id)
            queued = True

        store.audit(
            "gate",
            "item",
            item.id,
            detail={
                "action": decision.action,
                "pass_through": decision.pass_through,
                "confidence": item.confidence,
                "threshold": threshold,
                "reasons": list(decision.reasons),
                "review_queued": queued,
            },
        )

    return outcome


__all__ = [
    "ACTION_BLOCK",
    "ACTION_PUSH",
    "ACTION_REVIEW",
    "DEFAULT_HIGH_RISK_KINDS",
    "GateDecision",
    "evaluate",
    "run_gate",
]
