"""多模态补盲采集 Agent（CaptureAgent）。

面向**个人 / 小团队助理**的核心破局点：
由于钉钉机器人无法读取群聊历史，学习通/智慧树/云班课也没有站内通知读接口，
用户只需把任意来源的**群聊长消息、通知文本、截图、会议纪要、邮件**转发给助手，
``CaptureAgent`` 会自动：
1. 识别真实来源平台（学习通 / 知到 / 云班课 / 钉钉 / 手动）；
2. 将一条包含多个事项的复合消息（如辅导员群长公告、会议纪要行动项）拆分为多条独立 ``RawEvent``；
3. 若含截图（``ImageInput``），调用支持视觉的云端或本地多模态模型转写原文并拆项；
4. 生成确定性幂等 ``external_id``（重复转发同一消息不产生重复事务），无缝交由下游去重入库。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from ..extract import TZ_CN
from ..llm.gateway import ImageInput, LLMError, LLMMessage
from ..llm.router import ModelRouter, TaskType
from ..models import DataClass, EvidenceType, Platform, RawEvent, SourceTier, content_hash, utcnow
from .semantic_router import classify_data_class

_PLATFORM_HINTS: tuple[tuple[Platform, re.Pattern[str]], ...] = (
    (Platform.XXT, re.compile(r"(学习通|超星|chaoxing|任务点|章节测验)", re.I)),
    (Platform.ZHIDAO, re.compile(r"(智慧树|知到|zhihuishu|树下)", re.I)),
    (Platform.YBK, re.compile(r"(云班课|蓝墨|mosoteach|班课号|轻直播)", re.I)),
    (Platform.DINGTALK, re.compile(r"(钉钉|dingtalk|OA审批|钉闪会)", re.I)),
)

# 编号列表拆分（例如 "1. ..." / "1、" / "（1）"）
_BULLET_SPLIT_RE = re.compile(r"(?:^|\n)\s*(?:(?:\d+[.、)）])|(?:[（(]\d+[)）])|(?:[一二三四五六七八九十]+、)|(?:[-•*]\s+))")

# 保守的显式绝对日期匹配（仅用于无 LLM 离线捕获时的兜底，不猜测相对时间）
_EXPLICIT_DUE_RE = re.compile(
    r"(20\d{2}[年/-]\d{1,2}[月/-]\d{1,2}日?(?:\s*\d{1,2}:\d{2}(?::\d{2})?)?)"
)


def _extract_explicit_due(text: str) -> str | None:
    m = _EXPLICIT_DUE_RE.search(text or "")
    if not m:
        return None
    raw = m.group(1).strip()
    # 统一归一化为 parse_datetime 可解析格式
    norm = raw.replace("年", "-").replace("月", "-").replace("日", "")
    return re.sub(r"\s+", " ", norm).strip()


class _CapturedEntry(BaseModel):
    platform: Platform = Platform.MANUAL
    event_type: str = "notice"
    title: str
    body: str
    course_hint: str | None = None
    url: str | None = None


class _CaptureBatch(BaseModel):
    items: list[_CapturedEntry] = Field(default_factory=list)


@dataclass
class CaptureInput:
    """用户转发给个人/小团队助手的任意非结构化输入。"""

    text: str = ""
    images: list[ImageInput] = field(default_factory=list)
    platform_hint: Platform | None = None
    actor: str | None = None
    occurred_at: datetime | None = None
    source_url: str | None = None
    raw_ref: str | None = None
    channel_label: str = "manual_forward"


@dataclass
class CaptureResult:
    events: list[RawEvent]
    detected_platform: Platform
    data_class: DataClass
    used_llm: bool
    used_vision: bool
    warnings: list[str] = field(default_factory=list)


def detect_platform(text: str, hint: Platform | None = None) -> Platform:
    if hint is not None:
        return hint
    for platform, pattern in _PLATFORM_HINTS:
        if pattern.search(text or ""):
            return platform
    return Platform.MANUAL


def _split_text_deterministic(text: str) -> list[str]:
    """无 LLM 时的编号列表拆分器：把多条待办拆成独立片段。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    matches = list(_BULLET_SPLIT_RE.finditer(cleaned))
    if len(matches) < 2:
        return [cleaned]

    parts: list[str] = []
    # 如果编号列表前有公共背景（如“【数据结构课程群通知】”），作为前缀保留给每条子项
    prefix = cleaned[: matches[0].start()].strip()
    for idx, m in enumerate(matches):
        seg_start = m.end()
        seg_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
        seg = cleaned[seg_start:seg_end].strip()
        if not seg:
            continue
        combined = f"{prefix}\n{seg}" if prefix and len(prefix) <= 60 else seg
        parts.append(combined)
    return parts or [cleaned]


def _make_title(text: str) -> str:
    first_line = (text.strip().splitlines() or [""])[0].strip()
    if len(first_line) <= 36:
        return first_line or "转发事务"
    return first_line[:35] + "…"


