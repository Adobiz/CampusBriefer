"""云端与本地统一的 LLM 模型网关（基于 httpx，零重型 SDK 依赖）。

支持的协议（``ProviderKind``）：
- ``openai``    ：OpenAI / DeepSeek / 通义千问 / SiliconFlow / OneAPI / vLLM / LM Studio
- ``anthropic`` ：Anthropic Messages API
- ``gemini``    ：Google Gemini generateContent REST API
- ``ollama``    ：本地 Ollama ``/api/chat``（无需 API Key，支持原生 JSON 与视觉输入）
- ``mock``      ：离线测试与演练注入器

安全约定：
- API Key 仅通过环境变量名或运行时注入，绝不写入日志或异常消息；
- 结构化 JSON 输出统一走 Pydantic v2 校验，非法时自动修复重试一次。
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, TypeVar

import httpx
from pydantic import BaseModel, Field, ValidationError

TModel = TypeVar("TModel", bound=BaseModel)

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


class LLMError(RuntimeError):
    """模型调用或结构化输出解析失败。"""


class ProviderKind(str, Enum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"
    OLLAMA = "ollama"
    MOCK = "mock"


class ImageInput(BaseModel):
    """多模态图片输入（截图补盲用）。"""

    mime_type: str = "image/png"
    data_b64: str

    @classmethod
    def from_file(cls, path: str | Path, mime_type: str | None = None) -> "ImageInput":
        p = Path(path)
        raw = p.read_bytes()
        inferred = mime_type
        if not inferred:
            ext = p.suffix.lower()
            inferred = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".gif": "image/gif",
            }.get(ext, "image/png")
        return cls(mime_type=inferred, data_b64=base64.b64encode(raw).decode("ascii"))


class LLMMessage(BaseModel):
    """单条对话消息，支持纯文本与多模态图片。"""

    role: str  # system | user | assistant
    content: str
    images: list[ImageInput] = Field(default_factory=list)


class ModelEndpoint(BaseModel):
    """单个模型端点配置（云端或本地均可）。"""

    name: str
    provider: ProviderKind
    model: str
    base_url: str = ""
    api_key_env: str | None = None
    api_key: str | None = None  # 仅推荐测试注入；生产走 api_key_env
    is_local: bool = False
    supports_vision: bool = False
    timeout_seconds: float = 45.0
    temperature: float = 0.1
    max_tokens: int = 2048
    extra_headers: dict[str, str] = Field(default_factory=dict)

    def resolve_api_key(self) -> str | None:
        if self.api_key:
            return self.api_key
        if self.api_key_env:
            val = os.environ.get(self.api_key_env)
            return val.strip() if val else None
        return None

    def default_base_url(self) -> str:
        if self.base_url:
            return self.base_url.rstrip("/")
        defaults = {
            ProviderKind.OPENAI: "https://api.openai.com/v1",
            ProviderKind.ANTHROPIC: "https://api.anthropic.com",
            ProviderKind.GEMINI: "https://generativelanguage.googleapis.com/v1beta",
            ProviderKind.OLLAMA: "http://127.0.0.1:11434",
            ProviderKind.MOCK: "mock://local",
        }
        return defaults[self.provider]


@dataclass
class LLMResponse:
    """一次模型调用的标准化返回。"""

    text: str
    endpoint_name: str
    model: str
    is_local: bool
    latency_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    raw: dict[str, Any] = field(default_factory=dict)


def extract_json_object(text: str) -> Any:
    """从模型自由回复中稳健提取 JSON 对象/数组。"""
    cleaned = text.strip()
    if not cleaned:
        raise LLMError("模型返回为空，无法解析 JSON")

    # 1) 直接解析
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # 2) 提取 ```json ... ``` 代码块
    m = _CODE_FENCE_RE.search(cleaned)
    if m:
        try:
            return json.loads(m.group(1).strip())
        except json.JSONDecodeError:
            pass

    # 3) 截取首尾花括号/方括号
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start = cleaned.find(open_ch)
        end = cleaned.rfind(close_ch)
        if start != -1 and end > start:
            try:
                return json.loads(cleaned[start : end + 1])
            except json.JSONDecodeError:
                continue

    raise LLMError("无法从模型回复中提取合法 JSON")


class ModelGateway:
    """统一执行 HTTP / 本地 Ollama / Mock 模型调用。"""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        mock_handler: Callable[[ModelEndpoint, list[LLMMessage], bool], str] | None = None,
    ) -> None:
        self._external_client = http_client
        self._mock_handler = mock_handler

    async def complete(
        self,
        endpoint: ModelEndpoint,
        messages: list[LLMMessage],
        *,
        json_mode: bool = False,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        t0 = time.perf_counter()
        temp = endpoint.temperature if temperature is None else temperature
        limit = endpoint.max_tokens if max_tokens is None else max_tokens

        if endpoint.provider == ProviderKind.MOCK:
            if self._mock_handler is None:
                raise LLMError(f"端点 {endpoint.name} 为 mock 但未注册 mock_handler")
            text = self._mock_handler(endpoint, messages, json_mode)
            return LLMResponse(
                text=text,
                endpoint_name=endpoint.name,
                model=endpoint.model,
                is_local=endpoint.is_local,
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            )

        if self._external_client is not None:
            resp = await self._dispatch(
                self._external_client, endpoint, messages, json_mode=json_mode, temperature=temp, max_tokens=limit
            )
        else:
            async with httpx.AsyncClient(timeout=endpoint.timeout_seconds) as client:
                resp = await self._dispatch(
                    client, endpoint, messages, json_mode=json_mode, temperature=temp, max_tokens=limit
                )

        resp.latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        return resp

    async def complete_json(
        self,
        endpoint: ModelEndpoint,
        messages: list[LLMMessage],
        schema_model: type[TModel],
        *,
        retries: int = 1,
        temperature: float | None = None,
    ) -> tuple[TModel, LLMResponse]:
        """调用模型并严格校验为指定 Pydantic 模型，格式非法时自动修一次重试。"""
        convo = list(messages)
        last_err: Exception | None = None

        for attempt in range(retries + 1):
            resp = await self.complete(
                endpoint,
                convo,
                json_mode=True,
                temperature=temperature,
            )
            try:
                parsed = extract_json_object(resp.text)
                validated = schema_model.model_validate(parsed)
                return validated, resp
            except (LLMError, ValidationError, TypeError) as exc:
                last_err = exc
                if attempt >= retries:
                    break
                convo.append(LLMMessage(role="assistant", content=resp.text))
                convo.append(
                    LLMMessage(
                        role="user",
                        content=(
                            f"上一次输出未通过 JSON Schema 校验：{exc}。"
                            "请只输出严格合法的 JSON 对象，不要包含任何解释性文字或 Markdown 标记。"
                        ),
                    )
                )

        raise LLMError(f"结构化 JSON 校验失败（endpoint={endpoint.name}）：{last_err}")

    # ------------------------------------------------------------ 协议分发

    async def _dispatch(
        self,
        client: httpx.AsyncClient,
        endpoint: ModelEndpoint,
        messages: list[LLMMessage],
        *,
        json_mode: bool,
        temperature: float,
        max_tokens: int,
    ) -> LLMResponse:
        try:
            if endpoint.provider == ProviderKind.OPENAI:
                return await self._call_openai(client, endpoint, messages, json_mode, temperature, max_tokens)
            if endpoint.provider == ProviderKind.OLLAMA:
                return await self._call_ollama(client, endpoint, messages, json_mode, temperature, max_tokens)
            if endpoint.provider == ProviderKind.ANTHROPIC:
                return await self._call_anthropic(client, endpoint, messages, temperature, max_tokens)
            if endpoint.provider == ProviderKind.GEMINI:
                return await self._call_gemini(client, endpoint, messages, json_mode, temperature, max_tokens)
            raise LLMError(f"不支持的 provider：{endpoint.provider}")
        except LLMError:
            raise
        except httpx.TimeoutException as exc:
            raise LLMError(f"模型请求超时（endpoint={endpoint.name}, timeout={endpoint.timeout_seconds}s）") from exc
        except httpx.HTTPError as exc:
            # 绝不原样透传可能包含 query key 的 URL
            raise LLMError(f"模型网络调用失败（endpoint={endpoint.name}, type={type(exc).__name__}）") from None

    async def _call_openai(
        self,
        client: httpx.AsyncClient,
        endpoint: ModelEndpoint,
        messages: list[LLMMessage],
        json_mode: bool,
        temperature: float,
        max_tokens: int,
    ) -> LLMResponse:
        url = f"{endpoint.default_base_url()}/chat/completions"
        headers = {"Content-Type": "application/json", **endpoint.extra_headers}
        api_key = endpoint.resolve_api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        elif not endpoint.is_local:
            raise LLMError(f"云端端点 {endpoint.name} 缺少 API Key（env={endpoint.api_key_env}）")

        payload_msgs: list[dict[str, Any]] = []
        for m in messages:
            if m.images:
                parts: list[dict[str, Any]] = [{"type": "text", "text": m.content}]
                for img in m.images:
                    parts.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{img.mime_type};base64,{img.data_b64}"},
                        }
                    )
                payload_msgs.append({"role": m.role, "content": parts})
            else:
                payload_msgs.append({"role": m.role, "content": m.content})

        body: dict[str, Any] = {
            "model": endpoint.model,
            "messages": payload_msgs,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}

        r = await client.post(url, headers=headers, json=body)
        if r.status_code >= 400:
            raise LLMError(f"OpenAI 协议返回 HTTP {r.status_code}（endpoint={endpoint.name}）")
        data = r.json()
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"OpenAI 响应结构异常（endpoint={endpoint.name}）") from exc

        usage = data.get("usage") or {}
        return LLMResponse(
            text=text or "",
            endpoint_name=endpoint.name,
            model=str(data.get("model") or endpoint.model),
            is_local=endpoint.is_local,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            raw=data,
        )

    async def _call_ollama(
        self,
        client: httpx.AsyncClient,
        endpoint: ModelEndpoint,
        messages: list[LLMMessage],
        json_mode: bool,
        temperature: float,
        max_tokens: int,
    ) -> LLMResponse:
        url = f"{endpoint.default_base_url()}/api/chat"
        payload_msgs: list[dict[str, Any]] = []
        for m in messages:
            entry: dict[str, Any] = {"role": m.role, "content": m.content}
            if m.images:
                entry["images"] = [img.data_b64 for img in m.images]
            payload_msgs.append(entry)

        body: dict[str, Any] = {
            "model": endpoint.model,
            "messages": payload_msgs,
            "stream": False,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
        if json_mode:
            body["format"] = "json"

        r = await client.post(url, headers=endpoint.extra_headers, json=body)
        if r.status_code >= 400:
            raise LLMError(f"Ollama 返回 HTTP {r.status_code}（endpoint={endpoint.name}）")
        data = r.json()
        text = ((data.get("message") or {}).get("content")) or ""
        return LLMResponse(
            text=text,
            endpoint_name=endpoint.name,
            model=str(data.get("model") or endpoint.model),
            is_local=True,
            prompt_tokens=int(data.get("prompt_eval_count") or 0),
            completion_tokens=int(data.get("eval_count") or 0),
            raw=data,
        )

    async def _call_anthropic(
        self,
        client: httpx.AsyncClient,
        endpoint: ModelEndpoint,
        messages: list[LLMMessage],
        temperature: float,
        max_tokens: int,
    ) -> LLMResponse:
        url = f"{endpoint.default_base_url()}/v1/messages"
        api_key = endpoint.resolve_api_key()
        if not api_key:
            raise LLMError(f"Anthropic 端点 {endpoint.name} 缺少 API Key（env={endpoint.api_key_env}）")

        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            **endpoint.extra_headers,
        }
        system_parts: list[str] = []
        conv: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "system":
                system_parts.append(m.content)
                continue
            if m.images:
                blocks: list[dict[str, Any]] = []
                for img in m.images:
                    blocks.append(
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": img.mime_type,
                                "data": img.data_b64,
                            },
                        }
                    )
                blocks.append({"type": "text", "text": m.content})
                conv.append({"role": m.role, "content": blocks})
            else:
                conv.append({"role": m.role, "content": m.content})

        body: dict[str, Any] = {
            "model": endpoint.model,
            "messages": conv,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if system_parts:
            body["system"] = "\n\n".join(system_parts)

        r = await client.post(url, headers=headers, json=body)
        if r.status_code >= 400:
            raise LLMError(f"Anthropic 返回 HTTP {r.status_code}（endpoint={endpoint.name}）")
        data = r.json()
        blocks = data.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        usage = data.get("usage") or {}
        return LLMResponse(
            text=text,
            endpoint_name=endpoint.name,
            model=str(data.get("model") or endpoint.model),
            is_local=endpoint.is_local,
            prompt_tokens=int(usage.get("input_tokens") or 0),
            completion_tokens=int(usage.get("output_tokens") or 0),
            raw=data,
        )

    async def _call_gemini(
        self,
        client: httpx.AsyncClient,
        endpoint: ModelEndpoint,
        messages: list[LLMMessage],
        json_mode: bool,
        temperature: float,
        max_tokens: int,
    ) -> LLMResponse:
        api_key = endpoint.resolve_api_key()
        if not api_key:
            raise LLMError(f"Gemini 端点 {endpoint.name} 缺少 API Key（env={endpoint.api_key_env}）")

        url = f"{endpoint.default_base_url()}/models/{endpoint.model}:generateContent"
        headers = {
            "x-goog-api-key": api_key,
            "content-type": "application/json",
            **endpoint.extra_headers,
        }
        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "system":
                system_parts.append(m.content)
                continue
            parts: list[dict[str, Any]] = [{"text": m.content}]
            for img in m.images:
                parts.append({"inline_data": {"mime_type": img.mime_type, "data": img.data_b64}})
            role = "model" if m.role == "assistant" else "user"
            contents.append({"role": role, "parts": parts})

        gen_cfg: dict[str, Any] = {"temperature": temperature, "maxOutputTokens": max_tokens}
        if json_mode:
            gen_cfg["responseMimeType"] = "application/json"

        body: dict[str, Any] = {"contents": contents, "generationConfig": gen_cfg}
        if system_parts:
            body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}

        r = await client.post(url, headers=headers, json=body)
        if r.status_code >= 400:
            raise LLMError(f"Gemini 返回 HTTP {r.status_code}（endpoint={endpoint.name}）")
        data = r.json()
        try:
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"Gemini 响应结构异常（endpoint={endpoint.name}）") from exc
        usage = data.get("usageMetadata") or {}
        return LLMResponse(
            text=text,
            endpoint_name=endpoint.name,
            model=endpoint.model,
            is_local=endpoint.is_local,
            prompt_tokens=int(usage.get("promptTokenCount") or 0),
            completion_tokens=int(usage.get("candidatesTokenCount") or 0),
            raw=data,
        )


__all__ = [
    "ImageInput",
    "LLMError",
    "LLMMessage",
    "LLMResponse",
    "ModelEndpoint",
    "ModelGateway",
    "ProviderKind",
    "extract_json_object",
]
