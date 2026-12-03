"""测试手机钉钉单聊机器人：DingTalkSender、DingTalkBotHandler、Stream 消息解析/图片下载、DigestScheduler 与 CLI simulate。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx

from campus_agent.agents import AssistantPipeline, PersonaMode
from campus_agent.cli import main
from campus_agent.connectors.dingtalk import DingTalkClient, DingTalkConfig
from campus_agent.delivery.sender import DeliveryEnvelope
from campus_agent.llm import ModelEndpoint, ModelGateway, ModelRouter, ProviderKind
from campus_agent.orchestrator import (
    DigestScheduleConfig,
    DigestScheduler,
    DingTalkBotHandler,
    DingTalkSender,
    DingTalkStreamRunner,
    IncomingBotMessage,
    parse_chatbot_payload,
)
from campus_agent.store import Store

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 3, 10, 30, tzinfo=TZ)


def _mock_dingtalk_client(recorded: list[tuple[str, dict]]):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        recorded.append((url, body))

        if "/v1.0/oauth2/accessToken" in url:
            return httpx.Response(200, json={"accessToken": "tok_test_123", "expireIn": 7200})
        if "/v1.0/robot/oToMessages/batchSend" in url:
            return httpx.Response(200, json={"processQueryKey": "pqk_001"})
        if "/v1.0/robot/messageFiles/download" in url:
            return httpx.Response(200, json={"downloadUrl": "https://cdn.dingtalk.test/shot.png"})
        if "cdn.dingtalk.test/shot.png" in url:
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nFAKEPNG", headers={"content-type": "image/png"})
        if "session.webhook.test" in url:
            return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport)
    cfg = DingTalkConfig(
        app_key="ding_app_key",
        app_secret="ding_app_secret",
        robot_code="ding_robot_code",
    )
    return DingTalkClient(cfg, http_client=http_client)


def test_parse_chatbot_payload_text_picture_and_richtext():
    p_text = parse_chatbot_payload(
        {
            "msgtype": "text",
            "text": {"content": "  待办  "},
            "senderStaffId": "staff_001",
            "senderNick": "王小明",
            "conversationType": "1",
            "sessionWebhook": "https://session.webhook.test/cb",
        }
    )
    assert p_text.text == "待办"
    assert p_text.sender_staff_id == "staff_001"
    assert p_text.is_group is False

    p_pic = parse_chatbot_payload(
        {
            "msgtype": "picture",
            "content": {"downloadCode": "dl_img_1"},
            "senderStaffId": "staff_001",
            "conversationType": "1",
        }
    )
    assert p_pic.download_codes == ["dl_img_1"]

    p_rich = parse_chatbot_payload(
        {
            "msgtype": "richText",
            "content": {
                "richText": [
                    {"text": "学习通作业截图如下："},
                    {"downloadCode": "dl_img_2"},
                ]
            },
            "senderStaffId": "staff_002",
            "conversationType": "2",
        }
    )
    assert "学习通作业截图" in p_rich.text
    assert p_rich.download_codes == ["dl_img_2"]
    assert p_rich.is_group is True


def test_dingtalk_sender_oto_push_and_audit():
    recorded: list[tuple[str, dict]] = []
    store = Store(":memory:")

    async def _run():
        async with _mock_dingtalk_client(recorded) as client:
            sender = DingTalkSender(
                client,
                store=store,
                channel="oto",
                default_user_ids=["staff_001"],
            )
            env = DeliveryEnvelope(
                title="今日早报",
                lines=["- 数据结构实验三：明日 23:59 截止"],
                card_type="digest",
                meta={"digest": "morning"},
            )
            receipt = await sender.send(env)
            return receipt

    receipt = asyncio.run(_run())
    assert receipt.ok is True
    assert receipt.message_id == "pqk_001"
    assert any("/v1.0/robot/oToMessages/batchSend" in u for u, _ in recorded)
    assert store.count_audit(action="push") == 1


def test_bot_handler_single_chat_full_conversation_flow():
    store = Store(":memory:")
    pipeline = AssistantPipeline(store, model_router=None, persona=PersonaMode.HYBRID)
    bot = DingTalkBotHandler(store, pipeline, allowed_staff_ids={"staff_me"})

    # 1) 非白名单被拦截
    r_deny = asyncio.run(bot.handle(IncomingBotMessage(sender_staff_id="stranger", text="待办", received_at=NOW)))
    assert r_deny.title == "访问受限"

    # 2) 转发多平台通知 -> 自动拆项入库并记住用户 staffId
    r_cap = asyncio.run(
        bot.handle(
            IncomingBotMessage(
                sender_staff_id="staff_me",
                sender_nick="林同学",
                text=(
                    "1. 学习通《数据结构》实验三 2026-12-04 23:59前提交\n"
                    "2. 钉钉OA审批：项目差旅报销 2026-12-03 18:00前签字"
                ),
                received_at=NOW,
            )
        )
    )
    assert r_cap.intent == "capture"
    assert "新增 **2**" in r_cap.markdown
    assert bot.known_dingtalk_staff_ids() == ["staff_me"]

    # 3) 切换商务模式 + 查看待办
    r_mode = asyncio.run(bot.handle(IncomingBotMessage(sender_staff_id="staff_me", text="切换 商务", received_at=NOW)))
    assert r_mode.intent == "mode"
    assert "商务" in r_mode.markdown

    r_plan = asyncio.run(bot.handle(IncomingBotMessage(sender_staff_id="staff_me", text="待办", received_at=NOW)))
    assert r_plan.intent == "plan"
    assert "今日截止" in r_plan.markdown

    # 4) 自然语言提问
    r_ask = asyncio.run(
        bot.handle(IncomingBotMessage(sender_staff_id="staff_me", text="我这周在学习通还有哪些没交？", received_at=NOW))
    )
    assert r_ask.intent == "ask"
    assert "数据结构" in r_ask.markdown

    # 5) 标记完成 + 查看状态
    items = store.list_items()
    r_done = asyncio.run(
        bot.handle(IncomingBotMessage(sender_staff_id="staff_me", text=f"完成 {items[0].id}", received_at=NOW))
    )
    assert r_done.intent == "done"

    r_health = asyncio.run(bot.handle(IncomingBotMessage(sender_staff_id="staff_me", text="状态", received_at=NOW)))
    assert r_health.intent == "health"
    assert "已完成 1" in r_health.markdown


def test_stream_runner_downloads_image_and_replies_session_webhook():
    recorded: list[tuple[str, dict]] = []
    store = Store(":memory:")

    def mock_vlm(ep, msgs, json_mode):
        if "碎片信息采集器" in msgs[0].content:
            assert msgs[-1].images
            return json.dumps(
                {
                    "items": [
                        {
                            "platform": "xxt",
                            "event_type": "assignment",
                            "title": "离散数学作业五",
                            "body": "学习通截图：离散数学作业五请于 2026-12-06 23:59 前提交。",
                            "course_hint": "离散数学",
                        }
                    ]
                },
                ensure_ascii=False,
            )
        user = msgs[-1].content
        body = user.split("从 0 开始）：\n", 1)[1].split("\n\n输出 JSON 模板", 1)[0]
        sub = "2026-12-06 23:59"
        idx = body.index(sub)
        return json.dumps(
            {
                "kind": "assignment",
                "title": "离散数学作业五",
                "summary_l1": "提交离散数学作业五，12月6日 23:59 截止",
                "summary_l2": body,
                "due_at": "2026-12-06T23:59:00+08:00",
                "due_expr_raw": sub,
                "confidence": 0.94,
                "field_confidence": {"due_at": 0.95},
                "evidence": [{"field": "due_at", "span": f"{idx}:{idx + len(sub)}", "excerpt": sub}],
            },
            ensure_ascii=False,
        )

    ep = ModelEndpoint(name="vlm", provider=ProviderKind.MOCK, model="vlm", is_local=True, supports_vision=True)
    router = ModelRouter([ep], gateway=ModelGateway(mock_handler=mock_vlm))
    pipeline = AssistantPipeline(store, model_router=router, persona=PersonaMode.STUDENT)
    bot = DingTalkBotHandler(store, pipeline)

    async def _run():
        async with _mock_dingtalk_client(recorded) as client:
            runner = DingTalkStreamRunner(client, bot)
            reply = await runner.process_raw_payload(
                {
                    "msgtype": "picture",
                    "content": {"downloadCode": "dl_shot_99"},
                    "senderStaffId": "staff_pic",
                    "senderNick": "张同学",
                    "conversationType": "1",
                    "sessionWebhook": "https://session.webhook.test/reply",
                }
            )
            return reply

    reply = asyncio.run(_run())
    assert reply.intent == "capture"
    assert "离散数学作业五" in reply.markdown
    # 验证确实调用了图片下载与 sessionWebhook 回复
    assert any("/v1.0/robot/messageFiles/download" in u for u, _ in recorded)
    assert any("session.webhook.test/reply" in u for u, _ in recorded)


def test_digest_scheduler_fires_once_per_slot():
    recorded: list[tuple[str, dict]] = []
    store = Store(":memory:")

    async def _run():
        async with _mock_dingtalk_client(recorded) as client:
            sender = DingTalkSender(client, store=store, channel="oto")
            sched = DigestScheduler(
                store,
                sender,
                push_user_ids=["staff_001"],
                config=DigestScheduleConfig(morning_hm="07:30", evening_hm="20:30"),
            )
            t_morning = datetime(2026, 12, 3, 7, 30, tzinfo=TZ)
            first = await sched.tick(now=t_morning)
            second = await sched.tick(now=t_morning)  # 同一分钟幂等不重复发
            return first, second

    first, second = asyncio.run(_run())
    assert first == ["morning"]
    assert second == []
    assert sum(1 for u, _ in recorded if "/v1.0/robot/oToMessages/batchSend" in u) == 1


def test_cli_bot_simulate_command(tmp_path, capsys):
    db = str(tmp_path / "bot_cli.db")
    code = main(
        [
            "--db",
            db,
            "--offline",
            "--json",
            "bot",
            "simulate",
            "--now",
            "2026-12-03T10:30:00+08:00",
            "帮助",
        ]
    )
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["intent"] == "help"
    assert "使用指南" in out["title"]