class CaptureAgent:
    """把碎片文本、长公告、截图转化为规范 ``RawEvent`` 列表。"""

    def __init__(self, model_router: ModelRouter | None = None) -> None:
        self.model_router = model_router

    async def capture(self, inp: CaptureInput) -> CaptureResult:
        occurred = inp.occurred_at or utcnow().astimezone(TZ_CN)
        text = (inp.text or "").strip()
        has_images = bool(inp.images)
        data_class = classify_data_class(text)
        default_platform = detect_platform(text, inp.platform_hint)
        warnings: list[str] = []

        if not text and not has_images:
            return CaptureResult(
                events=[],
                detected_platform=default_platform,
                data_class=data_class,
                used_llm=False,
                used_vision=False,
                warnings=["输入为空（无文本且无图片）"],
            )

        # 有图片或复合长文本且配了模型时，走多模态/LLM 拆项
        if self.model_router is not None and (has_images or len(text) >= 40):
            try:
                batch = await self._capture_with_llm(
                    inp,
                    default_platform=default_platform,
                    data_class=data_class,
                    require_vision=has_images,
                )
                if batch.items:
                    events = [
                        self._to_raw_event(
                            entry,
                            occurred_at=occurred,
                            inp=inp,
                            fallback_platform=default_platform,
                        )
                        for entry in batch.items
                    ]
                    return CaptureResult(
                        events=events,
                        detected_platform=events[0].platform,
                        data_class=data_class,
                        used_llm=True,
                        used_vision=has_images,
                        warnings=warnings,
                    )
            except LLMError as exc:
                warnings.append(f"模型补盲解析失败，已回落规则拆分：{exc}")

        if not text and has_images:
            warnings.append("图片未配置可用视觉模型，已保留占位事件等待人工核对")
            placeholder = _CapturedEntry(
                platform=default_platform,
                event_type="notice",
                title="待核对截图事务",
                body="收到截图附件，当前未启用视觉解析，请人工查看原图确认。",
                url=inp.source_url,
            )
            return CaptureResult(
                events=[
                    self._to_raw_event(
                        placeholder,
                        occurred_at=occurred,
                        inp=inp,
                        fallback_platform=default_platform,
                    )
                ],
                detected_platform=default_platform,
                data_class=data_class,
                used_llm=False,
                used_vision=False,
                warnings=warnings,
            )

        # 确定性规则拆分兜底
        segments = _split_text_deterministic(text)
        events = []
        for seg in segments:
            seg_platform = detect_platform(seg, inp.platform_hint)
            if seg_platform == Platform.MANUAL and default_platform != Platform.MANUAL:
                seg_platform = default_platform
            entry = _CapturedEntry(
                platform=seg_platform,
                event_type="notice",
                title=_make_title(seg),
                body=seg,
                url=inp.source_url,
            )
            events.append(
                self._to_raw_event(
                    entry,
                    occurred_at=occurred,
                    inp=inp,
                    fallback_platform=default_platform,
                )
            )

        return CaptureResult(
            events=events,
            detected_platform=default_platform,
            data_class=data_class,
            used_llm=False,
            used_vision=False,
            warnings=warnings,
        )

    async def _capture_with_llm(
        self,
        inp: CaptureInput,
        *,
        default_platform: Platform,
        data_class: DataClass,
        require_vision: bool,
    ) -> _CaptureBatch:
        assert self.model_router is not None
        sys_prompt = (
            "你是校园与商务碎片信息采集器。把用户转发的群聊、公告、会议纪要或平台截图，"
            "忠实拆分为一条或多条独立事务条目。\n"
            "硬性规则：\n"
            "1. 如果原文包含多件不同截止日期或不同负责人的事，拆成多条 items；只有一件事就输出 1 条。\n"
            "2. body 必须原样保留原文或截图中的准确文字（不要改写时间、金额、命名规则或链接）。\n"
            "3. platform 只能从 dingtalk / xxt / zhidao / ybk / manual 选择。\n"
            '4. 严格输出 JSON：{"items": [{"platform": "...", "event_type": "assignment|exam|quiz|attendance|live|notice|admin|todo", "title": "...", "body": "...", "course_hint": null, "url": null}]}'
        )
        user_text = (
            f"平台提示：{default_platform.value}\n"
            f"转发文本：\n{inp.text or '（见附图，请逐字识别图片中的通知或待办信息）'}"
        )
        batch, _, _ = await self.model_router.complete_json(
            [
                LLMMessage(role="system", content=sys_prompt),
                LLMMessage(role="user", content=user_text, images=list(inp.images)),
            ],
            _CaptureBatch,
            task=TaskType.CAPTURE_VISION if require_vision else TaskType.EXTRACT,
            data_class=data_class,
            require_vision=require_vision,
            retries=1,
        )
        return batch

    @staticmethod
    def _to_raw_event(
        entry: _CapturedEntry,
        *,
        occurred_at: datetime,
        inp: CaptureInput,
        fallback_platform: Platform,
    ) -> RawEvent:
        platform = entry.platform if entry.platform != Platform.MANUAL else fallback_platform
        # 确定性幂等 ID：同一条转发文本/截图重复投递时产出相同 external_id
        fingerprint = content_hash(platform.value, entry.title.strip(), entry.body.strip())[:16]
        payload: dict[str, Any] = {
            "title": entry.title.strip(),
            "body": entry.body.strip(),
            "evidence_type": EvidenceType.MANUAL.value,
            "channel": inp.channel_label,
        }
        if entry.course_hint:
            payload["courseName"] = entry.course_hint
        if entry.url or inp.source_url:
            payload["url"] = entry.url or inp.source_url
        explicit_due = _extract_explicit_due(entry.body)
        if explicit_due:
            payload["due"] = explicit_due

        raw = RawEvent(
            platform=platform,
            event_type=entry.event_type or "notice",
            external_id=f"cap_{fingerprint}",
            occurred_at=occurred_at,
            actor=inp.actor,
            payload=payload,
            raw_ref=inp.raw_ref,
            source_tier=SourceTier.MANUAL,
        )
        raw.ensure_hash()
        return raw


__all__ = [
    "CaptureAgent",
    "CaptureInput",
    "CaptureResult",
    "detect_platform",
]
