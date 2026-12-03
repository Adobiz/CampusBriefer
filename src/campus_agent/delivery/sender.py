"""触达层发送契约。

本模块只定义"信封"与"发送器"，不 import 任何平台 SDK。

- ``DeliveryEnvelope`` 是卡片渲染与简报的**唯一出口**：渲染层只产出它，
  发送层只消费它。这样换通道（钉钉工作通知 / 群机器人 / 站内通知 / 邮件）
  不需要改渲染逻辑。
- ``Sender`` 是协议；``NoopSender`` / ``LoggingSender`` 是本地演练实现。
- **不要**在这里 import ``connectors.dingtalk``：采集线（connectors）与
  触达线（delivery）保持单向依赖，delivery 不依赖 connectors。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field

if TYPE_CHECKING:  # 只用于类型标注，运行时不 import store
    from ..store import Store


class Action(BaseModel):
    """卡片按钮。``url`` 为空字符串表示"无链接"，不要伪造。"""

    title: str
    url: str = ""


class DeliveryEnvelope(BaseModel):
    """一次触达的完整内容。渠道无关。"""

    title: str
    subtitle: str = ""
    lines: list[str] = Field(default_factory=list)
    actions: list[Action] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    card_type: str = "transaction"  # transaction / notice / digest / conflict
    audience_account_ids: list[str] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


class SendReceipt(BaseModel):
    ok: bool
    message_id: str | None = None
    error: str | None = None


@runtime_checkable
class Sender(Protocol):
    async def send(self, envelope: DeliveryEnvelope) -> SendReceipt:  # pragma: no cover
        ...


class NoopSender:
    """只记录、不发送。测试和本地演练用。"""

    def __init__(self, prefix: str = "noop") -> None:
        self.prefix = prefix
        self.sent: list[DeliveryEnvelope] = []
        self.receipts: list[SendReceipt] = []

    async def send(self, envelope: DeliveryEnvelope) -> SendReceipt:
        self.sent.append(envelope)
        receipt = SendReceipt(ok=True, message_id=f"{self.prefix}-{len(self.sent)}")
        self.receipts.append(receipt)
        return receipt


class LoggingSender:
    """写一条 ``store.audit(action="push")``，不调用任何外部接口。

    真正的钉钉发送器由独立 lane 实现；本类保证"发送过什么"可审计。
    """

    def __init__(self, store: "Store", actor_account_id: str | None = None) -> None:
        self.store = store
        self.actor_account_id = actor_account_id

    async def send(self, envelope: DeliveryEnvelope) -> SendReceipt:
        target_id = (
            envelope.meta.get("item_id")
            or envelope.meta.get("digest")
            or envelope.card_type
        )
        detail = {
            "title": envelope.title,
            "subtitle": envelope.subtitle,
            "card_type": envelope.card_type,
            "tags": list(envelope.tags),
            "line_count": len(envelope.lines),
            "urls": [a.url for a in envelope.actions if a.url],
            "audience_account_ids": list(envelope.audience_account_ids),
        }
        try:
            audit_id = self.store.audit(
                "push",
                "delivery",
                target_id=str(target_id),
                actor_account_id=self.actor_account_id,
                detail=detail,
            )
        except Exception as exc:  # 审计失败不能假装发送成功
            return SendReceipt(ok=False, error=f"audit failed: {exc}")
        return SendReceipt(ok=True, message_id=f"audit-{audit_id}")
