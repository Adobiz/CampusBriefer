"""钉钉 Stream 长连接机器人运行时 + 轻量定时早晚报调度器。

优势（docs/PLATFORM-MATRIX.md §1.2）：
- 使用钉钉官方 **Stream 模式（出站 WebSocket）**，**不需要公网 IP、域名、HTTPS 证书或服务器端口映射**；
- 在自己电脑或内网机器跑一条命令，手机钉钉单聊就能直接发消息、转截图、收早晚报。

依赖：
- 仅在真正调用 ``DingTalkStreamRunner.run_forever()`` 时按需导入 ``dingtalk_stream``；
- 消息解析（``parse_chatbot_payload``）与定时调度（``DigestScheduler``）纯 Python 实现，零外部依赖且 100% 可测。
"""

from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..connectors.dingtalk import DingTalkClient, DingTalkError
from ..delivery import digest as digest_mod
from ..extract import TZ_CN
from ..llm.gateway import ImageInput
from ..models import utcnow
from ..store import Store
from .bot_handler import BotReply, DingTalkBotHandler, IncomingBotMessage
from .dingtalk_sender import DingTalkSender

logger = logging.getLogger(__name__)


@dataclass
class ParsedChatbotPayload:
    """从钉钉 Stream ChatbotMessage 原始 JSON 拆解出的标准字段。"""

    sender_staff_id: str
    sender_nick: str
    text: str
    download_codes: list[str] = field(default_factory=list)
    conversation_id: str = ""
    is_group: bool = False
    session_webhook: str = ""
    message_id: str = ""


def parse_chatbot_payload(data: dict[str, Any]) -> ParsedChatbotPayload:
    """兼容钉钉机器人 ``text`` / ``picture`` / ``richText`` 三类消息格式。"""
    msg_type = str(data.get("msgtype") or data.get("messageType") or "text")
    text_parts: list[str] = []
    download_codes: list[str] = []

    if msg_type == "text":
        content = (data.get("text") or {}).get("content")
        if content:
            text_parts.append(str(content).strip())
    elif msg_type == "picture":
        pic = data.get("content") or {}
        if isinstance(pic, dict) and pic.get("downloadCode"):
            download_codes.append(str(pic["downloadCode"]))
    elif msg_type == "richText":
        rich = ((data.get("content") or {}).get("richText")) or []
        if isinstance(rich, list):
            for node in rich:
                if not isinstance(node, dict):
                    continue
                if node.get("text"):
                    text_parts.append(str(node["text"]).strip())
                if node.get("downloadCode"):
                    download_codes.append(str(node["downloadCode"]))
    else:
        # 兜底尝试读取 text.content
        content = (data.get("text") or {}).get("content")
        if content:
            text_parts.append(str(content).strip())

    sender_staff_id = str(data.get("senderStaffId") or data.get("senderId") or "unknown")
    sender_nick = str(data.get("senderNick") or sender_staff_id)
    conv_type = str(data.get("conversationType") or "1")  # "1"=单聊, "2"=群聊

    return ParsedChatbotPayload(
        sender_staff_id=sender_staff_id,
        sender_nick=sender_nick,
        text="\n".join(p for p in text_parts if p).strip(),
        download_codes=download_codes,
        conversation_id=str(data.get("conversationId") or ""),
        is_group=(conv_type == "2"),
        session_webhook=str(data.get("sessionWebhook") or ""),
        message_id=str(data.get("msgId") or ""),
    )


@dataclass
class DigestScheduleConfig:
    """早报 / 晚报 / 周报推送时间配置（Asia/Shanghai 24 小时制 HH:MM）。"""

    morning_hm: str = "07:30"
    evening_hm: str = "20:30"
    weekly_hm: str = "08:00"
    weekly_weekday: int = 0  # 0 = Monday
    poll_seconds: float = 30.0


