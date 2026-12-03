"""语义路由器（SemanticRouter）：降噪 + 敏感度分级 + 校园/商务意图分类。

核心职责：
1. **隐私守门员（先于任何云端调用）**：通过确定性规则识别成绩、学籍、身份证、薪酬等
   高敏文本，第一时间提升 ``data_class`` 到 ``SENSITIVE`` / ``RESTRICTED``，
   确保下游 ``ModelRouter`` 强制走本地模型。
2. **降噪过滤**：过滤群聊闲聊（"收到"、"+1"、"谢谢老师"、纯表情），避免浪费模型额度与刷屏。
3. **双域路由**：同时识别校园事务（作业/考试/测验/签到/直播/教务公告）与
   商务行政事务（审批/会议待办/报销/合同/培训）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from ..llm.gateway import LLMMessage
from ..llm.router import ModelRouter, TaskType
from ..models import DataClass, ItemKind

# 纯礼貌回复 / 群接龙噪音
_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^(?:收到|好的|明白|了解|谢谢|感谢|辛苦了?|赞|ok|okay|copy|roger|noted|\+1|1)"
        r"(?:\s*(?:老师|同学|各位|大家|领导|老板|班长|学委|助教|师兄|师姐))?[!！。.？?~～\s]*$",
        re.I,
    ),
    re.compile(r"^[\s\U0001F300-\U0001FAFF\u2600-\u27BF]+$"),  # 纯表情/空白
)

# 高敏/机密关键词（强制 RESTRICTED）
_RESTRICTED_RE = re.compile(r"(身份证|银行卡|薪酬|薪资|工资条|银行账号|护照号|社保号|绩效奖金|商业机密|合同报价)")
# 敏感关键词（强制 SENSITIVE）
_SENSITIVE_RE = re.compile(r"(成绩单|期末成绩|总评成绩|绩点|GPA|挂科|补考名单|学籍|处分|家庭住址|监护人电话|体检报告|请假病历)")

# 规则意图关键词（按高优先级排列）
_KIND_RULES: tuple[tuple[ItemKind, str, re.Pattern[str]], ...] = (
    (ItemKind.EXAM, "exam", re.compile(r"(期末考试|期中考试|补考|缓考|考场|准考证|监考|笔试|机试|开卷考试|闭卷考试|答辩)")),
    (ItemKind.HOMEWORK_REVIEW, "homework_review", re.compile(r"(互评|作业批改|评阅|同行评审)")),
    (ItemKind.ASSIGNMENT, "assignment", re.compile(r"(作业|实验报告|课程论文|大作业|小论文|提交报告|任务点|章节任务|ppt提交)")),
    (ItemKind.QUIZ, "quiz", re.compile(r"(测验|随堂测|小测|章测试|单元测试|在线测试|quiz)", re.I)),
    (ItemKind.ATTENDANCE, "attendance", re.compile(r"(签到|考勤|打卡|点名|签退)")),
    (ItemKind.LIVE, "live", re.compile(r"(直播|腾讯会议|钉钉会议|线上课堂|轻直播|入会|会议号|回放)")),
    (ItemKind.ADMIN, "approval", re.compile(r"(审批|报销|请假|出差申请|用章|盖章|合同评审|入职|转正|采购申请|立项|签字确认|OA流程)")),
    (ItemKind.ADMIN, "meeting_action", re.compile(r"(会议纪要|行动项|待办跟进|复盘|项目周报|客户回访|商务对接|排期确认|培训考核)")),
    (ItemKind.NOTICE, "notice", re.compile(r"(通知|公告|公示|放假安排|调课|停课|选课|报名|提醒全体)")),
)


class _LLMRouteOutput(BaseModel):
    is_actionable: bool = True
    kind: ItemKind = ItemKind.OTHER
    domain_tag: str = "general"
    reason: str = ""


@dataclass
class RouteDecision:
    """路由判定结果。"""

    is_noise: bool
    kind: ItemKind
    data_class: DataClass
    domain: str  # campus | business | general
    domain_tags: list[str] = field(default_factory=list)
    reason: str = ""
    used_llm: bool = False


def classify_data_class(text: str, *, base: DataClass = DataClass.INTERNAL) -> DataClass:
    """确定性敏感级别判定：只升不降，先于一切外部模型调用执行。"""
    if _RESTRICTED_RE.search(text):
        return DataClass.RESTRICTED
    if _SENSITIVE_RE.search(text):
        return DataClass.SENSITIVE if base != DataClass.RESTRICTED else base
    return base


def is_noise_text(text: str) -> bool:
    cleaned = (text or "").strip()
    if not cleaned:
        return True
    if len(cleaned) <= 2 and not any(ch.isdigit() for ch in cleaned):
        return True
    return any(p.match(cleaned) for p in _NOISE_PATTERNS)


class SemanticRouter:
    """混合路由器：确定性规则先行，模糊长文本按需调用轻量模型。"""

    def __init__(self, model_router: ModelRouter | None = None) -> None:
        self.model_router = model_router

    def route_rule(
        self,
        title: str,
        body: str,
        *,
        hint_kind: ItemKind | None = None,
        base_data_class: DataClass = DataClass.INTERNAL,
    ) -> RouteDecision:
        combined = f"{title}\n{body}".strip()
        data_class = classify_data_class(combined, base=base_data_class)

        if is_noise_text(combined):
            return RouteDecision(
                is_noise=True,
                kind=ItemKind.OTHER,
                data_class=data_class,
                domain="general",
                reason="命中短回复/群聊噪音规则",
            )

        matched_kind: ItemKind | None = None
        tags: list[str] = []
        for kind, tag, pattern in _KIND_RULES:
            if pattern.search(combined):
                if matched_kind is None:
                    matched_kind = kind
                tags.append(tag)

        final_kind = matched_kind or hint_kind or ItemKind.OTHER
        if any(t in {"approval", "meeting_action"} for t in tags) or final_kind == ItemKind.ADMIN:
            domain = "business"
        elif final_kind in {
            ItemKind.ASSIGNMENT,
            ItemKind.EXAM,
            ItemKind.QUIZ,
            ItemKind.ATTENDANCE,
            ItemKind.LIVE,
            ItemKind.HOMEWORK_REVIEW,
        }:
            domain = "campus"
        else:
            domain = "general"

        return RouteDecision(
            is_noise=False,
            kind=final_kind,
            data_class=data_class,
            domain=domain,
            domain_tags=tags,
            reason=f"规则命中标签：{', '.join(tags)}" if tags else "默认路由",
        )

    async def aroute(
        self,
        title: str,
        body: str,
        *,
        hint_kind: ItemKind | None = None,
        base_data_class: DataClass = DataClass.INTERNAL,
        use_llm_when_ambiguous: bool = True,
    ) -> RouteDecision:
        """先跑规则；仅当规则无法归类且配置了 ModelRouter 时用轻量模型兜底。"""
        base = self.route_rule(title, body, hint_kind=hint_kind, base_data_class=base_data_class)
        if base.is_noise or base.domain_tags or not use_llm_when_ambiguous or self.model_router is None:
            return base

        prompt = (
            "判断以下消息是否包含需要处理的事务或重要通知，并给出分类 kind "
            "(assignment/exam/quiz/attendance/live/notice/admin/homework_review/other)。\n"
            f"标题：{title}\n正文：{body[:800]}\n"
            '严格输出 JSON：{"is_actionable": true/false, "kind": "...", "domain_tag": "campus|business|general", "reason": "..."}'
        )
        try:
            out, _, _ = await self.model_router.complete_json(
                [
                    LLMMessage(role="system", content="你是校园与商务事务分类器，只输出合法 JSON。"),
                    LLMMessage(role="user", content=prompt),
                ],
                _LLMRouteOutput,
                task=TaskType.ROUTE,
                data_class=base.data_class,
                retries=0,
            )
            return RouteDecision(
                is_noise=not out.is_actionable,
                kind=out.kind,
                data_class=base.data_class,
                domain=out.domain_tag if out.domain_tag in {"campus", "business", "general"} else base.domain,
                domain_tags=[out.domain_tag],
                reason=out.reason or "模型语义路由",
                used_llm=True,
            )
        except Exception:
            # 路由失败绝不阻塞，直接回落规则结果
            return base


__all__ = [
    "RouteDecision",
    "SemanticRouter",
    "classify_data_class",
    "is_noise_text",
]
