"""编排与实时触达层：钉钉单聊机器人 Stream 运行时、真实发送器与定时早晚报调度。"""

from .bot_handler import BotReply, DingTalkBotHandler, IncomingBotMessage
from .dingtalk_sender import ChannelKind, DingTalkSender
from .stream_runner import (
    DigestScheduleConfig,
    DigestScheduler,
    DingTalkStreamRunner,
    ParsedChatbotPayload,
    parse_chatbot_payload,
)

__all__ = [
    "BotReply",
    "ChannelKind",
    "DigestScheduleConfig",
    "DigestScheduler",
    "DingTalkBotHandler",
    "DingTalkSender",
    "DingTalkStreamRunner",
    "IncomingBotMessage",
    "ParsedChatbotPayload",
    "parse_chatbot_payload",
]
