"""权限感知 RAG 问答助手（QueryAgent）。

回答学生或商务人士的自然语言查询，例如：
- "我这周还有哪些没交？"
- "数据结构实验三什么命名格式？"
- "有没有信息冲突或待审批的事项？"

硬约束：
1. **检索前强制 RBAC + DataClass 过滤**：绝不把他人事务或未授权敏感记录塞进模型上下文；
2. **强制引用溯源**：每条结论必须绑定真实 ``Citation(item_id, platform, url, excerpt, data_as_of)``；
3. **诚实边界**：查不到时明确说明“当前库内未找到匹配记录”，并附带各平台数据滞后提示，不编造答案；
4. **双模式可用**：配置了 ``ModelRouter`` 时生成自然语言精简回答；无模型或模型故障时自动输出结构化确定性回答。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..entity.resolve import bigrams, normalize_name
from ..extract import TZ_CN
from ..llm.gateway import LLMError, LLMMessage
from ..llm.router import ModelRouter, TaskType
from ..models import Account, DataClass, EvidenceType, Item, ItemKind, ItemStatus, Platform, Role, SourceTier, utcnow
from ..store import Store

_EXPORT_EVIDENCE = {EvidenceType.EXPORT, EvidenceType.EXPORT_AUTOMATION}

_PLATFORM_QUERY_MAP: tuple[tuple[Platform, re.Pattern[str]], ...] = (
    (Platform.DINGTALK, re.compile(r"(钉钉|dingtalk)", re.I)),
    (Platform.XXT, re.compile(r"(学习通|超星)", re.I)),
    (Platform.ZHIDAO, re.compile(r"(智慧树|知到)", re.I)),
    (Platform.YBK, re.compile(r"(云班课|蓝墨)", re.I)),
)


@dataclass
class Citation:
    """一条可核查的问答引用。"""

    item_id: str
    title: str
    platform: Platform
    url: str | None = None
    excerpt: str | None = None
    due_at: datetime | None = None
    data_as_of: datetime | None = None


@dataclass
class QueryAnswer:
    """QueryAgent 的最终回答与证据清单。"""

    question: str
    answer: str
    citations: list[Citation] = field(default_factory=list)
    matched_item_ids: list[str] = field(default_factory=list)
    coverage_notes: list[str] = field(default_factory=list)
    used_llm: bool = False
    endpoint_used: str | None = None


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_CN)
    return dt.astimezone(TZ_CN)


def _is_visible_to(
    item: Item,
    account: Account | None,
    *,
    allow_sensitive: bool = False,
) -> bool:
    """检索前权限守卫（RBAC + DataClass）。"""
    # 敏感/高敏默认隔离，仅在显式授权且（管理员或本人归属）时放行
    if item.data_class in {DataClass.SENSITIVE, DataClass.RESTRICTED}:
        if not allow_sensitive:
            return False
        if account is None:
            return False
        if account.role not in {Role.ADMIN, Role.HR} and item.owner_account_id != account.id:
            return False

    if account is None or account.role in {Role.ADMIN}:
        return True

    # 个人/小团队助理模式下，未绑定特定 owner/audience 的公共/个人条目对当前用户可见
    unscoped = not item.owner_account_id and not item.audience_account_ids and not item.audience_roles
    if unscoped:
        return True
    if item.owner_account_id == account.id:
        return True
    if account.id in item.audience_account_ids:
        return True
    if account.role in item.audience_roles:
        return True
    return False


def _parse_query_filters(question: str, now: datetime) -> dict[str, object]:
    """从自然语言提问中提取时间窗、状态、平台等结构化过滤提示。"""
    q = question.strip()
    filters: dict[str, object] = {}

    if any(k in q for k in ("冲突", "不一致", "待确认")):
        filters["status"] = ItemStatus.CONFLICT
    elif any(k in q for k in ("逾期", "过期", "迟交")):
        filters["overdue_only"] = True
    elif any(k in q for k in ("没交", "未交", "未完成", "待办", "要做", "还有哪些", "待处理", "待审批")):
        filters["open_only"] = True
    elif any(k in q for k in ("已完成", "交了")):
        filters["status"] = ItemStatus.DONE

    if any(k in q for k in ("今天", "今日", "今晚")):
        filters["due_before"] = now.replace(hour=23, minute=59, second=59, microsecond=0)
    elif any(k in q for k in ("明天", "明日")):
        filters["due_before"] = (now + timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=0)
    elif any(k in q for k in ("本周", "这周", "一周", "7天")):
        filters["due_before"] = now + timedelta(days=7)

    matched_platforms: set[Platform] = set()
    for platform, pat in _PLATFORM_QUERY_MAP:
        if pat.search(q):
            matched_platforms.add(platform)
    if matched_platforms:
        filters["platforms"] = matched_platforms

    if any(k in q for k in ("审批", "报销", "请假", "会议", "行政")):
        filters["kind"] = ItemKind.ADMIN
    elif any(k in q for k in ("考试", "期中", "期末", "补考")):
        filters["kind"] = ItemKind.EXAM
    elif any(k in q for k in ("作业", "实验报告", "论文")):
        filters["kind"] = ItemKind.ASSIGNMENT

    return filters


def _lexical_score(question: str, item: Item) -> float:
    q_bg = bigrams(question)
    if not q_bg:
        return 0.0
    doc_text = " ".join(
        part
        for part in (
            item.title,
            item.course_id or "",
            item.summary_l1 or "",
            item.summary_l2 or "",
            item.body_raw or "",
        )
        if part
    )
    doc_bg = bigrams(doc_text)
    if not doc_bg:
        return 0.0
    overlap = len(q_bg & doc_bg) / len(q_bg)
    # 标题或课程精确子串命中给额外加分
    q_norm = normalize_name(question)
    title_norm = normalize_name(item.title)
    course_norm = normalize_name(item.course_id or "")
    bonus = 0.0
    if title_norm and title_norm in q_norm:
        bonus += 0.5
    if course_norm and len(course_norm) >= 2 and course_norm in q_norm:
        bonus += 0.4
    return overlap + bonus


class QueryAgent:
    """带权限边界与原文引用的校园/商务事务问答 Agent。"""

    def __init__(
        self,
        store: Store,
        *,
        model_router: ModelRouter | None = None,
        top_k: int = 8,
    ) -> None:
        self.store = store
        self.model_router = model_router
        self.top_k = top_k

    def retrieve(
        self,
        question: str,
        *,
        account: Account | None = None,
        now: datetime | None = None,
        allow_sensitive: bool = False,
    ) -> list[Item]:
        """执行权限过滤 + 结构化条件 + 词法相关性排序，返回 Top-K 证据条目。"""
        current = _aware(now) or utcnow().astimezone(TZ_CN)
        filters = _parse_query_filters(question, current)

        all_items = self.store.list_items()
        candidates: list[tuple[float, Item]] = []

        for item in all_items:
            if not _is_visible_to(item, account, allow_sensitive=allow_sensitive):
                continue

            status_filter = filters.get("status")
            if isinstance(status_filter, ItemStatus) and item.status != status_filter:
                continue
            if filters.get("open_only") and item.status not in {ItemStatus.OPEN, ItemStatus.CONFLICT, ItemStatus.EXPIRED}:
                continue
            if filters.get("overdue_only"):
                due = _aware(item.due_at)
                if not ((due is not None and due < current) or item.status == ItemStatus.EXPIRED):
                    continue

            due_before = filters.get("due_before")
            if isinstance(due_before, datetime):
                due = _aware(item.due_at)
                if due is None or due > due_before:
                    continue

            plat_filters = filters.get("platforms")
            if isinstance(plat_filters, set) and plat_filters:
                if not any(s.platform in plat_filters for s in item.sources):
                    continue

            kind_filter = filters.get("kind")
            if isinstance(kind_filter, ItemKind) and item.kind != kind_filter:
                continue

            lex = _lexical_score(question, item)
            # 紧迫未完成条目在开放式提问（如“我这周还有哪些没交”）里优先展示
            urgency_boost = 0.25 if item.status in {ItemStatus.OPEN, ItemStatus.CONFLICT} else 0.0
            total_score = lex + urgency_boost + 0.1 * item.priority_score

            # 如果没有任何结构化过滤器命中且词法完全无交集，过滤掉无关条目
            has_struct_filter = bool(filters)
            if not has_struct_filter and lex < 0.08:
                continue

            candidates.append((total_score, item))

        candidates.sort(
            key=lambda pair: (
                -pair[0],
                _aware(pair[1].due_at) or datetime.max.replace(tzinfo=TZ_CN),
            )
        )
        return [item for _, item in candidates[: self.top_k]]

    @staticmethod
    def _build_citations(items: list[Item]) -> tuple[list[Citation], list[str]]:
        citations: list[Citation] = []
        notes: list[str] = []
        for item in items:
            is_export = item.source_tier == SourceTier.EXPORT or any(
                s.evidence_type in _EXPORT_EVIDENCE for s in item.sources
            )
            as_of = _aware(item.data_as_of)
            if as_of is None and item.sources:
                as_of = _aware(item.sources[0].fetched_at)
            if item.sources:
                src = item.sources[0]
                citations.append(
                    Citation(
                        item_id=item.id,
                        title=item.title,
                        platform=src.platform,
                        url=src.url,
                        excerpt=src.excerpt,
                        due_at=_aware(item.due_at),
                        data_as_of=as_of,
                    )
                )
            if is_export and as_of is not None:
                plat = item.sources[0].platform.value if item.sources else "批量源"
                note = f"{plat} 为批量导出来源，数据截至 {as_of.strftime('%m-%d %H:%M')}，可能存在滞后"
                if note not in notes:
                    notes.append(note)
        return citations, notes

    @staticmethod
    def _render_rule_answer(question: str, items: list[Item], notes: list[str]) -> str:
        if not items:
            return "当前事务库中未找到与提问直接匹配的记录。若信息来自学习通/智慧树/云班课站内通知或未转发群聊，请先转发给助手或导入最新报表。"
        lines = [f"共查到 {len(items)} 条相关事务："]
        for idx, it in enumerate(items, 1):
            due_str = _aware(it.due_at).strftime("%Y-%m-%d %H:%M") if it.due_at else "未注明截止时间"
            plat = it.sources[0].platform.value if it.sources else "unknown"
            summary = it.summary_l1 or (it.body_raw[:60] if it.body_raw else it.title)
            status_tag = " [需人工确认/冲突]" if it.status == ItemStatus.CONFLICT or it.requires_confirmation else ""
            lines.append(f"{idx}. 【{it.title}】{status_tag}（来源：{plat}，截止：{due_str}）— {summary} [{it.id}]")
        if notes:
            lines.append("\n数据时效提示：" + "；".join(notes))
        return "\n".join(lines)

    async def ask(
        self,
        question: str,
        *,
        account: Account | None = None,
        now: datetime | None = None,
        allow_sensitive: bool = False,
    ) -> QueryAnswer:
        current = _aware(now) or utcnow().astimezone(TZ_CN)
        matched = self.retrieve(
            question,
            account=account,
            now=current,
            allow_sensitive=allow_sensitive,
        )
        citations, coverage_notes = self._build_citations(matched)

        if not matched or self.model_router is None:
            return QueryAnswer(
                question=question,
                answer=self._render_rule_answer(question, matched, coverage_notes),
                citations=citations,
                matched_item_ids=[it.id for it in matched],
                coverage_notes=coverage_notes,
                used_llm=False,
            )

        # 若命中条目包含任意敏感数据，自动提升路由级别走本地模型
        highest_class = DataClass.INTERNAL
        for it in matched:
            if it.data_class == DataClass.RESTRICTED:
                highest_class = DataClass.RESTRICTED
                break
            if it.data_class == DataClass.SENSITIVE:
                highest_class = DataClass.SENSITIVE

        context_lines: list[str] = []
        for it in matched:
            due = _aware(it.due_at).isoformat() if it.due_at else "未注明"
            plat = it.sources[0].platform.value if it.sources else "unknown"
            excerpt = it.sources[0].excerpt if it.sources and it.sources[0].excerpt else ""
            context_lines.append(
                f"- id={it.id} | 标题={it.title} | 类型={it.kind.value} | 状态={it.status.value} | "
                f"课程/项目={it.course_id or '无'} | 截止={due} | 平台={plat} | "
                f"摘要={it.summary_l2 or it.summary_l1 or ''} | 原文摘录={excerpt}"
            )

        sys_prompt = (
            "你是校园与商务事务问答助手。仅根据下方提供的事务记录回答用户问题。\n"
            "硬性规则：\n"
            "1. 只能陈述记录里明确存在的事实，严禁编造截止时间、提交方式或成绩。\n"
            "2. 每提到一条事务，必须在句末附带引用标记 [item_id]。\n"
            "3. 若记录中存在 status=conflict，必须提醒用户该项存在冲突需人工核对。\n"
            "4. 回答简洁、重点前置，先给结论再列要点。"
        )
        user_prompt = (
            f"当前时间：{current.isoformat()}\n"
            f"用户提问：{question}\n\n"
            f"可用事务记录：\n" + "\n".join(context_lines)
        )

        try:
            resp, _ = await self.model_router.complete(
                [
                    LLMMessage(role="system", content=sys_prompt),
                    LLMMessage(role="user", content=user_prompt),
                ],
                task=TaskType.QUERY,
                data_class=highest_class,
            )
            answer_text = resp.text.strip() or self._render_rule_answer(question, matched, coverage_notes)
            if coverage_notes and "滞后" not in answer_text and "数据截至" not in answer_text:
                answer_text += "\n\n数据时效提示：" + "；".join(coverage_notes)
            return QueryAnswer(
                question=question,
                answer=answer_text,
                citations=citations,
                matched_item_ids=[it.id for it in matched],
                coverage_notes=coverage_notes,
                used_llm=True,
                endpoint_used=resp.endpoint_name,
            )
        except LLMError:
            return QueryAnswer(
                question=question,
                answer=self._render_rule_answer(question, matched, coverage_notes),
                citations=citations,
                matched_item_ids=[it.id for it in matched],
                coverage_notes=coverage_notes,
                used_llm=False,
            )


__all__ = [
    "Citation",
    "QueryAgent",
    "QueryAnswer",
]