class DigestScheduler:
    """纯 asyncio 定时简报推送器（幂等按日分槽，单次失败不中断循环）。"""

    def __init__(
        self,
        store: Store,
        sender: DingTalkSender,
        *,
        bot_handler: DingTalkBotHandler | None = None,
        push_user_ids: list[str] | None = None,
        config: DigestScheduleConfig | None = None,
    ) -> None:
        self.store = store
        self.sender = sender
        self.bot_handler = bot_handler
        self.push_user_ids = list(push_user_ids or [])
        self.config = config or DigestScheduleConfig()
        self._fired_slots: set[str] = set()

    def resolve_targets(self) -> list[str]:
        targets: list[str] = []
        for uid in self.push_user_ids:
            if uid and uid not in targets:
                targets.append(uid)
        if self.bot_handler is not None:
            for uid in self.bot_handler.known_dingtalk_staff_ids():
                if uid and uid not in targets:
                    targets.append(uid)
        return targets

    def due_kinds(self, now: datetime) -> list[str]:
        """返回在 ``now`` 这一分钟应触发且尚未触发的简报档位列表。"""
        local = now.astimezone(TZ_CN) if now.tzinfo else now.replace(tzinfo=TZ_CN)
        hm = local.strftime("%H:%M")
        day_key = local.strftime("%Y-%m-%d")
        kinds: list[str] = []

        if hm == self.config.morning_hm and f"{day_key}:morning" not in self._fired_slots:
            kinds.append("morning")
        if hm == self.config.evening_hm and f"{day_key}:evening" not in self._fired_slots:
            kinds.append("evening")
        if (
            local.weekday() == self.config.weekly_weekday
            and hm == self.config.weekly_hm
            and f"{day_key}:weekly" not in self._fired_slots
        ):
            kinds.append("weekly")
        return kinds

    async def push_digest(
        self,
        kind: str,
        *,
        now: datetime | None = None,
        user_ids: list[str] | None = None,
    ) -> bool:
        current = (now or utcnow()).astimezone(TZ_CN)
        targets = list(user_ids) if user_ids else self.resolve_targets()
        if not targets:
            logger.info("digest skip kind=%s reason=no_recipients", kind)
            return False

        items = self.store.list_items()
        sources_by_item = {it.id: list(it.sources) for it in items}
        if kind == "evening":
            env = digest_mod.build_evening_digest(items, sources_by_item, current)
        elif kind == "weekly":
            env = digest_mod.build_weekly_digest(items, sources_by_item, current)
        else:
            env = digest_mod.build_morning_digest(items, sources_by_item, current)

        env.audience_account_ids = targets
        receipt = await self.sender.send(env)
        if not receipt.ok:
            logger.warning("digest push failed kind=%s error=%s", kind, receipt.error)
            return False
        logger.info("digest pushed kind=%s users=%s msg_id=%s", kind, len(targets), receipt.message_id)
        return True

    async def tick(self, *, now: datetime | None = None) -> list[str]:
        """执行一次定时检查，返回本轮实际推送成功的简报类型。"""
        current = (now or utcnow()).astimezone(TZ_CN)
        day_key = current.strftime("%Y-%m-%d")
        pushed: list[str] = []
        for kind in self.due_kinds(current):
            slot = f"{day_key}:{kind}"
            self._fired_slots.add(slot)
            try:
                ok = await self.push_digest(kind, now=current)
                if ok:
                    pushed.append(kind)
            except Exception as exc:  # 故障隔离：单次推送失败绝不抛出到主循环
                logger.exception("digest scheduler error kind=%s: %s", kind, type(exc).__name__)
        return pushed

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        while stop_event is None or not stop_event.is_set():
            await self.tick()
            await asyncio.sleep(self.config.poll_seconds)


