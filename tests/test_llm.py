"""测试 llm/ 模块：PII 脱敏、四协议 ModelGateway、隐私分级 ModelRouter 与配置加载。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel

from campus_agent.config import AppConfig
from campus_agent.llm import (
    ImageInput,
    LLMError,
    LLMMessage,
    ModelEndpoint,
    ModelGateway,
    ModelRouter,
    PIIRedactor,
    PrivacyRouteError,
    ProviderKind,
    RouterPolicy,
    TaskType,
)
from campus_agent.models import DataClass


class _TinyOutput(BaseModel):
    title: str
    contact: str = ""


def test_pii_redactor_roundtrip():
    redactor = PIIRedactor()
    raw = (
        "联系人张三，手机 13812345678，备用邮箱 zhangsan@uni.edu.cn，"
        "学号：2023001122，身份证 11010519990101123X，再次联系 13812345678。"
    )
    res = redactor.redact(raw)

    assert res.has_redactions
    assert "13812345678" not in res.redacted_text
    assert "zhangsan@uni.edu.cn" not in res.redacted_text
    assert "2023001122" not in res.redacted_text
    assert "11010519990101123X" not in res.redacted_text
    # 重复手机号复用同一个占位符
    assert res.redacted_text.count("[PHONE_1]") == 2
    assert res.restore(res.redacted_text) == raw


def test_gateway_four_protocols_with_mock_transport():
    captured_requests: list[tuple[str, dict, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append((str(request.url), dict(request.headers), body))
        url = str(request.url)
        if "/chat/completions" in url:
            return httpx.Response(
                200,
                json={
                    "model": "gpt-test",
                    "choices": [{"message": {"content": '{"title":"openai ok"}'}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )
        if "/api/chat" in url:
            return httpx.Response(
                200,
                json={
                    "model": "qwen2.5:14b",
                    "message": {"role": "assistant", "content": '{"title":"ollama ok"}'},
                    "prompt_eval_count": 12,
                    "eval_count": 6,
                },
            )
        if "/v1/messages" in url:
            return httpx.Response(
                200,
                json={
                    "model": "claude-test",
                    "content": [{"type": "text", "text": '{"title":"anthropic ok"}'}],
                    "usage": {"input_tokens": 9, "output_tokens": 4},
                },
            )
        if ":generateContent" in url:
            return httpx.Response(
                200,
                json={
                    "candidates": [{"content": {"parts": [{"text": '{"title":"gemini ok"}'}]}}],
                    "usageMetadata": {"promptTokenCount": 8, "candidatesTokenCount": 3},
                },
            )
        return httpx.Response(404)

    async def _run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            gw = ModelGateway(http_client=client)
            img = ImageInput(mime_type="image/png", data_b64="aGVsbG8=")
            msgs = [
                LLMMessage(role="system", content="sys"),
                LLMMessage(role="user", content="hello", images=[img]),
            ]

            endpoints = [
                ModelEndpoint(
                    name="oa", provider=ProviderKind.OPENAI, model="gpt-test", api_key="k1", supports_vision=True
                ),
                ModelEndpoint(
                    name="ol", provider=ProviderKind.OLLAMA, model="qwen2.5:14b", is_local=True, supports_vision=True
                ),
                ModelEndpoint(
                    name="an", provider=ProviderKind.ANTHROPIC, model="claude-test", api_key="k2", supports_vision=True
                ),
                ModelEndpoint(
                    name="gm", provider=ProviderKind.GEMINI, model="gemini-test", api_key="k3", supports_vision=True
                ),
            ]
            titles = []
            for ep in endpoints:
                out, resp = await gw.complete_json(ep, msgs, _TinyOutput)
                titles.append(out.title)
                assert resp.endpoint_name == ep.name
            return titles

    titles = asyncio.run(_run())
    assert titles == ["openai ok", "ollama ok", "anthropic ok", "gemini ok"]
    assert len(captured_requests) == 4
    # 验证 Ollama 请求含 images 数组且不带云端 Authorization
    ollama_url, ollama_headers, ollama_body = captured_requests[1]
    assert ollama_url.endswith("/api/chat")
    assert "authorization" not in {k.lower() for k in ollama_headers}
    assert ollama_body["format"] == "json"
    assert ollama_body["messages"][1]["images"] == ["aGVsbG8="]


def test_gateway_complete_json_repairs_once():
    calls = 0

    def mock_handler(ep, msgs, json_mode):
        nonlocal calls
        calls += 1
        if calls == 1:
            return "不是合法 JSON"
        return '```json\n{"title": "修复成功"}\n```'

    gw = ModelGateway(mock_handler=mock_handler)
    ep = ModelEndpoint(name="m", provider=ProviderKind.MOCK, model="mock", is_local=True)
    out, _ = asyncio.run(gw.complete_json(ep, [LLMMessage(role="user", content="hi")], _TinyOutput, retries=1))
    assert out.title == "修复成功"
    assert calls == 2


def test_router_privacy_forces_local_and_blocks_cloud_only():
    seen: list[tuple[str, str]] = []

    def mock_handler(ep, msgs, json_mode):
        seen.append((ep.name, msgs[-1].content))
        # 原样回传占位符以检验云端还原
        return json.dumps({"title": "ok", "contact": msgs[-1].content}, ensure_ascii=False)

    cloud_ep = ModelEndpoint(name="cloud", provider=ProviderKind.MOCK, model="c", is_local=False)
    local_ep = ModelEndpoint(name="local", provider=ProviderKind.MOCK, model="l", is_local=True)

    gw = ModelGateway(mock_handler=mock_handler)
    router = ModelRouter([cloud_ep, local_ep], gateway=gw, policy=RouterPolicy(prefer_local=False))

    # 1) INTERNAL 走云端，且自动脱敏并在输出还原
    out, resp, sel = asyncio.run(
        router.complete_json(
            [LLMMessage(role="user", content="请联系 13900001111")],
            _TinyOutput,
            task=TaskType.EXTRACT,
            data_class=DataClass.INTERNAL,
        )
    )
    assert sel.endpoint.name == "cloud"
    assert sel.redact_pii is True
    assert "13900001111" not in seen[0][1]  # 发往云端的文本已脱敏
    assert "13900001111" in out.contact     # 返回业务层的字段已还原

    # 2) SENSITIVE 强制走本地且不脱敏
    out2, resp2, sel2 = asyncio.run(
        router.complete_json(
            [LLMMessage(role="user", content="成绩单 13900001111")],
            _TinyOutput,
            task=TaskType.EXTRACT,
            data_class=DataClass.SENSITIVE,
        )
    )
    assert sel2.endpoint.name == "local"
    assert sel2.redact_pii is False
    assert "13900001111" in seen[1][1]

    # 3) 仅配置云端时，SENSITIVE 必须硬拒绝，绝不外发
    cloud_only = ModelRouter([cloud_ep], gateway=gw)
    with pytest.raises(PrivacyRouteError):
        asyncio.run(
            cloud_only.complete_json(
                [LLMMessage(role="user", content="期末成绩")],
                _TinyOutput,
                task=TaskType.EXTRACT,
                data_class=DataClass.SENSITIVE,
            )
        )


def test_router_fallback_from_failing_cloud_to_local():
    def mock_handler(ep, msgs, json_mode):
        if ep.name == "cloud":
            raise LLMError("cloud down")
        return '{"title": "local saved the day"}'

    cloud_ep = ModelEndpoint(name="cloud", provider=ProviderKind.MOCK, model="c", is_local=False)
    local_ep = ModelEndpoint(name="local", provider=ProviderKind.MOCK, model="l", is_local=True)
    router = ModelRouter([cloud_ep, local_ep], gateway=ModelGateway(mock_handler=mock_handler))

    out, resp, sel = asyncio.run(
        router.complete_json(
            [LLMMessage(role="user", content="hello")],
            _TinyOutput,
            task=TaskType.EXTRACT,
            data_class=DataClass.INTERNAL,
        )
    )
    assert out.title == "local saved the day"
    assert sel.endpoint.name == "local"


def test_app_example_toml_loads_dual_endpoints():
    root = Path(__file__).resolve().parents[1]
    cfg = AppConfig.load(root / "config" / "app.example.toml")
    assert cfg.persona_mode == "hybrid"
    router = cfg.model_router()
    assert "cloud_primary" in router.endpoints
    assert "local_ollama" in router.endpoints
    assert router.endpoints["local_ollama"].is_local is True
    assert router.select(task=TaskType.EXTRACT, data_class=DataClass.SENSITIVE).endpoint.name == "local_ollama"
    assert router.select(task=TaskType.EXTRACT, data_class=DataClass.INTERNAL).endpoint.name == "cloud_primary"
