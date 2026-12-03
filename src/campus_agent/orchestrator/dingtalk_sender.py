"""钉钉真实发送器（DingTalkSender）：把 ``DeliveryEnvelope`` 推往手机钉钉。

支持三种发送通道（``channel``）：
- ``oto``（默认，推荐个人/小团队单聊机器人）：走 ``/v1.0/robot/oToMessages/batchSend``；
- ``work_notification``：走企业内部应用工作通知 ``asyncsend_v2``；
- ``webhook``：走自定义群机器人 Webhook（加签）。

每次发送无论成功与否都会写入 ``Store.audit(action="push")``。
"""

from __future__ import annotations

from typing import Literal

from ..connectors.dingtalk import DingTalkClient, DingTalkError
from ..delivery.digest import to_markdown
from ..delivery.sender import DeliveryEnvelope, SendReceipt
from ..store import Store

ChannelKind = Literal["oto", "work_notification", "webhook"]


class DingTalkSender:
    """实现 ``campus_agent.delivery.sender.Sender`` 协议的钉钉发送器。"""

    def __init__(
        self,
        client: DingTalkClient,
        *,
        store: Store | None = None,
        channel: ChannelKind = "oto",
        default_user_ids: list[str] | None = None,
        webhook_url: str | None = None,
    ) -> None:
        self.client = client
        self.store = store
        self.channel: ChannelKind = channel
        self.default_user_ids = list(default_user_ids or [])
        self.webhook_url = webhook_url

    def _resolve_recipients(self, envelope: DeliveryEnvelope) -> list[str]:
        if envelope.audience_account_ids:
            return [str(u) for u in envelope.audience_account_ids if str(u).strip()]
        return [str(u) for u in self.default_user_ids if str(u).strip()]

    async def send(self, envelope: DeliveryEnvelope) -> SendReceipt:
        markdown_text = to_markdown(envelope)
        title = envelope.title or "校园事务提醒"
        target_id = str(
            envelope.meta.get("item_id")
            or envelope.meta.get("digest")
            or envelope.card_type
        )

        try:
            if self.channel == "oto":
                users = self._resolve_recipients(envelope)
                if not users:
                    return self._finish(
                        target_id,
                        envelope,
                        SendReceipt(ok=False, error="缺少接收人 userId（请在配置或 envelope.audience_account_ids 中指定）"),
                    )
                resp = await self.client.send_robot_single_chat(
                    users,
                    title=title,
                    markdown_text=markdown_text,
                )
                msg_id = str(resp.get("processQueryKey") or resp.get("messageId") or "oto-ok")
                return self._finish(target_id, envelope, SendReceipt(ok=True, message_id=msg_id))

            if self.channel == "work_notification":
                users = self._resolve_recipients(envelope)
                if not users:
                    return self._finish(
                        target_id,
                        envelope,
                        SendReceipt(ok=False, error="工作通知缺少接收人 userId"),
                    )
                resp = await self.client.send_work_notification(
                    users,
                    {"msgtype": "markdown", "markdown": {"title": title, "text": markdown_text}},
                )
                msg_id = str(resp.get("task_id") or "work-ok")
                return self._finish(target_id, envelope, SendReceipt(ok=True, message_id=msg_id))

            if self.channel == "webhook":
                if not self.webhook_url:
                    return self._finish(
                        target_id,
                        envelope,
                        SendReceipt(ok=False, error="webhook 通道缺少 webhook_url"),
                    )
                await self.client.send_robot_webhook(
                    self.webhook_url,
                    {"msgtype": "markdown", "markdown": {"title": title, "text": markdown_text}},
                )
                return self._finish(target_id, envelope, SendReceipt(ok=True, message_id="webhook-ok"))

            return self._finish(
                target_id,
                envelope,
                SendReceipt(ok=False, error=f"不支持的发送通道：{self.channel}"),
            )
        except (DingTalkError, ValueError) as exc:
            return self._finish(target_id, envelope, SendReceipt(ok=False, error=str(exc)))

    def _finish(
        self,
        target_id: str,
        envelope: DeliveryEnvelope,
        receipt: SendReceipt,
    ) -> SendReceipt:
        if self.store is not None:
            self.store.audit(
                "push",
                "delivery",
                target_id=target_id,
                detail={
                    "channel": self.channel,
                    "card_type": envelope.card_type,
                    "title": envelope.title,
                    "ok": receipt.ok,
                    "message_id": receipt.message_id,
                    "error": receipt.error,
                    "recipients": self._resolve_recipients(envelope),
                },
            )
        return receipt


__all__ = ["ChannelKind", "DingTalkSender"]
