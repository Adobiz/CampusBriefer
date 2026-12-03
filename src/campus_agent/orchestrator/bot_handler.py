"""手机钉钉单聊/群聊机器人交互大脑（DingTalkBotHandler）。

SDK 无关、纯异步可测。把手机钉钉里收到的每一条文字/截图消息路由到对应 Agent 能力：
- **随手转发通知、作业、审批、会议纪要或平台截图** → ``CaptureAgent`` + ``LLMExtractor`` + 去重冲突入库 → 返回结构化确认卡片；
- **自然语言提问**（如“我这周在学习通还有哪些没交？”“数据结构实验三要求？”）→ ``QueryAgent`` 权限感知检索 + 原文引用；
- **快捷指令**（中英文均支持，手机端单手好敲）：
  - ``今日`` / ``待办`` / ``/plan``：当前角色行动清单
  - ``早报`` / ``晚报`` / ``周报`` / ``/digest``：精简日报/周报
  - ``待确认`` / ``冲突`` / ``/review``：查看人工复核队列
  - ``确认 <ID> [截止时间]`` / ``/approve <ID>``：裁决通过或消解冲突
  - ``完成 <ID>`` / ``/done <ID>``：勾选完成
  - ``切换 学生|商务|双轨`` / ``/mode student|business|hybrid``：即时切换角色模式
  - ``状态`` / ``/health`` / ``帮助`` / ``/help``：健康自检与命令提示
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from ..agents import (
    ActionPlan,
    AssistantPipeline,
    CaptureInput,
    PersonaMode,
)
from ..delivery import digest as digest_mod
from ..extract import TZ_CN, parse_datetime
from ..llm.gateway import ImageInput
from ..models import (
    Account,
    Item,
    ItemStatus,
    Platform,
    PlatformAccount,
    Role,
    utcnow,
)
from ..store import Store

_QUESTION_PREFIX_RE = re.compile(
    r"^(?:/(?:ask|query)\s+|查一下|查询|问一下|帮我查|我这周|我本周|我今天|我明天|还有哪些|有什么|有没有|哪[些个]|什么时候|几点)",
    re.I,
)
_APPROVE_RE = re.compile(r"^(?:/approve|确认|通过)\s+(\S+)(?:\s+(.+))?$", re.I)
_DONE_RE = re.compile(r"^(?:/done|完成|已完成)\s+(\S+)$", re.I)
_MODE_RE = re.compile(r"^(?:/mode|切换|模式)\s*(student|business|hybrid|学生|商务|行政|双轨)$", re.I)
_PLAN_RE = re.compile(r"^(?:/plan|今日|待办|计划|清单)(?:\s+(student|business|hybrid|学生|商务|双轨))?$", re.I)
_DIGEST_RE = re.compile(r"^(?:/digest|早报|晚报|周报)(?:\s+(morning|evening|weekly))?$", re.I)

_MODE_ALIAS: dict[str, PersonaMode] = {
    "student": PersonaMode.STUDENT,
    "学生": PersonaMode.STUDENT,
    "business": PersonaMode.BUSINESS,
    "商务": PersonaMode.BUSINESS,
    "行政": PersonaMode.BUSINESS,
    "hybrid": PersonaMode.HYBRID,
    "双轨": PersonaMode.HYBRID,
}

_HELP_TEXT = """### 校园 / 商务统一事务助理 · 使用指南

直接**转发任意通知、群消息、审批或学习通/智慧树/云班课截图**给我，即可自动拆项、去重并提取截止时间。

