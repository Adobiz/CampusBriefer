"""抽取结果确定性校验器（SpanVerifier）。

严格落实 docs/EXTRACTION-SPEC.md §2–§3：
1. 溯源硬校验：每条 evidence 的 ``span="start:end"`` 必须满足
   ``body[start:end].strip() == excerpt.strip()``，对不上则该字段作废、置信度置 0。
2. 时间校验：所有时刻转 ``Asia/Shanghai (+08:00)``；相对时间表述必须同时带
   ``due_expr_raw`` 与 ``due_anchor_at``；早于发布时刻或晚于 180 天置信度减半并标确认。
3. 置信度重算：用有效字段的加权几何平均重新计算整体置信度，不盲信模型自报值。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel, Field

from ..extract import TZ_CN, parse_datetime
from ..models import ItemKind

_SPAN_RE = re.compile(r"^\s*(\d+)\s*:\s*(\d+)\s*$")

# 典型中文/英文相对时间词，命中则要求 due_anchor_at 存在。
# 注意避免把 "2026年9月5日" 中的 "5日" 误判为相对时间：数字+天/日/小时必须带 "内/后/前/以内/之后"。
_RELATIVE_TIME_RE = re.compile(
    r"(今天|今日|今晚|明天|明日|后天|本周|这周|下周|周[一二三四五六日天]|星期[一二三四五六日天]|"
    r"(?<!月)\d+\s*(?:天|日|小时|周)(?:内|以内|后|之后|前)|本月|下月|月底|次日|明早|"
    r"today|tomorrow|next\s+week|in\s+\d+\s+days?)",
    re.IGNORECASE,
)

# 字段权重：截止时间与动作要求最关键。
FIELD_WEIGHTS: dict[str, float] = {
    "due_at": 3.0,
    "title": 2.5,
    "action_required": 2.0,
    "course": 1.5,
    "start_at": 1.5,
    "materials": 1.0,
    "constraints": 1.0,
}

MAX_DUE_HORIZON = timedelta(days=180)
SUMMARY_L1_LIMIT = 100


class ExtractedEvidence(BaseModel):
    """单条字段级溯源证据。"""

    field: str
    span: str
    excerpt: str


class ExtractionPayload(BaseModel):
    """LLM 结构化抽取契约（对应 docs/EXTRACTION-SPEC.md §2）。"""

    kind: ItemKind = ItemKind.OTHER
    title: str
    summary_l1: str = ""
    summary_l2: str = ""
    due_at: str | None = None
    due_expr_raw: str | None = None
    due_anchor_at: str | None = None
    start_at: str | None = None
    course: str | None = None
    action_required: str | None = None
    materials: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    confidence: float = 0.0
    field_confidence: dict[str, float] = Field(default_factory=dict)
    evidence: list[ExtractedEvidence] = Field(default_factory=list)


@dataclass
class VerifiedFieldEvidence:
    field: str
    span: str
    excerpt: str
    valid: bool
    reason: str = ""


@dataclass
class VerificationReport:
    """SpanVerifier 的完整校验结果。"""

    payload: ExtractionPayload
    verified_due_at: datetime | None = None
    verified_start_at: datetime | None = None
    verified_anchor_at: datetime | None = None
    confidence: float = 0.0
    requires_confirmation: bool = False
    valid_evidence: list[VerifiedFieldEvidence] = field(default_factory=list)
    invalid_fields: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    all_fields_invalid: bool = False

    def primary_evidence(self) -> tuple[str | None, str | None]:
        """返回最优先的可回读证据 (excerpt, span)，优先 due_at / action_required / title。"""
        priority = ("due_at", "action_required", "title")
        for key in priority:
            for ev in self.valid_evidence:
                if ev.field == key:
                    return ev.excerpt, ev.span
        if self.valid_evidence:
            return self.valid_evidence[0].excerpt, self.valid_evidence[0].span
        return None, None


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_CN)
    return dt.astimezone(TZ_CN)


def parse_span(span: str) -> tuple[int, int] | None:
    m = _SPAN_RE.match(span or "")
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2))
    if start < 0 or end <= start:
        return None
    return start, end


def reanchor_verbatim_span(body: str, excerpt: str) -> str | None:
    """在原文中查找 excerpt 的唯一原样匹配位置（仅用于脱敏还原或显式允许重锚时）。"""
    needle = (excerpt or "").strip()
    if not body or not needle:
        return None
    first = body.find(needle)
    if first == -1:
        return None
    # 仅在唯一匹配时重锚，避免歧义片段张冠李戴
    if body.find(needle, first + 1) != -1:
        return None
    return f"{first}:{first + len(needle)}"


def is_relative_time_expr(expr: str | None) -> bool:
    return bool(expr and _RELATIVE_TIME_RE.search(expr))


def weighted_geometric_mean(field_conf: dict[str, float]) -> float:
    """按字段权重计算加权几何平均；缺失或 <=0 的无效字段跳过。"""
    log_sum = 0.0
    weight_sum = 0.0
    for name, score in field_conf.items():
        if score is None:
            continue
        clipped = max(0.0, min(1.0, float(score)))
        if clipped <= 0.0:
            continue
        w = FIELD_WEIGHTS.get(name, 1.0)
        log_sum += w * math.log(clipped)
        weight_sum += w
    if weight_sum <= 0.0:
        return 0.0
    return round(math.exp(log_sum / weight_sum), 4)


class SpanVerifier:
    """确定性溯源 + 时间 + 置信度校验器。"""

    def __init__(
        self,
        *,
        confidence_threshold: float = 0.75,
        allow_unique_reanchor: bool = False,
    ) -> None:
        self.confidence_threshold = confidence_threshold
        self.allow_unique_reanchor = allow_unique_reanchor

    def verify(
        self,
        payload: ExtractionPayload,
        body: str,
        *,
        published_at: datetime | None = None,
        was_redacted: bool = False,
    ) -> VerificationReport:
        """对模型输出的 ExtractionPayload 做硬校验，返回清洗后的 VerificationReport。"""
        cleaned = payload.model_copy(deep=True)
        field_conf: dict[str, float] = {
            k: max(0.0, min(1.0, float(v))) for k, v in cleaned.field_confidence.items()
        }
        valid_ev: list[VerifiedFieldEvidence] = []
        invalid_fields: set[str] = set()
        warnings: list[str] = []

        # 1) 溯源区间硬校验
        ev_by_field: dict[str, list[ExtractedEvidence]] = {}
        for ev in cleaned.evidence:
            ev_by_field.setdefault(ev.field, []).append(ev)

        for field_name, ev_list in ev_by_field.items():
            field_passed = False
            for ev in ev_list:
                parsed = parse_span(ev.span)
                excerpt_clean = (ev.excerpt or "").strip()
                matched_span = ev.span

                ok = False
                if parsed is not None and excerpt_clean:
                    start, end = parsed
                    if end <= len(body) and body[start:end].strip() == excerpt_clean:
                        ok = True

                # 仅当经历过 PII 脱敏还原（导致偏移变化）或显式开启唯一重锚时，允许按原样文本唯一重算 span
                if not ok and excerpt_clean and (was_redacted or self.allow_unique_reanchor):
                    reanchored = reanchor_verbatim_span(body, excerpt_clean)
                    if reanchored is not None:
                        matched_span = reanchored
                        ok = True

                if ok:
                    field_passed = True
                    valid_ev.append(
                        VerifiedFieldEvidence(
                            field=field_name,
                            span=matched_span,
                            excerpt=excerpt_clean,
                            valid=True,
                        )
                    )
                else:
                    warnings.append(f"字段 {field_name} 溯源校验失败（span={ev.span!r} 与原文不一致）")

            if not field_passed:
                invalid_fields.add(field_name)
                field_conf[field_name] = 0.0

        # 关键字段如果提供了值但完全没有提供任何合法 evidence，也视为未溯源作废
        for key in ("due_at", "start_at", "course", "action_required"):
            val = getattr(cleaned, key, None)
            if val and key not in {v.field for v in valid_ev}:
                invalid_fields.add(key)
                field_conf[key] = 0.0
                warnings.append(f"字段 {key} 缺少可回读证据，已作废")

        # 2) 清空作废字段，防止未溯源值进入下游卡片
        if "due_at" in invalid_fields:
            cleaned.due_at = None
        if "start_at" in invalid_fields:
            cleaned.start_at = None
        if "course" in invalid_fields:
            cleaned.course = None
        if "action_required" in invalid_fields:
            cleaned.action_required = None
        if "materials" in invalid_fields:
            cleaned.materials = []
        if "constraints" in invalid_fields:
            cleaned.constraints = []

        # 3) 时间解析与相对时间锚定校验
        verified_due = _aware(parse_datetime(cleaned.due_at)) if cleaned.due_at else None
        verified_start = _aware(parse_datetime(cleaned.start_at)) if cleaned.start_at else None
        verified_anchor = _aware(parse_datetime(cleaned.due_anchor_at)) if cleaned.due_anchor_at else None
        pub = _aware(published_at)

        requires_confirmation = False
        time_penalty = 1.0

        if verified_due is not None:
            if is_relative_time_expr(cleaned.due_expr_raw):
                if verified_anchor is None:
                    requires_confirmation = True
                    time_penalty *= 0.5
                    warnings.append("相对时间表述缺少 due_anchor_at，置信度减半并需人工确认")
            if pub is not None:
                if verified_due < pub:
                    requires_confirmation = True
                    time_penalty *= 0.5
                    warnings.append("抽取截止时间早于原文发布时间，置信度减半并需人工确认")
                elif verified_due - pub > MAX_DUE_HORIZON:
                    requires_confirmation = True
                    time_penalty *= 0.5
                    warnings.append("抽取截止时间晚于发布时间超过 180 天，置信度减半并需人工确认")

        # 4) 裁剪 L1 摘要长度硬上限（≤100 字）
        if len(cleaned.summary_l1) > SUMMARY_L1_LIMIT:
            cleaned.summary_l1 = cleaned.summary_l1[: SUMMARY_L1_LIMIT - 1] + "…"

        # 5) 计算最终置信度
        cleaned.field_confidence = field_conf
        recomputed = weighted_geometric_mean(field_conf)
        if recomputed == 0.0 and valid_ev and cleaned.confidence > 0:
            # 模型只给整体置信度未给逐字段置信度时的保守折算
            recomputed = round(max(0.0, min(0.85, cleaned.confidence)), 4)

        final_conf = round(recomputed * time_penalty, 4)
        all_invalid = not valid_ev
        if all_invalid:
            final_conf = 0.0
            requires_confirmation = True
            warnings.append("所有抽取字段均未通过溯源校验，禁止自动推送")
        elif final_conf < self.confidence_threshold:
            requires_confirmation = True

        cleaned.confidence = final_conf
        return VerificationReport(
            payload=cleaned,
            verified_due_at=verified_due,
            verified_start_at=verified_start,
            verified_anchor_at=verified_anchor,
            confidence=final_conf,
            requires_confirmation=requires_confirmation,
            valid_evidence=valid_ev,
            invalid_fields=sorted(invalid_fields),
            warnings=warnings,
            all_fields_invalid=all_invalid,
        )


__all__ = [
    "ExtractedEvidence",
    "ExtractionPayload",
    "FIELD_WEIGHTS",
    "SUMMARY_L1_LIMIT",
    "SpanVerifier",
    "VerificationReport",
    "VerifiedFieldEvidence",
    "is_relative_time_expr",
    "parse_span",
    "reanchor_verbatim_span",
    "weighted_geometric_mean",
]
