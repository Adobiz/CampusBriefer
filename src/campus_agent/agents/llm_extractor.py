"""可溯源 LLM 抽取器（LLMExtractor）+ 自动降级熔断。

设计原则（docs/EXTRACTION-SPEC.md）：
- 实现与 ``campus_agent.extract.Extractor`` 完全兼容的协议，可直接接入 ``ingest_events``；
- 提示词只看清洗后的纯文本 ``body``，绝不暴露平台私有 JSON；
- 所有 LLM 抽取结果必须经过 ``SpanVerifier`` 字符区间硬校验；
- 发生超时、JSON 非法、隐私路由拦截或连续失败率 >= 50% 熔断时，自动降级为
  ``RuleExtractor`` 并标明 ``summary_source = "rule"``，永不静默丢数据。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..connectors.base import ConnectorHealth, payload_field
from ..extract import (
    RuleExtractor,
    TZ_CN,
    build_source,
    item_id_for,
    resolve_kind,
    stringify,
)
from ..llm.gateway import LLMError, LLMMessage
from ..llm.router import ModelRouter, PrivacyRouteError, TaskType
from ..models import DataClass, Item, ItemKind, RawEvent
from .semantic_router import RouteDecision, SemanticRouter
from .verifier import ExtractionPayload, SpanVerifier, VerificationReport

_SYSTEM_PROMPT = """你是校园与商务事务抽取器。把一条通知、作业、审批或消息原文抽取为严格结构化字段。

硬性规则：
1. 只使用原文 body 中明确出现的信息。不确定就不输出该字段，严禁猜课程名、老师名、地点或截止时间。
2. 每个抽出的关键字段（due_at / start_at / course / action_required / title / materials / constraints），
   必须在 evidence 中给出它在原文 body 中的字符区间 span（格式 "start:end"，Python 0-based 左闭右开索引）
   以及完全一致的 excerpt，满足 body[start:end] == excerpt。
3. 时间统一转换为 Asia/Shanghai（ISO 8601 带 +08:00 偏移）。若原文为相对时间（如"本周五 18:00 前"），
   必须同时输出 due_expr_raw 与 due_anchor_at（原文发布时刻）。
