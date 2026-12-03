"""钉钉连接器 —— 采集（待办/审批/日程/公告）+ 触达（工作通知/机器人/待办）。

设计约束
--------
* 新版 API：``https://api.dingtalk.com`` + 请求头 ``x-acs-dingtalk-access-token``。
* 旧版 API：``https://oapi.dingtalk.com`` + query ``access_token=`` + ``errcode`` 信封。
* 未在调研清单里确认的路径/字段，一律集中在本文件顶部的 ``ENDPOINT_*`` /
  ``FIELD_*`` 常量里，并在 ``docs/DINGTALK-INTEGRATION.md`` 的「待核实字段清单」
  逐条列出，便于下一轮人工核对。
* 采集层不做语义判断（作业/公告），只把平台原始字段塞进 ``RawEvent.payload``。

安全
----
app_secret / access_token 绝不进入日志或异常文本。旧版 URL 里带 token，因此所
有错误信息只使用 path，不使用完整 URL；HTTP 库抛出的异常也不原样透传。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import random
import time
import tomllib
import urllib.parse
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ..models import Platform, RawEvent, SourceTier, content_hash, utcnow
from .base import Connector, ConnectorError

logger = logging.getLogger(__name__)

SHANGHAI = timezone(timedelta(hours=8))

# ---------------------------------------------------------------------------
# 接口路径（新/旧版）。带 ``{}`` 的由调用处做 URL 编码后填入。
# ---------------------------------------------------------------------------

ENDPOINT_TOKEN = "/v1.0/oauth2/accessToken"

# 旧版（oapi.dingtalk.com）
ENDPOINT_WORK_NOTIFICATION = "/topapi/message/corpconversation/asyncsend_v2"
ENDPOINT_ROBOT_SEND = "/robot/send"
ENDPOINT_APPROVAL_LIST = "/topapi/processinstance/listids"
ENDPOINT_APPROVAL_GET = "/topapi/processinstance/get"
ENDPOINT_ANNOUNCEMENT_LIST = "/topapi/blackboard/listids"
ENDPOINT_ANNOUNCEMENT_GET = "/topapi/blackboard/get"

# 新版（api.dingtalk.com）
ENDPOINT_TODO_CREATE = "/v1.0/todo/users/{union_id}/tasks"
ENDPOINT_TODO_QUERY = "/v1.0/todo/users/{union_id}/org/tasks/query"
ENDPOINT_CALENDAR_EVENTS = "/v1.0/calendar/users/{union_id}/calendars/{calendar_id}/events"
ENDPOINT_ROBOT_OTO_SEND = "/v1.0/robot/oToMessages/batchSend"
ENDPOINT_ROBOT_FILE_DOWNLOAD = "/v1.0/robot/messageFiles/download"

# ---------------------------------------------------------------------------
# 平台字段名（响应/请求）。这些名字来自官方文档，集中放这里便于核对。
# ---------------------------------------------------------------------------

FIELD_ACCESS_TOKEN = "accessToken"
FIELD_ACCESS_TOKEN_ALT = "access_token"
FIELD_EXPIRE_IN = "expireIn"
FIELD_EXPIRE_IN_ALT = "expiresIn"
FIELD_APP_KEY = "appKey"
FIELD_APP_SECRET = "appSecret"
FIELD_CLIENT_ID = "clientId"
FIELD_CLIENT_SECRET = "clientSecret"
FIELD_ERRCODE = "errcode"
FIELD_ERRMSG = "errmsg"
FIELD_CODE = "code"
FIELD_MESSAGE = "message"

FIELD_TODO_CARDS = "todoCards"
FIELD_TODO_TASK_ID = "taskId"
FIELD_TODO_SUBJECT = "subject"
FIELD_TODO_DUE_TIME = "dueTime"
FIELD_TODO_CREATED_TIME = "createdTime"
FIELD_TODO_MODIFIED_TIME = "modifiedTime"
FIELD_TODO_DETAIL_URL = "detailUrl"
FIELD_TODO_SOURCE_ID = "sourceId"
FIELD_NEXT_TOKEN = "nextToken"
FIELD_IS_DONE = "isDone"

FIELD_APPROVAL_LIST = "result"
FIELD_APPROVAL_IDS = "list"
FIELD_APPROVAL_NEXT_CURSOR = "next_cursor"
FIELD_APPROVAL_INSTANCE = "process_instance"
FIELD_APPROVAL_TITLE = "title"
FIELD_APPROVAL_CREATE_TIME = "create_time"
FIELD_APPROVAL_FINISH_TIME = "finish_time"
FIELD_PROCESS_CODE = "process_code"
FIELD_PROCESS_INSTANCE_ID = "process_instance_id"
FIELD_START_TIME = "start_time"
FIELD_END_TIME = "end_time"
FIELD_SIZE = "size"
FIELD_CURSOR = "cursor"

FIELD_EVENTS = "events"
FIELD_EVENT_ID = "id"
FIELD_EVENT_SUMMARY = "summary"
FIELD_EVENT_START = "start"
FIELD_EVENT_DATETIME = "dateTime"
FIELD_EVENT_DATE = "date"
FIELD_TIME_MIN = "timeMin"
FIELD_TIME_MAX = "timeMax"
FIELD_MAX_RESULTS = "maxResults"

FIELD_ANNOUNCEMENT_RESULT = "result"
FIELD_ANNOUNCEMENT_ID = "id"
FIELD_ANNOUNCEMENT_TITLE = "title"
FIELD_ANNOUNCEMENT_CREATE_TIME = "gmt_create"
FIELD_QUERY_REQUEST = "query_request"
FIELD_OPERATION_USERID = "operation_userid"
FIELD_PAGE = "page"
FIELD_PAGE_SIZE = "page_size"
FIELD_CATEGORY_ID = "category_id"
FIELD_BLACKBOARD_ID = "blackboard_id"

FIELD_AGENT_ID = "agent_id"
FIELD_USERID_LIST = "userid_list"
FIELD_TO_ALL_USER = "to_all_user"
FIELD_MSG = "msg"
FIELD_ROBOT_CODE = "robotCode"
FIELD_OPEN_CONVERSATION_ID = "openConversationId"
FIELD_OPERATOR_ID = "operatorId"
FIELD_CREATOR_ID = "creatorId"
FIELD_EXECUTOR_IDS = "executorIds"
FIELD_APP_URL = "appUrl"
FIELD_PC_URL = "pcUrl"

# 错误分类（任务清单明确给出的码）
RETRYABLE_CODES = {90002, 90019, 20001}
TOKEN_INVALID_CODES = {40001, 40014}

# 官方配额（仅用于文档与常量，不在代码里硬编码限流）
WORK_NOTIFICATION_MAX_USERS = 5000
ROBOT_WEBHOOK_PER_MINUTE = 20
APP_PER_SECOND_PER_API = 40


class DingTalkError(RuntimeError):
    """钉钉调用失败。``retryable`` 决定上层是否值得重试。"""

    def __init__(
        self,
        message: str,
        *,
        code: int | str | None = None,
        retryable: bool = False,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.http_status = http_status


class _DingTalkLogRedactor(logging.Filter):
    """避免 httpx/httpcore 把旧版 URL 里的 access_token 打进日志。"""

    _MARKERS = ("access_token=", "x-acs-dingtalk-access-token", "sign=")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage().lower()
        except Exception:  # pragma: no cover - 只防御格式化异常
            return True
        if any(marker in message for marker in self._MARKERS):
            record.msg = "[dingtalk request redacted]"
            record.args = ()
        return True


def _install_log_redaction() -> None:
    for name in ("httpx", "httpcore"):
        target = logging.getLogger(name)
        if not any(isinstance(f, _DingTalkLogRedactor) for f in target.filters):
            target.addFilter(_DingTalkLogRedactor())


_install_log_redaction()


class DingTalkConfig(BaseModel):
    """钉钉应用配置。字段与 ``config/dingtalk.example.toml`` 一一对应。"""

    model_config = ConfigDict(extra="ignore")

    app_key: str
    app_secret: str
    robot_secret: str | None = None
    robot_code: str | None = None
    corp_id: str | None = None
    agent_id: int | None = None
    api_base: str = "https://api.dingtalk.com"
    oapi_base: str = "https://oapi.dingtalk.com"
    timeout: float = 10.0
    max_retries: int = Field(default=3, ge=0)
    retry_base_delay: float = Field(default=0.5, ge=0.0)
    todo_source_id_prefix: str = "campus-agent"

    # 采集需要的用户/流程标识。没有配置的能力会被跳过，而不是整个 pull 失败。
    union_id: str | None = None
    operator_id: str | None = None
    calendar_id: str = "primary"
    approval_process_codes: list[str] = Field(default_factory=list)
    announcement_operator_userid: str | None = None
    announcement_category_id: str | None = None

    @classmethod
    def from_toml(cls, path: str | Path) -> "DingTalkConfig":
        """读取 TOML。优先取 ``[dingtalk]`` 表，否则把根表当配置。"""
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
        section = data.get("dingtalk", data)
        return cls.model_validate(section)


class AccessTokenCache:
    """进程内 access_token 缓存。

    * 默认 TTL 7200 秒，提前 60 秒失效。
    * ``asyncio.Lock`` 做 single-flight：并发请求只会打一次 gettoken。
    * 服务端拒绝 token 时调用 ``invalidate()``，下一次 ``get()`` 强制刷新。
    * 本类不记录 token 明文，日志由调用方负责。
    """

    def __init__(
        self,
        fetch: Callable[[], Awaitable[tuple[str, int]]],
        *,
        ttl: int = 7200,
        safety_margin: int = 60,
    ) -> None:
        self._fetch = fetch
        self.ttl = ttl
        self.safety_margin = safety_margin
        self._token: str | None = None
        self._expires_at: float = 0.0
        self._lock = asyncio.Lock()

    def _valid_token(self) -> str | None:
        if self._token and time.monotonic() < self._expires_at:
            return self._token
        return None

    def peek(self) -> str | None:
        """只读查看当前仍有效的 token（测试/诊断用，勿写日志）。"""
        return self._valid_token()

    def invalidate(self) -> None:
        """丢弃当前 token；下一次 get() 会重新请求。"""
        self._token = None
        self._expires_at = 0.0

    def expire(self) -> None:
        """把过期时间推到过去（测试模拟 TTL 到期）。"""
        self._expires_at = 0.0

    async def get(self) -> str:
        token = self._valid_token()
        if token is not None:
            return token
        async with self._lock:
            # 双检：拿锁期间别的协程可能已经刷新过。
            token = self._valid_token()
            if token is not None:
                return token
            token, expires_in = await self._fetch()
            ttl = expires_in if expires_in and expires_in > 0 else self.ttl
            effective = max(1, ttl - self.safety_margin)
            self._token = token
            self._expires_at = time.monotonic() + effective
            logger.debug("dingtalk access token refreshed (ttl=%ss, effective=%ss)", ttl, effective)
            return token


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _join(base: str, path: str) -> str:
    return base.rstrip("/") + "/" + path.lstrip("/")


def _quote(value: Any) -> str:
    return urllib.parse.quote(str(value), safe="")


def _ms_to_dt(value: Any) -> datetime | None:
    ms = _as_int(value)
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _parse_dt(value: Any) -> datetime | None:
    """解析钉钉时间：毫秒时间戳 / ISO-8601 / ``YYYY-MM-DD HH:MM:SS``（东八区）。"""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return _ms_to_dt(value)
    text = str(value).strip()
    if text.isdigit():
        return _ms_to_dt(text)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        parsed = None
    if parsed is None:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI)
    return parsed.astimezone(timezone.utc)


def _fmt_local(value: datetime) -> str:
    return value.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")


def _iso(value: datetime) -> str:
    return value.astimezone(SHANGHAI).isoformat()


def _classify_error(
    code: int | str | None,
    message: str,
    http_status: int | None,
) -> DingTalkError:
    retryable = bool(http_status == 429 or (http_status or 0) >= 500)
    numeric = _as_int(code)
    if numeric in RETRYABLE_CODES:
        retryable = True
    # 权限类/参数类默认不重试；401/403 明确不重试。
    if http_status in (401, 403):
        retryable = False
    if numeric in TOKEN_INVALID_CODES:
        retryable = False
    return DingTalkError(
        f"dingtalk api error code={code!r} message={message}",
        code=code,
        retryable=retryable,
        http_status=http_status,
    )


class DingTalkClient:
    """可注入 ``httpx.AsyncClient`` 的钉钉客户端（便于 MockTransport 测试）。"""

    def __init__(
        self,
        config: DingTalkConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self._time_fn = time_fn
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=config.timeout)
        self.token_cache = AccessTokenCache(self._fetch_token)

    # ------------------------------------------------------------- 生命周期

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> "DingTalkClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def now_ms(self) -> int:
        return int(self._time_fn() * 1000)

    # ------------------------------------------------------------- token

    async def _fetch_token(self) -> tuple[str, int]:
        """优先 appKey/appSecret，失败后尝试新版 clientId/clientSecret。

        只对 429/5xx/网络错误重试；4xx（凭据错误）不重试。
        """
        url = _join(self.config.api_base, ENDPOINT_TOKEN)
        bodies = [
            {FIELD_APP_KEY: self.config.app_key, FIELD_APP_SECRET: self.config.app_secret},
            {FIELD_CLIENT_ID: self.config.app_key, FIELD_CLIENT_SECRET: self.config.app_secret},
        ]
        attempts = 0
        while True:
            last_error: DingTalkError | None = None
            for body in bodies:
                try:
                    resp = await self._http.post(url, json=body)
                except httpx.HTTPError as exc:
                    # 不把底层异常文本带出来，避免 URL/请求体泄漏。
                    last_error = DingTalkError(
                        f"dingtalk token request transport error: {type(exc).__name__}",
                        retryable=True,
                    )
                    break
                if resp.status_code == 429 or resp.status_code >= 500:
                    last_error = DingTalkError(
                        f"dingtalk token request failed HTTP {resp.status_code}",
                        http_status=resp.status_code,
                        retryable=True,
                    )
                    break
                if resp.status_code >= 400:
                    last_error = DingTalkError(
                        f"dingtalk token request failed HTTP {resp.status_code}",
                        http_status=resp.status_code,
                        retryable=False,
                    )
                    continue
                data = self._json_or_empty(resp)
                token = data.get(FIELD_ACCESS_TOKEN) or data.get(FIELD_ACCESS_TOKEN_ALT)
                if token:
                    expires = (
                        _as_int(data.get(FIELD_EXPIRE_IN) or data.get(FIELD_EXPIRE_IN_ALT)) or 7200
                    )
                    return str(token), expires
                last_error = DingTalkError(
                    "dingtalk token response missing accessToken", retryable=False
                )
            if last_error and last_error.retryable and attempts < self.config.max_retries:
                await self._backoff(attempts)
                attempts += 1
                continue
            raise last_error or DingTalkError("dingtalk token request failed", retryable=False)

    # ------------------------------------------------------------- HTTP 基础

    @staticmethod
    def _json_or_empty(resp: httpx.Response) -> dict[str, Any]:
        try:
            data = resp.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    async def _backoff(self, attempt: int) -> None:
        base = self.config.retry_base_delay
        if base <= 0:
            return
        delay = base * (2**attempt) + random.uniform(0, base)
        logger.debug("dingtalk retry backoff attempt=%s delay=%.3fs", attempt, delay)
        await asyncio.sleep(delay)

    def _headers(self, token: str) -> dict[str, str]:
        return {
            "x-acs-dingtalk-access-token": token,
            "Content-Type": "application/json",
        }

    async def _get_new(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = _join(self.config.api_base, path)
        attempts = 0
        token_retried = False
        while True:
            token = await self.token_cache.get()
            try:
                resp = await self._http.get(url, params=params, headers=self._headers(token))
            except httpx.HTTPError as exc:
                err = DingTalkError(
                    f"dingtalk GET {path} transport error: {type(exc).__name__}",
                    retryable=True,
                )
                if attempts < self.config.max_retries:
                    await self._backoff(attempts)
                    attempts += 1
                    continue
                raise err from None
            if resp.status_code == 429 or resp.status_code >= 500:
                err = DingTalkError(
                    f"dingtalk GET {path} failed HTTP {resp.status_code}",
                    http_status=resp.status_code,
                    retryable=True,
                )
                if attempts < self.config.max_retries:
                    await self._backoff(attempts)
                    attempts += 1
                    continue
                raise err
            data = self._json_or_empty(resp)
            if resp.status_code >= 400:
                code = data.get(FIELD_CODE) or data.get(FIELD_ERRCODE)
                message = data.get(FIELD_MESSAGE) or data.get(FIELD_ERRMSG) or resp.reason_phrase
                err = _classify_error(code, str(message), resp.status_code)
                if (resp.status_code == 401 or _as_int(code) in TOKEN_INVALID_CODES) and not token_retried:
                    token_retried = True
                    self.token_cache.invalidate()
                    continue
                raise err
            if _as_int(data.get(FIELD_ERRCODE)) not in (None, 0):
                raise _classify_error(
                    data.get(FIELD_ERRCODE), str(data.get(FIELD_ERRMSG, "")), resp.status_code
                )
            return data

    async def _post_new(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """新版 POST：token 走请求头。"""
        url = _join(self.config.api_base, path)
        attempts = 0
        token_retried = False
        while True:
            token = await self.token_cache.get()
            try:
                resp = await self._http.post(url, json=body, headers=self._headers(token))
            except httpx.HTTPError as exc:
                err = DingTalkError(
                    f"dingtalk POST {path} transport error: {type(exc).__name__}",
                    retryable=True,
                )
                if attempts < self.config.max_retries:
                    await self._backoff(attempts)
                    attempts += 1
                    continue
                raise err from None
            if resp.status_code == 429 or resp.status_code >= 500:
                err = DingTalkError(
                    f"dingtalk POST {path} failed HTTP {resp.status_code}",
                    http_status=resp.status_code,
                    retryable=True,
                )
                if attempts < self.config.max_retries:
                    await self._backoff(attempts)
                    attempts += 1
                    continue
                raise err
            data = self._json_or_empty(resp)
            if resp.status_code >= 400:
                code = data.get(FIELD_CODE) or data.get(FIELD_ERRCODE)
                message = data.get(FIELD_MESSAGE) or data.get(FIELD_ERRMSG) or resp.reason_phrase
                err = _classify_error(code, str(message), resp.status_code)
                if (resp.status_code == 401 or _as_int(code) in TOKEN_INVALID_CODES) and not token_retried:
                    token_retried = True
                    self.token_cache.invalidate()
                    continue
                raise err
            if _as_int(data.get(FIELD_ERRCODE)) not in (None, 0):
                raise _classify_error(
                    data.get(FIELD_ERRCODE), str(data.get(FIELD_ERRMSG, "")), resp.status_code
                )
            return data

    async def _post_old(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """旧版 POST：token 走 query，检查 ``errcode`` 信封。"""
        url = _join(self.config.oapi_base, path)
        attempts = 0
        token_retried = False
        while True:
            token = await self.token_cache.get()
            try:
                resp = await self._http.post(
                    url,
                    params={FIELD_ACCESS_TOKEN_ALT: token},
                    json=body,
                    headers={"Content-Type": "application/json"},
                )
            except httpx.HTTPError as exc:
                # 注意：底层异常可能包含完整 URL（带 access_token），只保留类型名。
                err = DingTalkError(
                    f"dingtalk POST {path} transport error: {type(exc).__name__}",
                    retryable=True,
                )
                if attempts < self.config.max_retries:
                    await self._backoff(attempts)
                    attempts += 1
                    continue
                raise err from None
            if resp.status_code == 429 or resp.status_code >= 500:
                err = DingTalkError(
                    f"dingtalk POST {path} failed HTTP {resp.status_code}",
                    http_status=resp.status_code,
                    retryable=True,
                )
                if attempts < self.config.max_retries:
                    await self._backoff(attempts)
                    attempts += 1
                    continue
                raise err
            data = self._json_or_empty(resp)
            if resp.status_code >= 400 and not data:
                err = _classify_error(None, resp.reason_phrase, resp.status_code)
                if attempts < self.config.max_retries and err.retryable:
                    await self._backoff(attempts)
                    attempts += 1
                    continue
                raise err
            errcode = _as_int(data.get(FIELD_ERRCODE))
            if errcode is None:
                if resp.status_code >= 400:
                    raise _classify_error(None, resp.reason_phrase, resp.status_code)
                raise DingTalkError(f"dingtalk POST {path} returned no errcode", retryable=False)
            if errcode == 0:
                return data
            errmsg = str(data.get(FIELD_ERRMSG, ""))
            if errcode in TOKEN_INVALID_CODES and not token_retried:
                token_retried = True
                logger.info("dingtalk token rejected (code=%s); refreshing once", errcode)
                self.token_cache.invalidate()
                continue
            err = _classify_error(errcode, errmsg, resp.status_code)
            if err.retryable and attempts < self.config.max_retries:
                await self._backoff(attempts)
                attempts += 1
                continue
            raise err

    # ------------------------------------------------------------- 发送能力

    async def send_work_notification(
        self, user_ids: list[str], msg: dict[str, Any]
    ) -> dict[str, Any]:
        """旧版工作通知 ``asyncsend_v2``。单次建议 ≤5000 人。"""
        if not user_ids:
            raise ValueError("user_ids must not be empty")
        if self.config.agent_id is None:
            raise DingTalkError("agent_id is required to send work notifications", retryable=False)
        body = {
            FIELD_AGENT_ID: self.config.agent_id,
            FIELD_USERID_LIST: ",".join(str(u) for u in user_ids),
            FIELD_TO_ALL_USER: False,
            FIELD_MSG: msg,
        }
        logger.info("dingtalk send_work_notification users=%s", len(user_ids))
        return await self._post_old(ENDPOINT_WORK_NOTIFICATION, body)

    @staticmethod
    def _sign_webhook(secret: str, timestamp_ms: int) -> str:
        string_to_sign = f"{timestamp_ms}\n{secret}"
        digest = hmac.new(
            secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256
        ).digest()
        return urllib.parse.quote_plus(base64.b64encode(digest).decode("utf-8"))

    async def send_robot_webhook(
        self,
        webhook_url: str,
        payload: dict[str, Any],
        secret: str | None = None,
    ) -> dict[str, Any]:
        """自定义群机器人 Webhook；``secret`` 非空时按官方算法加签。"""
        signing_secret = secret if secret is not None else self.config.robot_secret
        attempts = 0
        while True:
            url = webhook_url
            if signing_secret:
                timestamp_ms = self.now_ms()
                sign = self._sign_webhook(signing_secret, timestamp_ms)
                sep = "&" if "?" in url else "?"
                url = f"{url}{sep}timestamp={timestamp_ms}&sign={sign}"
            try:
                resp = await self._http.post(url, json=payload)
            except httpx.HTTPError as exc:
                # 完整 URL 里有 access_token / sign，不能透传。
                err = DingTalkError(
                    f"dingtalk robot webhook transport error: {type(exc).__name__}",
                    retryable=True,
                )
                if attempts < self.config.max_retries:
                    await self._backoff(attempts)
                    attempts += 1
                    continue
                raise err from None
            if resp.status_code == 429 or resp.status_code >= 500:
                err = DingTalkError(
                    f"dingtalk robot webhook failed HTTP {resp.status_code}",
                    http_status=resp.status_code,
                    retryable=True,
                )
                if attempts < self.config.max_retries:
                    await self._backoff(attempts)
                    attempts += 1
                    continue
                raise err
            data = self._json_or_empty(resp)
            errcode = _as_int(data.get(FIELD_ERRCODE))
            if errcode not in (None, 0):
                err = _classify_error(errcode, str(data.get(FIELD_ERRMSG, "")), resp.status_code)
                if err.retryable and attempts < self.config.max_retries:
                    await self._backoff(attempts)
                    attempts += 1
                    continue
                raise err
            if resp.status_code >= 400:
                err = _classify_error(None, resp.reason_phrase, resp.status_code)
                if err.retryable and attempts < self.config.max_retries:
                    await self._backoff(attempts)
                    attempts += 1
                    continue
                raise err
            logger.info("dingtalk robot webhook sent signed=%s", bool(signing_secret))
            return data

    async def send_robot_to_conversation(
        self, open_conversation_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """旧版 ``/robot/send``：body 必须含 robotCode、openConversationId。"""
        if not self.config.robot_code:
            raise DingTalkError("robot_code is required to send to a conversation", retryable=False)
        if not open_conversation_id:
            raise ValueError("open_conversation_id must not be empty")
        body: dict[str, Any] = dict(payload)
        body[FIELD_ROBOT_CODE] = self.config.robot_code
        body[FIELD_OPEN_CONVERSATION_ID] = open_conversation_id
        logger.info("dingtalk send_robot_to_conversation")
        return await self._post_old(ENDPOINT_ROBOT_SEND, body)

    async def send_robot_single_chat(
        self,
        user_ids: list[str],
        *,
        title: str,
        markdown_text: str,
        msg_key: str = "sampleMarkdown",
    ) -> dict[str, Any]:
        """新版企业机器人批量单聊消息（``/v1.0/robot/oToMessages/batchSend``）。

        用于主动向手机钉钉单聊推送早晚报、待办提醒与冲突告警，无需等待用户先发消息。
        单次最多 20 个 userId。
        """
        if not user_ids:
            raise ValueError("user_ids must not be empty")
        robot_code = self.config.robot_code or self.config.app_key
        if not robot_code:
            raise DingTalkError("robot_code (or app_key) is required for single-chat send", retryable=False)
        import json as _json

        msg_param = _json.dumps({"title": title, "text": markdown_text}, ensure_ascii=False)
        body = {
            "robotCode": robot_code,
            "userIds": [str(u) for u in user_ids[:20]],
            "msgKey": msg_key,
            "msgParam": msg_param,
        }
        logger.info("dingtalk send_robot_single_chat users=%s", len(body["userIds"]))
        return await self._post_new(ENDPOINT_ROBOT_OTO_SEND, body)

    async def reply_session_webhook(
        self,
        session_webhook: str,
        *,
        title: str,
        markdown_text: str,
        at_user_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """通过 Stream 收到的 ``sessionWebhook`` 即时回复当前单聊或群聊。"""
        if not session_webhook:
            raise ValueError("session_webhook must not be empty")
        payload: dict[str, Any] = {
            "msgtype": "markdown",
            "markdown": {"title": title, "text": markdown_text},
        }
        if at_user_ids:
            payload["at"] = {"atUserIds": list(at_user_ids), "isAtAll": False}
        # sessionWebhook 自带临时 token，不叠加自定义机器人加签 secret
        return await self.send_robot_webhook(session_webhook, payload, secret="")

    async def download_robot_media(self, download_code: str) -> tuple[bytes, str]:
        """下载用户在钉钉单聊发给机器人的图片/文件（返回 ``(bytes, mime_type)``）。"""
        if not download_code:
            raise ValueError("download_code must not be empty")
        robot_code = self.config.robot_code or self.config.app_key
        if not robot_code:
            raise DingTalkError("robot_code (or app_key) is required to download media", retryable=False)

        data = await self._post_new(
            ENDPOINT_ROBOT_FILE_DOWNLOAD,
            {"downloadCode": download_code, "robotCode": robot_code},
        )
        download_url = data.get("downloadUrl")
        if not download_url:
            raise DingTalkError("dingtalk media download response missing downloadUrl", retryable=False)

        try:
            resp = await self._http.get(str(download_url))
        except httpx.HTTPError as exc:
            raise DingTalkError(
                f"dingtalk media download transport error: {type(exc).__name__}",
                retryable=True,
            ) from None
        if resp.status_code >= 400:
            raise DingTalkError(
                f"dingtalk media download failed HTTP {resp.status_code}",
                http_status=resp.status_code,
                retryable=resp.status_code >= 500 or resp.status_code == 429,
            )
        content_type = (resp.headers.get("content-type") or "image/png").split(";")[0].strip()
        return resp.content, content_type

    async def create_todo(
        self,
        title: str,
        detail_url: str | dict[str, Any],
        executor_ids: list[str],
        source_id: str,
    ) -> dict[str, Any]:
        """新版创建待办。官方硬要求：第三方待办必须带 detailUrl（这里严格校验）。"""
        if not detail_url:
            raise ValueError("detailUrl is required by the DingTalk todo API")
        if not title:
            raise ValueError("title must not be empty")
        if not executor_ids:
            raise ValueError("executor_ids must not be empty")
        if not source_id:
            raise ValueError("source_id must not be empty")
        union_id = self.config.union_id or self.config.operator_id
        if not union_id:
            raise ValueError("union_id (or operator_id) is required to create a todo")

        if isinstance(detail_url, dict):
            detail = dict(detail_url)
        else:
            detail = {FIELD_APP_URL: detail_url, FIELD_PC_URL: detail_url}

        prefixed = source_id
        prefix = self.config.todo_source_id_prefix
        if prefix and not prefixed.startswith(prefix):
            prefixed = f"{prefix}:{prefixed}"

        path = ENDPOINT_TODO_CREATE.format(union_id=_quote(union_id))
        if self.config.operator_id:
            path += "?" + urllib.parse.urlencode({FIELD_OPERATOR_ID: self.config.operator_id})
        body = {
            FIELD_TODO_SOURCE_ID: prefixed,
            FIELD_TODO_SUBJECT: title,
            FIELD_CREATOR_ID: self.config.operator_id or union_id,
            FIELD_EXECUTOR_IDS: [str(u) for u in executor_ids],
            FIELD_TODO_DETAIL_URL: detail,
        }
        logger.info("dingtalk create_todo executors=%s", len(executor_ids))
        return await self._post_new(path, body)


class DingTalkConnector(Connector):
    """钉钉采集适配器：待办 / 审批 / 日程 / 公告 → RawEvent。"""

    platform = Platform.DINGTALK

    def __init__(self, config: DingTalkConfig, *, client: DingTalkClient | None = None) -> None:
        self.config = config
        self.client = client or DingTalkClient(config)

    # ------------------------------------------------------------- 工具

    def _union_id(self, account_id: str | None) -> str | None:
        return account_id or self.config.union_id or self.config.operator_id

    def _event(
        self,
        event_type: str,
        external_id: Any,
        occurred_at: datetime | None,
        payload: dict[str, Any],
    ) -> RawEvent | None:
        if external_id in (None, ""):
            return None
        occurred = occurred_at or utcnow()
        if occurred.tzinfo is None:
            occurred = occurred.replace(tzinfo=timezone.utc)
        raw = RawEvent(
            platform=Platform.DINGTALK,
            event_type=event_type,
            external_id=str(external_id),
            occurred_at=occurred,
            payload=payload,
            source_tier=SourceTier.REALTIME,
        )
        raw.raw_hash = content_hash(raw.platform.value, raw.external_id, raw.payload)
        return raw

    @staticmethod
    def _keep_since(occurred_at: datetime | None, since: datetime | None) -> bool:
        if since is None or occurred_at is None:
            return True
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        return occurred_at >= since

    # ------------------------------------------------------------- pull

    async def pull(
        self, since: datetime | None, account_id: str | None = None
    ) -> list[RawEvent]:
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        union_id = self._union_id(account_id)
        events: list[RawEvent] = []
        for name, collector in (
            ("todo", self._pull_todos),
            ("approval", self._pull_approvals),
            ("schedule", self._pull_schedules),
            ("announcement", self._pull_announcements),
        ):
            try:
                events.extend(await collector(since, union_id))
            except DingTalkError as exc:
                # 不把 token/app_secret 带进 ConnectorError；DingTalkError 文本已安全。
                raise ConnectorError(f"dingtalk pull {name} failed: {exc}") from None
        return events

    async def reconcile(self, account_id: str | None = None) -> list[RawEvent]:
        return await self.pull(None, account_id)

    async def _pull_todos(self, since: datetime | None, union_id: str | None) -> list[RawEvent]:
        if not union_id:
            logger.debug("dingtalk todo pull skipped: no union_id")
            return []
        path = ENDPOINT_TODO_QUERY.format(union_id=_quote(union_id))
        events: list[RawEvent] = []
        next_token: str | None = None
        for _ in range(20):  # 防止翻页失控
            body: dict[str, Any] = {FIELD_IS_DONE: False}
            if next_token:
                body[FIELD_NEXT_TOKEN] = next_token
            data = await self.client._post_new(path, body)
            cards = data.get(FIELD_TODO_CARDS) or []
            if not isinstance(cards, list):
                break
            for card in cards:
                if not isinstance(card, dict):
                    continue
                occurred = (
                    _ms_to_dt(card.get(FIELD_TODO_CREATED_TIME))
                    or _ms_to_dt(card.get(FIELD_TODO_MODIFIED_TIME))
                    or _ms_to_dt(card.get(FIELD_TODO_DUE_TIME))
                )
                if not self._keep_since(occurred, since):
                    continue
                event = self._event(
                    "todo",
                    card.get(FIELD_TODO_TASK_ID) or card.get(FIELD_TODO_SOURCE_ID),
                    occurred,
                    card,
                )
                if event:
                    events.append(event)
            next_token = data.get(FIELD_NEXT_TOKEN)
            if not next_token:
                break
        return events

    async def _pull_approvals(
        self, since: datetime | None, union_id: str | None
    ) -> list[RawEvent]:
        codes = self.config.approval_process_codes
        if not codes:
            logger.debug("dingtalk approval pull skipped: no approval_process_codes")
            return []
        now = datetime.fromtimestamp(self.client.now_ms() / 1000, tz=timezone.utc)
        start = since or (now - timedelta(days=7))
        # 官方限制：start_time 距当前不超过 120 天。
        start = max(start, now - timedelta(days=120))
        start_ms = int(start.timestamp() * 1000)
        end_ms = int(now.timestamp() * 1000)

        events: list[RawEvent] = []
        for process_code in codes:
            cursor = 0
            for _ in range(10):
                body = {
                    FIELD_PROCESS_CODE: process_code,
                    FIELD_START_TIME: start_ms,
                    FIELD_END_TIME: end_ms,
                    FIELD_SIZE: 20,
                    FIELD_CURSOR: cursor,
                }
                data = await self.client._post_old(ENDPOINT_APPROVAL_LIST, body)
                result = data.get(FIELD_APPROVAL_LIST) or {}
                if not isinstance(result, dict):
                    break
                ids = result.get(FIELD_APPROVAL_IDS) or []
                if not isinstance(ids, list):
                    break
                for instance_id in ids:
                    detail = await self.client._post_old(
                        ENDPOINT_APPROVAL_GET, {FIELD_PROCESS_INSTANCE_ID: instance_id}
                    )
                    instance = detail.get(FIELD_APPROVAL_INSTANCE) or {}
                    if not isinstance(instance, dict):
                        continue
                    occurred = _parse_dt(instance.get(FIELD_APPROVAL_CREATE_TIME))
                    if not self._keep_since(occurred, since):
                        continue
                    payload = dict(instance)
                    payload[FIELD_PROCESS_CODE] = process_code
                    event = self._event("approval", instance_id, occurred, payload)
                    if event:
                        events.append(event)
                next_cursor = result.get(FIELD_APPROVAL_NEXT_CURSOR)
                if next_cursor in (None, "", cursor):
                    break
                cursor = next_cursor
        return events

    async def _pull_schedules(
        self, since: datetime | None, union_id: str | None
    ) -> list[RawEvent]:
        if not union_id:
            logger.debug("dingtalk schedule pull skipped: no union_id")
            return []
        now = datetime.fromtimestamp(self.client.now_ms() / 1000, tz=timezone.utc)
        time_min = since or (now - timedelta(days=30))
        time_max = now + timedelta(days=180)
        path = ENDPOINT_CALENDAR_EVENTS.format(
            union_id=_quote(union_id), calendar_id=_quote(self.config.calendar_id or "primary")
        )
        params = {
            FIELD_TIME_MIN: _iso(time_min),
            FIELD_TIME_MAX: _iso(time_max),
            FIELD_MAX_RESULTS: 100,
        }
        data = await self.client._get_new(path, params=params)
        events: list[RawEvent] = []
        for item in data.get(FIELD_EVENTS) or []:
            if not isinstance(item, dict):
                continue
            start = item.get(FIELD_EVENT_START) or {}
            occurred = None
            if isinstance(start, dict):
                occurred = _parse_dt(
                    start.get(FIELD_EVENT_DATETIME) or start.get(FIELD_EVENT_DATE)
                )
            if not self._keep_since(occurred, since):
                continue
            event = self._event("schedule", item.get(FIELD_EVENT_ID), occurred, item)
            if event:
                events.append(event)
        return events

    async def _pull_announcements(
        self, since: datetime | None, union_id: str | None
    ) -> list[RawEvent]:
        operator = self.config.announcement_operator_userid or self.config.operator_id
        if not operator:
            logger.debug("dingtalk announcement pull skipped: no announcement_operator_userid")
            return []
        now = datetime.fromtimestamp(self.client.now_ms() / 1000, tz=timezone.utc)
        start = since or (now - timedelta(days=30))
        start = max(start, now - timedelta(days=180))
        events: list[RawEvent] = []
        page_size = 30
        for page in range(1, 21):
            query: dict[str, Any] = {
                FIELD_OPERATION_USERID: operator,
                FIELD_PAGE: page,
                FIELD_PAGE_SIZE: page_size,
                FIELD_START_TIME: _fmt_local(start),
                FIELD_END_TIME: _fmt_local(now),
            }
            if self.config.announcement_category_id:
                query[FIELD_CATEGORY_ID] = self.config.announcement_category_id
            data = await self.client._post_old(
                ENDPOINT_ANNOUNCEMENT_LIST, {FIELD_QUERY_REQUEST: query}
            )
            ids = data.get(FIELD_ANNOUNCEMENT_RESULT) or []
            if not isinstance(ids, list) or not ids:
                break
            for blackboard_id in ids:
                detail = await self.client._post_old(
                    ENDPOINT_ANNOUNCEMENT_GET,
                    {
                        FIELD_BLACKBOARD_ID: blackboard_id,
                        FIELD_OPERATION_USERID: operator,
                    },
                )
                result = detail.get(FIELD_ANNOUNCEMENT_RESULT) or {}
                if not isinstance(result, dict):
                    continue
                occurred = _parse_dt(result.get(FIELD_ANNOUNCEMENT_CREATE_TIME))
                if not self._keep_since(occurred, since):
                    continue
                event = self._event(
                    "announcement",
                    result.get(FIELD_ANNOUNCEMENT_ID) or blackboard_id,
                    occurred,
                    result,
                )
                if event:
                    events.append(event)
            if len(ids) < page_size:
                break
        return events


class DingTalkStreamClient:
    """Stream 模式骨架（可选依赖 ``dingtalk-stream``）。

    模块 import 不会因为缺少 SDK 而失败；只有实例化本类时才检查。
    安装：``pip install dingtalk-stream``。
    """

    def __init__(self, config: DingTalkConfig, *, topics: list[str] | None = None) -> None:
        try:
            import dingtalk_stream  # type: ignore[import-not-found]
        except ImportError as exc:
            raise DingTalkError(
                "dingtalk-stream SDK is not installed. Install optional dependency: "
                "pip install dingtalk-stream",
                retryable=False,
            ) from exc
        self.config = config
        self._sdk = dingtalk_stream
        self._handlers: dict[str, Callable[[dict[str, Any]], Awaitable[None] | None]] = {}
        self._topics = list(topics or [])
        self._started = False

    def on_event(
        self, topic: str, handler: Callable[[dict[str, Any]], Awaitable[None] | None]
    ) -> None:
        """注册事件回调。topic 形如 ``bpms_instance_change``。"""
        self._handlers[topic] = handler

    async def start(self) -> None:
        """启动长连接（骨架：真正接 SDK 时在此构造/启动 client）。"""
        if not self._handlers:
            logger.warning("dingtalk stream start with no registered handlers")
        self._started = True
        logger.info("dingtalk stream client started (skeleton) topics=%s", self._topics)

    async def stop(self) -> None:
        self._started = False
        logger.info("dingtalk stream client stopped")