**常用快捷指令：**
- `待办` / `今日` — 查看按优先级排序的行动清单
- `早报` / `晚报` / `周报` — 生成精简简报（含数据滞后提示）
- `待确认` — 查看低置信或跨平台时间冲突事项
- `确认 <ID> [2026-12-05 23:59]` — 人工确认通过或裁决冲突时间
- `完成 <ID>` — 将某条事务标记为已完成
- `切换 学生` / `切换 商务` / `切换 双轨` — 实时切换事务权重模式
- 直接发问（如 `我这周在学习通还有哪些没交？`）— 带原文引用回答
- `状态` — 查看数据库、模型与待复核健康状态"""


@dataclass
class IncomingBotMessage:
    """从钉钉 Stream 或本地模拟器收到的统一消息结构。"""

    sender_staff_id: str
    sender_nick: str = "用户"
    text: str = ""
    images: list[ImageInput] = field(default_factory=list)
    conversation_id: str = ""
    is_group: bool = False
    session_webhook: str = ""
    message_id: str = ""
    received_at: datetime | None = None


@dataclass
class BotReply:
    """机器人回复给钉钉单聊/群聊的 Markdown 内容。"""

    title: str
    markdown: str
    intent: str  # help | plan | digest | review | approve | done | mode | health | ask | capture


def _fmt_dt(dt: datetime | None) -> str:
    if dt is None:
        return "未注明截止"
    aware = dt.astimezone(TZ_CN) if dt.tzinfo else dt.replace(tzinfo=TZ_CN)
    return aware.strftime("%m-%d %H:%M")


def _looks_like_question(text: str) -> bool:
    t = text.strip()
    if not t:
        return False
    if _QUESTION_PREFIX_RE.match(t):
        return True
    # 简短问句（<= 60 字且以问号结尾，且不含明显多条列表或“通知/提交/截止”）
    if len(t) <= 60 and t.endswith(("?", "？")) and "\n" not in t:
        return True
    return False


def _render_plan_markdown(plan: ActionPlan) -> str:
    lines = [f"### {plan.headline}", f"> 生成时间：{_fmt_dt(plan.generated_at)}", ""]

    def _sec(name: str, items: list[Item]) -> None:
        if not items:
            return
        lines.append(f"**{name}（{len(items)}）**")
        for it in items[:8]:
            plats = "/".join(sorted({s.platform.value for s in it.sources})) or "manual"
            due = _fmt_dt(it.due_at)
            summary = it.summary_l1 or ""
            tail = f"\n  > {summary}" if summary and summary != it.title else ""
            lines.append(f"- `{it.id}` **{it.title}**（{plats} · 截止 {due}）{tail}")
        if len(items) > 8:
            lines.append(f"- … 其余 {len(items) - 8} 项已省略")
        lines.append("")

    _sec("已逾期", plan.overdue)
    _sec("今日截止", plan.due_today)
    _sec("72 小时内", plan.due_soon_72h)
    _sec("需人工确认 / 冲突", plan.needs_review)
    _sec("稍后 / 无明确截止", plan.upcoming)
    _sec("公告", plan.notices)

    if plan.stale_warnings:
        lines.append("**数据时效提示**")
        for w in plan.stale_warnings:
            lines.append(f"- ⚠️ {w}")
        lines.append("")

    return "\n".join(lines).strip()


class DingTalkBotHandler:
    """把手机钉钉消息分发给 ``AssistantPipeline`` 的无状态对话处理器。"""

    def __init__(
        self,
        store: Store,
        pipeline: AssistantPipeline,
        *,
        allowed_staff_ids: set[str] | None = None,
    ) -> None:
        self.store = store
        self.pipeline = pipeline
        self.allowed_staff_ids = set(allowed_staff_ids) if allowed_staff_ids else None
        # 支持多用户各自记住自己的 Persona 偏好（内存中，重启回落默认模式）
        self._user_personas: dict[str, PersonaMode] = {}

    def _ensure_account(self, msg: IncomingBotMessage) -> Account:
        acc_id = f"dt_{msg.sender_staff_id}"
        existing = self.store.get_account(acc_id)
        if existing is not None:
            return existing
        acc = Account(
            id=acc_id,
            display_name=msg.sender_nick or msg.sender_staff_id,
            role=Role.STAFF if self.pipeline.planner.policy.mode == PersonaMode.BUSINESS else Role.STUDENT,
            platform_accounts=[
                PlatformAccount(
                    platform=Platform.DINGTALK,
                    external_id=msg.sender_staff_id,
                    verified=True,
                    link_confidence=1.0,
                )
            ],
        )
        self.store.upsert_account(acc)
        return acc

    def known_dingtalk_staff_ids(self) -> list[str]:
        """返回所有已与单聊机器人互动过的钉钉 staffId，供定时早晚报自动推送。"""
        staff_ids: list[str] = []
        for acc in self.store.list_accounts():
            for pa in acc.platform_accounts:
                if pa.platform == Platform.DINGTALK and pa.external_id not in staff_ids:
                    staff_ids.append(pa.external_id)
        return staff_ids

    async def handle(self, msg: IncomingBotMessage) -> BotReply:
        if self.allowed_staff_ids is not None and msg.sender_staff_id not in self.allowed_staff_ids:
            return BotReply(
                title="访问受限",
                markdown="当前机器人仅对白名单成员开放，请联系管理员添加你的钉钉账号。",
                intent="help",
            )

        now = (msg.received_at or utcnow()).astimezone(TZ_CN)
        account = self._ensure_account(msg)
        text = (msg.text or "").strip()

        # 1) 帮助
        if not text and not msg.images:
            return BotReply(title="使用指南", markdown=_HELP_TEXT, intent="help")
        if text.lower() in {"/help", "help", "帮助", "菜单", "?"}:
            return BotReply(title="使用指南", markdown=_HELP_TEXT, intent="help")

        # 2) 健康状态
        if text.lower() in {"/health", "状态", "健康"}:
            return self._handle_health(account)

        # 3) 切换角色模式
        m_mode = _MODE_RE.match(text)
        if m_mode and not msg.images:
            target_mode = _MODE_ALIAS[m_mode.group(1).lower()]
            self._user_personas[account.id] = target_mode
            self.pipeline.planner = self.pipeline.planner.__class__(target_mode)
            return BotReply(
                title="模式已切换",
                markdown=f"已切换为 **{self.pipeline.planner.policy.label}**（`{target_mode.value}`）。\n\n发送 `待办` 查看更新后的行动排序。",
                intent="mode",
            )

        # 4) 行动计划 / 今日待办
        m_plan = _PLAN_RE.match(text)
        if m_plan and not msg.images:
            mode_override = _MODE_ALIAS[m_plan.group(1).lower()] if m_plan.group(1) else self._user_personas.get(account.id)
            if mode_override is not None:
                self.pipeline.planner = self.pipeline.planner.__class__(mode_override)
            plan = self.pipeline.plan(now=now, audience=account)
            return BotReply(title=plan.headline, markdown=_render_plan_markdown(plan), intent="plan")

        # 5) 早报 / 晚报 / 周报
        m_dig = _DIGEST_RE.match(text)
        if m_dig and not msg.images:
            raw_cmd = text.split()[0].lower()
            kind = m_dig.group(2).lower() if m_dig.group(2) else {
                "早报": "morning",
                "晚报": "evening",
                "周报": "weekly",
            }.get(raw_cmd, "morning")
            items = self.store.list_items()
            sources_by_item = {it.id: list(it.sources) for it in items}
            if kind == "evening":
                env = digest_mod.build_evening_digest(items, sources_by_item, now)
            elif kind == "weekly":
                env = digest_mod.build_weekly_digest(items, sources_by_item, now)
            else:
                env = digest_mod.build_morning_digest(items, sources_by_item, now)
            return BotReply(title=env.title, markdown=digest_mod.to_markdown(env), intent="digest")

        # 6) 查看人工确认队列
        if text.lower() in {"/review", "待确认", "复核", "冲突"} and not msg.images:
            return self._handle_review_list()

        # 7) 确认 / 裁决人工队列
        m_app = _APPROVE_RE.match(text)
        if m_app and not msg.images:
            return self._handle_approve(m_app.group(1), m_app.group(2), reviewer=account.id)

        # 8) 勾选完成
        m_done = _DONE_RE.match(text)
        if m_done and not msg.images:
            return self._handle_done(m_done.group(1))

        # 9) 自然语言问答
        if not msg.images and _looks_like_question(text):
            clean_q = re.sub(r"^/(?:ask|query)\s+", "", text, flags=re.I).strip()
            ans = await self.pipeline.ask(clean_q, account=account, now=now)
            lines = [ans.answer]
            if ans.citations:
                lines.append("\n**引用来源**")
                for idx, c in enumerate(ans.citations[:5], 1):
                    link = f" [查看原文]({c.url})" if c.url else ""
                    due = f" · 截止 {_fmt_dt(c.due_at)}" if c.due_at else ""
                    lines.append(f"{idx}. `{c.item_id}` {c.title}（{c.platform.value}{due}）{link}")
            return BotReply(title="事务查询结果", markdown="\n".join(lines), intent="ask")

        # 10) 默认：补盲采集（文本 / 长公告 / 多模态截图）
        report = await self.pipeline.capture_and_ingest(
            CaptureInput(
                text=text,
                images=list(msg.images),
                actor=msg.sender_nick or msg.sender_staff_id,
                occurred_at=now,
                channel_label="dingtalk_single_chat" if not msg.is_group else "dingtalk_group_at",
            ),
            owner_account_id=account.id,
        )
        return self._format_capture_reply(report)

    # ------------------------------------------------------------ 内部处理

    def _handle_health(self, account: Account) -> BotReply:
        items = self.store.list_items()
        pending = self.store.list_review_tasks(state="pending")
        open_cnt = sum(1 for i in items if i.status == ItemStatus.OPEN)
        conflict_cnt = sum(1 for i in items if i.status == ItemStatus.CONFLICT)
        done_cnt = sum(1 for i in items if i.status == ItemStatus.DONE)
        model_info = (
            "已接入（" + ", ".join(self.pipeline.model_router.endpoints.keys()) + "）"
            if self.pipeline.model_router is not None
            else "离线确定性模式（未配置 LLM）"
        )
        md = (
            f"### 助理运行状态\n"
            f"- **当前模式**：{self.pipeline.planner.policy.label}\n"
            f"- **模型状态**：{model_info}\n"
            f"- **事务统计**：进行中 {open_cnt} / 冲突 {conflict_cnt} / 已完成 {done_cnt}（总计 {len(items)}）\n"
            f"- **待人工确认**：{len(pending)} 条\n"
            f"- **当前账号**：`{account.id}`"
        )
        return BotReply(title="助理运行状态", markdown=md, intent="health")

    def _handle_review_list(self) -> BotReply:
        tasks = self.store.list_review_tasks(state="pending")
        if not tasks:
            return BotReply(title="人工确认队列", markdown="当前没有待确认或冲突事项。", intent="review")
        lines = [f"### 待人工确认队列（{len(tasks)} 条）", ""]
        for t in tasks[:10]:
            it = self.store.get_item(t["item_id"])
            title = it.title if it else "（未知事务）"
            lines.append(f"- `{t['id']}` · **{title}**（`{t['item_id']}`）")
            lines.append(f"  > 原因：{t['reason']}")
            if it and it.conflicts:
                for c in it.conflicts:
                    vals = " vs ".join(f"{v.platform.value}:{v.value}" for v in c.values)
                    lines.append(f"  > 冲突({c.field})：{vals}")
        lines.append("\n回复 `确认 <ID>` 或 `确认 <ID> 2026-12-05 23:59` 即可裁决。")
        return BotReply(title=f"待确认队列（{len(tasks)}）", markdown="\n".join(lines), intent="review")

    def _handle_approve(self, target: str, resolve_due: str | None, *, reviewer: str) -> BotReply:
        matched = None
        for t in self.store.list_review_tasks(state="pending"):
            if t["id"] == target or t["item_id"] == target:
                matched = t
                break
        if matched is None:
            return BotReply(
                title="未找到复核项",
                markdown=f"未找到待确认任务或事务 `{target}`，请先发送 `待确认` 查看列表。",
                intent="approve",
            )

        it = self.store.get_item(matched["item_id"])
        due_note = ""
        if it is not None:
            if resolve_due and resolve_due.strip():
                dt = parse_datetime(resolve_due.strip())
                if dt is None:
                    return BotReply(
                        title="时间格式错误",
                        markdown=f"无法解析截止时间 `{resolve_due}`，请使用 `2026-12-05 23:59` 格式。",
                        intent="approve",
                    )
                it.due_at = dt
                due_note = f"，截止时间已定为 **{_fmt_dt(dt)}**"
            it.requires_confirmation = False
            if it.status == ItemStatus.CONFLICT:
                it.status = ItemStatus.OPEN
                it.conflicts = []
            if it.confidence < 0.85:
                it.confidence = 0.85
            it.last_updated_at = utcnow()
            self.store.upsert_item(it)

        self.store.decide_review_task(matched["id"], "approved", reviewer_account_id=reviewer)
        self.store.audit(
            "review_decision",
            "review_task",
            matched["id"],
            actor_account_id=reviewer,
            detail={"item_id": matched["item_id"], "state": "approved", "resolve_due": resolve_due},
        )
        title = it.title if it else matched["item_id"]
        return BotReply(
            title="已确认通过",
            markdown=f"已确认 **{title}**（`{matched['item_id']}`）{due_note}，现已进入正常提醒流。",
            intent="approve",
        )

    def _handle_done(self, item_id: str) -> BotReply:
        it = self.store.get_item(item_id)
        if it is None:
            return BotReply(
                title="未找到事务",
                markdown=f"未找到事务 `{item_id}`，可发送 `待办` 查看准确编号。",
                intent="done",
            )
        it.status = ItemStatus.DONE
        it.last_updated_at = utcnow()
        self.store.upsert_item(it)
        self.store.audit("mark_done", "item", it.id, detail={"title": it.title})
        return BotReply(
            title="已完成",
            markdown=f"已标记完成：**{it.title}**（`{it.id}`）。",
            intent="done",
        )

    def _format_capture_reply(self, report) -> BotReply:
        st = report.ingest.stats
        cap = report.capture
        if report.ingest.skipped_noise and st.new_items == 0 and st.updated_items == 0 and st.conflicts_detected == 0:
            return BotReply(
                title="已忽略闲聊",
                markdown="该条消息判定为礼貌回复/非事务内容，未写入待办。",
                intent="capture",
            )

        lines = [
            f"### 已收纳入统一事务库（识别来源：`{cap.detected_platform.value}`）",
            f"- 新增 **{st.new_items}** / 合并 **{st.updated_items}** / 重复跳过 **{st.duplicates}** / 冲突 **{st.conflicts_detected}**",
            "",
        ]
        # 列出本次捕获/合并后的核心条目
        shown = 0
        for ev in cap.events[:6]:
            row = self.store.get_event(ev.platform, ev.external_id)
            item_id = row.get("item_id") if row else None
            it = self.store.get_item(item_id) if item_id else None
            if it is None:
                continue
            shown += 1
            due = _fmt_dt(it.due_at)
            tag = " ⚠️冲突需确认" if it.status == ItemStatus.CONFLICT else (" 🔎待确认" if it.requires_confirmation else "")
            summary = it.summary_l1 or ""
            extra = f"\n  > {summary}" if summary and summary != it.title else ""
            lines.append(f"- `{it.id}` **{it.title}**（{ev.platform.value} · 截止 {due}{tag}）{extra}")

        if report.ingest.review_tasks:
            lines.append("\n⚠️ 以下条目已进入人工确认队列（回复 `确认 <ID>` 放行）：")
            for t in report.ingest.review_tasks:
                lines.append(f"- `{t.id}`：{t.reason}")

        for w in cap.warnings:
            lines.append(f"\n> 提示：{w}")

        return BotReply(
            title=f"已收录 {st.new_items + st.updated_items + st.conflicts_detected} 条事务",
            markdown="\n".join(lines).strip(),
            intent="capture",
        )


__all__ = [
    "BotReply",
    "DingTalkBotHandler",
    "IncomingBotMessage",
]