4. summary_l1 不超过 100 字，必须包含"要做什么"和"什么时候完成"（若原文有截止时间），动词开头，去除废话。
5. summary_l2 保留原文的材料清单、格式要求、提交入口、注意事项或审批阻塞信息。
6. 只输出严格合法的 JSON，不要输出解释文本。"""


def build_extraction_prompt(
    *,
    title: str,
    body: str,
    published_at: datetime,
    course_hint: str | None = None,
    domain: str = "general",
) -> str:
    pub_iso = (published_at if published_at.tzinfo else published_at.replace(tzinfo=TZ_CN)).astimezone(TZ_CN).isoformat()
    schema_hint = {
        "kind": "assignment|exam|quiz|attendance|live|notice|admin|homework_review|other",
        "title": "具体任务标题（不含截止时间修饰）",
        "summary_l1": "≤100字核心摘要（动作+截止时间+关键约束）",
        "summary_l2": "完整要点摘要（材料/格式/入口/注意事项）",
        "due_at": "2026-09-05T23:59:00+08:00 或 null",
        "due_expr_raw": "原文时间表述 或 null",
        "due_anchor_at": f"{pub_iso} 或 null",
        "start_at": "ISO 8601 或 null",
        "course": "原文出现的课程或项目名 或 null",
        "action_required": "动词开头的具体动作 或 null",
        "materials": ["需要提交或准备的材料"],
        "constraints": ["命名/格式/页数/审批要求"],
        "confidence": 0.9,
        "field_confidence": {"title": 0.95, "due_at": 0.95, "action_required": 0.9},
        "evidence": [{"field": "due_at", "span": "0:10", "excerpt": "原文逐字片段"}],
    }
    lines = [
        f"领域上下文：{domain}",
        f"发布时刻（due_anchor_at 参考）：{pub_iso}",
        f"原始标题：{title or '（无）'}",
    ]
    if course_hint:
        lines.append(f"课程/项目提示：{course_hint}")
    lines.append("原文 body（span 索引必须严格对应下方 body 的每个字符，从 0 开始）：")
    lines.append(body)
    lines.append("\n输出 JSON 模板：")
    lines.append(json.dumps(schema_hint, ensure_ascii=False))
    return "\n".join(lines)


@dataclass
class ExtractionResult:
    """一次完整抽取的产物与诊断元数据。"""

    item: Item
    route: RouteDecision
    summary_source: str  # "llm" | "rule"
    verification: VerificationReport | None = None
    endpoint_used: str | None = None
    is_local_model: bool = False
    fallback_reason: str | None = None
    materials: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    action_required: str | None = None


class LLMExtractor:
    """可溯源 LLM 抽取器（兼容 ``Extractor`` 同步协议，同时提供异步 ``aextract``）。"""

    extractor_name: str = "llm"

    def __init__(
        self,
        model_router: ModelRouter,
        *,
        semantic_router: SemanticRouter | None = None,
        verifier: SpanVerifier | None = None,
        fallback: RuleExtractor | None = None,
        health_window: int = 20,
    ) -> None:
        self.model_router = model_router
        self.semantic_router = semantic_router or SemanticRouter(model_router)
        self.verifier = verifier or SpanVerifier()
        self.fallback = fallback or RuleExtractor()
        self.health = ConnectorHealth(window=health_window)

    def course_hint(self, raw: RawEvent) -> str | None:
        return self.fallback.course_hint(raw)

    def _clean_text(self, raw: RawEvent) -> tuple[str, str]:
        payload = raw.payload or {}
        title = stringify(payload_field(payload, *self.fallback.title_keys)) or ""
        body = stringify(payload_field(payload, *self.fallback.body_keys)) or ""
        if not body and title:
            body = title
        return title, body

    def _fallback_item(
        self,
        raw: RawEvent,
        *,
        route: RouteDecision,
        reason: str,
        force_confirm: bool = True,
    ) -> ExtractionResult:
        item = self.fallback.extract(raw)
        item.data_class = route.data_class
        if item.kind == ItemKind.OTHER and route.kind != ItemKind.OTHER:
            item.kind = route.kind
        if force_confirm:
            item.requires_confirmation = True
        return ExtractionResult(
            item=item,
            route=route,
            summary_source="rule",
            fallback_reason=reason,
        )

    async def aextract(self, raw: RawEvent) -> ExtractionResult:
        """异步执行：清洗 -> 路由分级 -> 模型抽取 -> SpanVerifier 硬校验 -> 组装 Item。"""
        title, body = self._clean_text(raw)
        hint_kind = resolve_kind(raw.event_type, raw.payload)
        route = await self.semantic_router.aroute(
            title,
            body,
            hint_kind=hint_kind if hint_kind != ItemKind.OTHER else None,
        )

        # 熔断保护：失败率 >= 50% 时直接降级规则抽取，避免拖垮整条流水线
        if self.health.status == "broken":
            return self._fallback_item(
                raw,
                route=route,
                reason=f"LLM 抽取器已熔断（failure_rate={self.health.failure_rate:.0%}），降级为规则抽取",
            )

        if not body.strip():
            return self._fallback_item(raw, route=route, reason="原文 body 为空，降级规则抽取")

        prompt = build_extraction_prompt(
            title=title,
            body=body,
            published_at=raw.occurred_at,
            course_hint=self.course_hint(raw),
            domain=route.domain,
        )

        try:
            extracted, resp, selection = await self.model_router.complete_json(
                [
                    LLMMessage(role="system", content=_SYSTEM_PROMPT),
                    LLMMessage(role="user", content=prompt),
                ],
                ExtractionPayload,
                task=TaskType.EXTRACT,
                data_class=route.data_class,
                retries=1,
            )
        except PrivacyRouteError as exc:
            # 隐私拦截不计入模型故障率，但必须降级且要求确认
            return self._fallback_item(raw, route=route, reason=f"隐私策略拦截：{exc}")
        except LLMError as exc:
            self.health.record(False)
            return self._fallback_item(raw, route=route, reason=f"模型调用失败：{exc}")

        report = self.verifier.verify(
            extracted,
            body,
            published_at=raw.occurred_at,
            was_redacted=selection.redact_pii,
        )

        if report.all_fields_invalid:
            self.health.record(False)
            res = self._fallback_item(
                raw,
                route=route,
                reason="全部字段未通过溯源校验，降级为规则抽取（仅原文）",
            )
            res.verification = report
            return res

        self.health.record(True)
        payload_out = report.payload
        excerpt, span = report.primary_evidence()

        raw.ensure_hash()
        source = build_source(raw, excerpt=excerpt, span=span, payload=raw.payload or {})
        final_kind = payload_out.kind if payload_out.kind != ItemKind.OTHER else route.kind

        item = Item(
            id=item_id_for(raw),
            kind=final_kind,
            title=payload_out.title.strip() or title or f"{raw.event_type}:{raw.external_id}",
            body_raw=body,
            summary_l1=payload_out.summary_l1.strip() or None,
            summary_l2=payload_out.summary_l2.strip() or None,
            course_id=payload_out.course or self.course_hint(raw),
            start_at=report.verified_start_at,
            due_at=report.verified_due_at,
            due_expr_raw=payload_out.due_expr_raw,
            due_anchor_at=report.verified_anchor_at,
            source_tier=raw.source_tier,
            data_as_of=raw.fetched_at,
            confidence=report.confidence,
            requires_confirmation=report.requires_confirmation,
            data_class=route.data_class,
            sources=[source],
        )

        return ExtractionResult(
            item=item,
            route=route,
            summary_source="llm",
            verification=report,
            endpoint_used=resp.endpoint_name,
            is_local_model=resp.is_local,
            materials=list(payload_out.materials),
            constraints=list(payload_out.constraints),
            action_required=payload_out.action_required,
        )

    def extract(self, raw: RawEvent) -> Item:
        """同步协议入口（供现有 ``ingest_events`` 直接调用）。"""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.aextract(raw)).item
        # 若已在事件循环内被同步函数调用，安全回落规则抽取以避免死锁；
        # 异步编排层应直接调用 ``await aextract(raw)`` 或 ``ingest_with_llm``。
        return self.fallback.extract(raw)


__all__ = [
    "ExtractionResult",
    "LLMExtractor",
    "build_extraction_prompt",
]
