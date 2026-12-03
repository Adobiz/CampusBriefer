#!/usr/bin/env python3
"""钉钉连接器测试（无需 pytest、无真实网络）。

运行::

    cd /Users/wxc/campus-agent
    PYTHONPATH=src python3 tests/test_dingtalk.py

测试用 ``httpx.MockTransport`` 拦截所有请求；函数名 ``test_*``，普通 ``assert``，
因此 ``python3 -m pytest tests/test_dingtalk.py`` 也能收集（同步测试函数）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import sys
import traceback
import urllib.parse
from pathlib import Path
from typing import Any, Callable

import httpx

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from campus_agent.connectors.dingtalk import (  # noqa: E402
    AccessTokenCache,
    DingTalkClient,
    DingTalkConfig,
    DingTalkConnector,
    DingTalkError,
)
from campus_agent.models import Platform, SourceTier  # noqa: E402

SENTINEL = "SECRET_SENTINEL"


def make_config(**overrides: Any) -> DingTalkConfig:
    values: dict[str, Any] = {
        "app_key": "test-app-key",
        "app_secret": "test-app-secret",
        "agent_id": 123456,
        "max_retries": 1,
        "retry_base_delay": 0.0,
        "todo_source_id_prefix": "campus-agent",
    }
    values.update(overrides)
    return DingTalkConfig(**values)


def ok(data: dict[str, Any] | None = None) -> httpx.Response:
    return httpx.Response(200, json=data or {"errcode": 0, "errmsg": "ok"})


def token_response(token: str = "test-token") -> httpx.Response:
    return httpx.Response(200, json={"accessToken": token, "expireIn": 7200})


def make_client(
    handler: Callable[[httpx.Request], httpx.Response],
    config: DingTalkConfig,
    *,
    time_fn: Callable[[], float] | None = None,
) -> tuple[DingTalkClient, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    kwargs: dict[str, Any] = {"http_client": http}
    if time_fn is not None:
        kwargs["time_fn"] = time_fn
    return DingTalkClient(config, **kwargs), http


# ---------------------------------------------------------------- 1. token 缓存


async def _token_only_once() -> None:
    token_calls = 0
    business_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls, business_calls
        if request.url.path == "/v1.0/oauth2/accessToken":
            token_calls += 1
            return token_response()
        if request.url.path == "/topapi/message/corpconversation/asyncsend_v2":
            business_calls += 1
            return ok({"errcode": 0, "errmsg": "ok", "task_id": business_calls})
        return httpx.Response(404)

    client, http = make_client(handler, make_config())
    async with http:
        for _ in range(3):
            await client.send_work_notification(["u1"], {"msgtype": "text", "text": {"content": "x"}})
        assert token_calls == 1, f"token 应只取一次，实际 {token_calls}"
        assert business_calls == 3

        client.token_cache.expire()  # 模拟 TTL 到期
        await client.send_work_notification(["u1"], {"msgtype": "text", "text": {"content": "x"}})
        assert token_calls == 2, f"过期后应重新取 token，实际 {token_calls}"
        assert business_calls == 4
        print(f"      token_calls={token_calls} business_calls={business_calls}")


def test_token_cache_single_fetch() -> None:
    print("  [1] 3 次业务调用只取 1 次 token；过期后重新取")
    asyncio.run(_token_only_once())


# ---------------------------------------------------------------- 2. 加签算法


async def _webhook_signature() -> None:
    fixed_seconds = 1_700_000_000.0
    fixed_ms = 1_700_000_000_000
    secret = "SECfixed-test-secret"
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = request.content.decode()
        return ok({"errcode": 0, "errmsg": "ok"})

    client, http = make_client(
        handler, make_config(), time_fn=lambda: fixed_seconds
    )
    async with http:
        await client.send_robot_webhook(
            "https://oapi.dingtalk.com/robot/send?access_token=abc",
            {"msgtype": "text", "text": {"content": "hi"}},
            secret=secret,
        )

    # 测试里独立实现同一算法，不用被测代码的函数。
    expected_digest = hmac.new(
        secret.encode("utf-8"),
        f"{fixed_ms}\n{secret}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    expected_sign = base64.b64encode(expected_digest).decode("utf-8")
    expected_sign_url = urllib.parse.quote_plus(expected_sign)

    split = urllib.parse.urlsplit(captured["url"])
    query = urllib.parse.parse_qs(split.query)
    assert query["timestamp"] == [str(fixed_ms)], query
    # parse_qs 会把 %3D 解码回 =，因此与原始 Base64 值比较。
    assert query["sign"] == [expected_sign], (query.get("sign"), expected_sign)

    raw_query = split.query
    raw_sign = next(part.split("=", 1)[1] for part in raw_query.split("&") if part.startswith("sign="))
    assert raw_sign == expected_sign_url, (raw_sign, expected_sign_url)
    for ch in "+/=":
        assert ch not in raw_sign, f"sign 未完全 URL 编码: {raw_sign}"
    assert "%" in raw_sign, f"sign 看起来没有编码: {raw_sign}"
    print(f"      timestamp={fixed_ms} sign={raw_sign}")


def test_webhook_signature() -> None:
    print("  [2] 自定义机器人加签：固定 secret/timestamp 与独立计算值一致")
    asyncio.run(_webhook_signature())


# ---------------------------------------------------------------- 3. 旧版信封


async def _errcode_90002() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.0/oauth2/accessToken":
            return token_response()
        return httpx.Response(200, json={"errcode": 90002, "errmsg": "global flow control"})

    client, http = make_client(handler, make_config(max_retries=0))
    async with http:
        try:
            await client.send_work_notification(["u1"], {"msgtype": "text", "text": {"content": "x"}})
        except DingTalkError as exc:
            assert exc.code == 90002, exc.code
            assert exc.retryable is True, exc.retryable
            print(f"      code={exc.code} retryable={exc.retryable}")
        else:
            raise AssertionError("90002 应抛 DingTalkError")


async def _errcode_40014_refresh() -> None:
    token_calls = 0
    business_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls, business_calls
        if request.url.path == "/v1.0/oauth2/accessToken":
            token_calls += 1
            return token_response(f"token-{token_calls}")
        business_calls += 1
        if business_calls == 1:
            return httpx.Response(200, json={"errcode": 40014, "errmsg": "invalid token"})
        return ok({"errcode": 0, "errmsg": "ok", "task_id": 1})

    client, http = make_client(handler, make_config(max_retries=0))
    async with http:
        result = await client.send_work_notification(
            ["u1"], {"msgtype": "text", "text": {"content": "x"}}
        )
        assert result["errcode"] == 0
        assert token_calls == 2, f"应强制刷新一次 token，实际 {token_calls}"
        assert business_calls == 2
        print(f"      token_calls={token_calls} business_calls={business_calls}")


def test_old_envelope_errors() -> None:
    print("  [3] 旧版信封：90002 retryable；40014 强制刷新并重试成功")
    asyncio.run(_errcode_90002())
    asyncio.run(_errcode_40014_refresh())


# ---------------------------------------------------------------- 4. 待办校验


async def _todo_requires_detail_url() -> None:
    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return ok()

    client, http = make_client(handler, make_config())
    async with http:
        try:
            await client.create_todo("标题", "", ["u1"], "src-1")
        except ValueError as exc:
            assert "detailUrl" in str(exc), exc
            assert http_calls == 0, "缺 detailUrl 不应发请求"
            print(f"      ValueError: {exc}")
        else:
            raise AssertionError("缺 detailUrl 应抛 ValueError")


def test_todo_requires_detail_url() -> None:
    print("  [4] 创建待办缺 detailUrl 直接 ValueError（无 HTTP 请求）")
    asyncio.run(_todo_requires_detail_url())


# ---------------------------------------------------------------- 5. pull


async def _pull_produces_raw_events() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1.0/oauth2/accessToken":
            return token_response()
        if path == "/v1.0/todo/users/U1/org/tasks/query":
            return httpx.Response(
                200,
                json={
                    "nextToken": None,
                    "todoCards": [
                        {
                            "taskId": "todo-1",
                            "subject": "提交实验报告",
                            "dueTime": 1_770_000_000_000,
                            "createdTime": 1_769_000_000_000,
                            "detailUrl": {"appUrl": "https://example.com/todo/1"},
                            "isDone": False,
                        }
                    ],
                },
            )
        if path == "/v1.0/calendar/users/U1/calendars/primary/events":
            return httpx.Response(
                200,
                json={
                    "events": [
                        {
                            "id": "event-1",
                            "summary": "班会",
                            "start": {"dateTime": "2026-03-01T09:00:00+08:00"},
                            "end": {"dateTime": "2026-03-01T10:00:00+08:00"},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    config = make_config(union_id="U1", approval_process_codes=[], announcement_operator_userid=None)
    client, http = make_client(handler, config)
    async with http:
        connector = DingTalkConnector(config, client=client)
        events = await connector.pull(None)

    assert len(events) == 2, f"应产出 2 个 RawEvent，实际 {len(events)}"
    assert {e.event_type for e in events} == {"todo", "schedule"}, [e.event_type for e in events]
    assert {e.external_id for e in events} == {"todo-1", "event-1"}
    for event in events:
        assert event.platform == Platform.DINGTALK
        assert event.source_tier == SourceTier.REALTIME
        assert event.external_id
        assert event.raw_hash
        assert event.payload
    assert any(e.payload.get("subject") == "提交实验报告" for e in events)
    assert any(e.payload.get("summary") == "班会" for e in events)
    print(f"      events={[(e.event_type, e.external_id) for e in events]}")


def test_pull_produces_raw_events() -> None:
    print("  [5] pull：1 条待办 + 1 条日程 → 2 个 RawEvent")
    asyncio.run(_pull_produces_raw_events())


# ---------------------------------------------------------------- 6. 不泄漏密钥


async def _no_secret_leak() -> None:
    records: list[str] = []

    class Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    logger = logging.getLogger("campus_agent.connectors.dingtalk")
    http_logger = logging.getLogger("httpx")
    core_logger = logging.getLogger("httpcore")
    collector = Collector()
    old_level = logger.level
    old_http_level = http_logger.level
    old_core_level = core_logger.level
    logger.addHandler(collector)
    http_logger.addHandler(collector)
    core_logger.addHandler(collector)
    logger.setLevel(logging.DEBUG)
    http_logger.setLevel(logging.DEBUG)
    core_logger.setLevel(logging.DEBUG)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1.0/oauth2/accessToken":
            return httpx.Response(200, json={"accessToken": SENTINEL, "expireIn": 7200})
        if path == "/topapi/message/corpconversation/asyncsend_v2":
            return ok({"errcode": 0, "errmsg": "ok", "task_id": 1})
        if path == "/robot/send":
            return ok({"errcode": 0, "errmsg": "ok"})
        if path == "/v1.0/todo/users/U1/tasks":
            return httpx.Response(200, json={"id": "todo-created"})
        if path == "/v1.0/todo/users/U1/org/tasks/query":
            return httpx.Response(200, json={"nextToken": None, "todoCards": []})
        if path == "/v1.0/calendar/users/U1/calendars/primary/events":
            return httpx.Response(200, json={"events": []})
        if path == "/topapi/fail":
            return httpx.Response(200, json={"errcode": 90002, "errmsg": "flow control"})
        return httpx.Response(404)

    config = make_config(
        app_secret=SENTINEL,
        robot_secret=SENTINEL,
        robot_code="robot-code",
        union_id="U1",
        max_retries=0,
    )
    client, http = make_client(handler, config)
    errors: list[str] = []
    try:
        async with http:
            await client.send_work_notification(
                ["u1"], {"msgtype": "text", "text": {"content": "x"}}
            )
            await client.send_robot_webhook(
                "https://oapi.dingtalk.com/robot/send?access_token=hook-token",
                {"msgtype": "text", "text": {"content": "x"}},
                secret=SENTINEL,
            )
            await client.send_robot_to_conversation(
                "cid-1", {"msgtype": "text", "text": {"content": "x"}}
            )
            await client.create_todo("待办", "https://example.com/t", ["u1"], "src-1")
            connector = DingTalkConnector(config, client=client)
            await connector.pull(None)
            try:
                await client._post_old("/topapi/fail", {})
            except DingTalkError as exc:
                errors.append(str(exc))
            else:
                raise AssertionError("/topapi/fail 应抛错")
    finally:
        logger.removeHandler(collector)
        http_logger.removeHandler(collector)
        core_logger.removeHandler(collector)
        logger.setLevel(old_level)
        http_logger.setLevel(old_http_level)
        core_logger.setLevel(old_core_level)

    logs = "\n".join(records)
    assert SENTINEL not in logs, f"日志泄漏 sentinel: {logs}"
    for err in errors:
        assert SENTINEL not in err, f"异常泄漏 sentinel: {err}"
    print(f"      log_records={len(records)} caught_errors={len(errors)} sentinel 未出现")


def test_no_secret_leak() -> None:
    print("  [6] app_secret/token 哨兵值不出现在日志与异常中")
    asyncio.run(_no_secret_leak())


# ---------------------------------------------------------------- 入口

TESTS = [
    ("token_cache_single_fetch", test_token_cache_single_fetch),
    ("webhook_signature", test_webhook_signature),
    ("old_envelope_errors", test_old_envelope_errors),
    ("todo_requires_detail_url", test_todo_requires_detail_url),
    ("pull_produces_raw_events", test_pull_produces_raw_events),
    ("no_secret_leak", test_no_secret_leak),
]


def main() -> int:
    failures = 0
    for name, fn in TESTS:
        print(f"=== {name}")
        try:
            fn()
        except Exception:
            failures += 1
            print(f"FAIL {name}")
            traceback.print_exc()
        else:
            print(f"PASS {name}\n")

    total = len(TESTS)
    print(f"结果: {total - failures}/{total} 通过")
    if failures:
        print(f"失败 {failures} 项")
        return 1
    print("全部通过 (exit 0)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