class DingTalkStreamRunner:
    """桥接钉钉官方 ``dingtalk-stream`` SDK 与 ``DingTalkBotHandler``。"""

    def __init__(
        self,
        client: DingTalkClient,
        bot_handler: DingTalkBotHandler,
        *,
        scheduler: DigestScheduler | None = None,
    ) -> None:
        self.client = client
        self.bot_handler = bot_handler
        self.scheduler = scheduler

    async def process_raw_payload(self, data: dict[str, Any]) -> BotReply:
        """处理一条来自 Stream 的原始 JSON（下载图片 -> BotHandler -> sessionWebhook 回复）。"""
        parsed = parse_chatbot_payload(data)
        images: list[ImageInput] = []
        for code in parsed.download_codes:
            try:
                raw_bytes, mime = await self.client.download_robot_media(code)
                images.append(
                    ImageInput(
                        mime_type=mime or "image/png",
                        data_b64=base64.b64encode(raw_bytes).decode("ascii"),
                    )
                )
            except DingTalkError as exc:
                logger.warning("download dingtalk media failed: %s", exc)

        incoming = IncomingBotMessage(
            sender_staff_id=parsed.sender_staff_id,
            sender_nick=parsed.sender_nick,
            text=parsed.text,
            images=images,
            conversation_id=parsed.conversation_id,
            is_group=parsed.is_group,
            session_webhook=parsed.session_webhook,
            message_id=parsed.message_id,
        )
        reply = await self.bot_handler.handle(incoming)

        if parsed.session_webhook:
            try:
                at_users = [parsed.sender_staff_id] if parsed.is_group and parsed.sender_staff_id != "unknown" else None
                await self.client.reply_session_webhook(
                    parsed.session_webhook,
                    title=reply.title,
                    markdown_text=reply.markdown,
                    at_user_ids=at_users,
                )
            except DingTalkError as exc:
                logger.error("reply sessionWebhook failed: %s", exc)

        return reply

    async def run_forever(self, *, enable_scheduler: bool = True) -> None:
        """启动钉钉 Stream 出站长连接（以及可选的定时早晚报调度器）。"""
        try:
            import dingtalk_stream  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "未安装 dingtalk-stream SDK。请先运行：\n"
                '  uv pip install -e ".[dingtalk]"  或  uv pip install dingtalk-stream'
            ) from exc

        app_key = self.client.config.app_key
        app_secret = self.client.config.app_secret
        if not app_key or not app_secret:
            raise ValueError("启动钉钉 Stream 需要配置 dingtalk.app_key 与 dingtalk.app_secret（推荐走环境变量）")

        runner = self

        class _CampusChatbotHandler(dingtalk_stream.ChatbotHandler):
            async def process(self, callback: Any):
                raw_data = getattr(callback, "data", None) or {}
                try:
                    await runner.process_raw_payload(raw_data)
                except Exception as exc:  # 绝不让单条消息异常断开 WebSocket
                    logger.exception("bot message processing failed: %s", type(exc).__name__)
                return dingtalk_stream.AckMessage.STATUS_OK, "OK"

        credential = dingtalk_stream.Credential(app_key, app_secret)
        stream_client = dingtalk_stream.DingTalkStreamClient(credential)
        stream_client.register_callback_handler(
            dingtalk_stream.chatbot.ChatbotMessage.TOPIC,
            _CampusChatbotHandler(),
        )

        stop_event = asyncio.Event()
        sched_task: asyncio.Task[None] | None = None
        if enable_scheduler and self.scheduler is not None:
            sched_task = asyncio.create_task(self.scheduler.run_forever(stop_event))

        logger.info("dingtalk stream bot starting (scheduler=%s)", bool(sched_task))
        try:
            await stream_client.start()
        finally:
            stop_event.set()
            if sched_task is not None:
                sched_task.cancel()
                try:
                    await sched_task
                except asyncio.CancelledError:
                    pass


__all__ = [
    "DigestScheduleConfig",
    "DigestScheduler",
    "DingTalkStreamRunner",
    "ParsedChatbotPayload",
    "parse_chatbot_payload",
]
