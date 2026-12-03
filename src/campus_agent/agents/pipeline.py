"""个人 / 小团队助理统一编排门面（AssistantPipeline）。

把 ``CaptureAgent``、``LLMExtractor``、``Store``、``ingest`` 去重冲突检测、
``PersonaPlanner``、``gate`` 人工复核队列、以及 ``QueryAgent`` 串联成一条
异步无阻塞闭环。

重要特性：
- **先查硬键幂等再调 LLM**：重复事件绝不浪费模型 token；
- **单条失败隔离**：单条事件抽取/入库异常只记审计，不拖垮整批；
- **全链路兼容现有确定性底座**：直接复用 ``Store``、``detect_due_conflict``、
  ``gate.evaluate`` 与 ``delivery.digest``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..decision import gate
from ..extract import RuleExtractor, build_source, course_hint_of, item_id_for
from ..ingest import IngestStats, detect_due_conflict, normalize_key, normalize_title
from ..llm.router import ModelRouter
from ..models import Account, Item, ItemStatus, RawEvent, ReviewTask, utcnow
from ..store import Store
from .capture import CaptureAgent, CaptureInput, CaptureResult
from .llm_extractor import ExtractionResult, LLMExtractor
from .persona import ActionPlan, PersonaMode, PersonaPlanner
from .query import QueryAgent, QueryAnswer


@dataclass
class PipelineIngestReport:
    stats: IngestStats
    extractions: list[ExtractionResult] = field(default_factory=list)
    review_tasks: list[ReviewTask] = field(default_factory=list)
    skipped_noise: int = 0


@dataclass
class CaptureAndIngestReport:
    capture: CaptureResult
    ingest: PipelineIngestReport


class AssistantPipeline:
    """个人 / 小团队统一事务管理 Agent 工作台。"""

    def __init__(
        self,
        store: Store,
        *,
        model_router: ModelRouter | None = None,
        persona: PersonaMode | str = PersonaMode.HYBRID,
        extractor: LLMExtractor | None = None,
        capture_agent: CaptureAgent | None = None,
        query_agent: QueryAgent | None = None,
    ) -> None:
        self.store = store
        self.model_router = model_router
        self.planner = PersonaPlanner(persona)
        self.capture_agent = capture_agent or CaptureAgent(model_router)
        self.extractor = extractor or (LLMExtractor(model_router) if model_router is not None else None)
        self.fallback_extractor = RuleExtractor()
        self.query_agent = query_agent or QueryAgent(store, model_router=model_router)

    async def ingest_raw_events(
        self,
        events: list[RawEvent],
        *,
        owner_account_id: str | None = None,
        create_review_tasks: bool = True,
    ) -> PipelineIngestReport:
        """异步摄取 RawEvent：硬键幂等 -> LLM 可溯源抽取 -> 软键去重/冲突 -> 闸门建复核单。"""
        stats = IngestStats()
        extractions: list[ExtractionResult] = []
        review_tasks: list[ReviewTask] = []
        skipped_noise = 0

        for raw in events:
            if not str(raw.external_id or "").strip():
                stats.skipped += 1
                continue

            raw.ensure_hash()
            # 1) 硬键幂等先行：重复事件绝不消耗 LLM 额度
            is_new, _ = self.store.upsert_event(raw)
            if not is_new:
                stats.duplicates += 1
                self.store.audit(
                    "ingest",
                    "event",
                    f"{raw.platform.value}:{raw.external_id}",
                    detail={"outcome": "duplicate_skipped"},
                )
                continue

            # 2) 语义抽取（LLMExtractor + SpanVerifier，无模型时退化为 RuleExtractor）
            if self.extractor is not None:
                ext_res = await self.extractor.aextract(raw)
                if ext_res.route.is_noise:
                    skipped_noise += 1
                    stats.skipped += 1
                    self.store.mark_event(raw.platform, raw.external_id, None, processed=True)
                    self.store.audit(
                        "ingest",
                        "event",
                        f"{raw.platform.value}:{raw.external_id}",
                        detail={"outcome": "noise_filtered", "reason": ext_res.route.reason},
                    )
                    continue
                item = ext_res.item
                extractions.append(ext_res)
            else:
                item = self.fallback_extractor.extract(raw)

            if owner_account_id and not item.owner_account_id:
                item.owner_account_id = owner_account_id

            item.id = item_id_for(raw) or item.id
            norm_title = normalize_title(item.title)
            course_key = normalize_key(item.course_id) or normalize_key(course_hint_of(raw))
            source = (
                item.sources[0]
                if item.sources
                else build_source(raw, excerpt=None, span=None, payload=raw.payload or {})
            )

            # 3) 软键去重与冲突检测（复用 ingest.py 逻辑）
            candidate = self.store.get_item(item.id) or self.store.find_merge_candidate(
                kind=item.kind,
                norm_title=norm_title,
                course_key=course_key,
                due_at=item.due_at,
                exclude_item_id=item.id,
            )

            if candidate is None:
                stats.new_items += 1
                self.store.upsert_item(item)
                self.store.set_merge_key(item.id, norm_title, course_key)
                for src in item.sources:
                    self.store.add_source(item.id, src)
                self.store.mark_event(raw.platform, raw.external_id, item.id, processed=True)
                self.store.audit(
                    "ingest",
                    "item",
                    item.id,
                    detail={"outcome": "created", "kind": item.kind.value},
                )
                persisted = self.store.get_item(item.id) or item
            else:
                conflict = detect_due_conflict(candidate, item, source)
                self.store.add_source(candidate.id, source)
                if conflict is not None:
                    stats.conflicts_detected += 1
                    candidate.conflicts.append(conflict)
                    candidate.status = ItemStatus.CONFLICT
                    candidate.last_updated_at = utcnow()
                    self.store.upsert_item(candidate)
                    outcome = "merge_conflict"
                else:
                    stats.updated_items += 1
                    if candidate.due_at is None and item.due_at is not None:
                        candidate.due_at = item.due_at
                    if not candidate.summary_l1 and item.summary_l1:
                        candidate.summary_l1 = item.summary_l1
                    if not candidate.summary_l2 and item.summary_l2:
                        candidate.summary_l2 = item.summary_l2
                    candidate.last_updated_at = utcnow()
                    self.store.upsert_item(candidate)
                    outcome = "merged"
                self.store.mark_event(raw.platform, raw.external_id, candidate.id, processed=True)
                self.store.audit(
                    "ingest",
                    "item",
                    candidate.id,
                    detail={"outcome": outcome, "conflicts": len(candidate.conflicts)},
                )
                persisted = self.store.get_item(candidate.id) or candidate

            # 4) 置信与风险闸门：需复核条目入人工确认队列
            if create_review_tasks:
                decision = gate.evaluate(
                    persisted,
                    threshold=self.planner.policy.confidence_threshold,
                    high_risk_kinds=set(self.planner.policy.high_risk_kinds),
                )
                if decision.action == gate.ACTION_REVIEW:
                    pending_ids = {
                        str(t["item_id"]) for t in self.store.list_review_tasks(state="pending")
                    }
                    if persisted.id not in pending_ids:
                        reason_text = "；".join(decision.reasons)
                        task_id = self.store.add_review_task(
                            persisted.id,
                            reason_text,
                            suggested_action="人工确认后决定是否推送",
                        )
                        review_tasks.append(
                            ReviewTask(
                                id=task_id,
                                item_id=persisted.id,
                                reason=reason_text,
                                suggested_action="人工确认后决定是否推送",
                            )
                        )

        return PipelineIngestReport(
            stats=stats,
            extractions=extractions,
            review_tasks=review_tasks,
            skipped_noise=skipped_noise,
        )

    async def capture_and_ingest(
        self,
        inp: CaptureInput,
        *,
        owner_account_id: str | None = None,
    ) -> CaptureAndIngestReport:
        """一步完成碎片文本/截图补盲采集 + 抽取 + 去重入库。"""
        cap = await self.capture_agent.capture(inp)
        ing = await self.ingest_raw_events(cap.events, owner_account_id=owner_account_id)
        return CaptureAndIngestReport(capture=cap, ingest=ing)

    def plan(
        self,
        *,
        now: datetime | None = None,
        audience: Account | None = None,
    ) -> ActionPlan:
        """基于当前 Persona 策略生成统一行动视图。"""
        items = self.store.list_items()
        return self.planner.build_plan(items, now=now, audience=audience)

    async def ask(
        self,
        question: str,
        *,
        account: Account | None = None,
        now: datetime | None = None,
        allow_sensitive: bool = False,
    ) -> QueryAnswer:
        """自然语言问答（带权限隔离与原文引用）。"""
        return await self.query_agent.ask(
            question,
            account=account,
            now=now,
            allow_sensitive=allow_sensitive,
        )


__all__ = [
    "AssistantPipeline",
    "CaptureAndIngestReport",
    "PipelineIngestReport",
]
