"""隐私分级与云端/本地双兼容模型路由器。

路由铁律（docs/ARCHITECTURE.md §8）：
1. ``DataClass.SENSITIVE`` / ``DataClass.RESTRICTED`` 必须走本地模型端点（``is_local=True``）；
   若未配置本地端点，直接抛出 ``PrivacyRouteError``，绝不静默外发云端。
2. ``DataClass.PUBLIC`` / ``DataClass.INTERNAL`` 默认按偏好路由（云端优先或本地优先），
   发往云端前自动执行 ``PIIRedactor`` 脱敏，返回后可还原。
3. 云端端点不可用时（且数据级别允许），自动降级到备选端点；本地端点优先保障可用性。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, TypeVar

from pydantic import BaseModel

from ..models import DataClass
from .gateway import LLMError, LLMMessage, LLMResponse, ModelEndpoint, ModelGateway, ProviderKind
from .redactor import PIIRedactor, RedactionResult

TModel = TypeVar("TModel", bound=BaseModel)


class PrivacyRouteError(LLMError):
    """敏感数据缺少合规本地端点，拒绝外发云端。"""


class TaskType(str, Enum):
    ROUTE = "route"
    EXTRACT = "extract"
    SUMMARIZE = "summarize"
    CAPTURE_VISION = "capture_vision"
    MERGE = "merge"
    QUERY = "query"


@dataclass
class RouteSelection:
    """路由选出的端点与脱敏策略。"""

    endpoint: ModelEndpoint
    redact_pii: bool
    reason: str


@dataclass
class RouterPolicy:
    """个人 / 小团队可配置的路由策略。"""

    prefer_local: bool = False
    redact_before_cloud: bool = True
    allow_cloud_for_sensitive: bool = False  # 默认严格禁止，仅显式审批才可开
    task_endpoint_map: dict[TaskType, str] = field(default_factory=dict)


class ModelRouter:
    """按任务类型 + 数据敏感级别在云端与本地模型间自动路由。"""

    def __init__(
        self,
        endpoints: list[ModelEndpoint],
        *,
        gateway: ModelGateway | None = None,
        policy: RouterPolicy | None = None,
        redactor: PIIRedactor | None = None,
    ) -> None:
        if not endpoints:
            raise ValueError("ModelRouter 至少需要一个 ModelEndpoint")
        self.endpoints: dict[str, ModelEndpoint] = {e.name: e for e in endpoints}
        self._ordered: list[ModelEndpoint] = list(endpoints)
        self.gateway = gateway or ModelGateway()
        self.policy = policy or RouterPolicy()
        self.redactor = redactor or PIIRedactor()

    @classmethod
    def from_config_dict(
        cls,
        cfg: dict[str, Any],
        *,
        gateway: ModelGateway | None = None,
    ) -> "ModelRouter":
        """从 ``config/app.toml`` 的 ``[llm]`` 配置块构建路由器。"""
        endpoints: list[ModelEndpoint] = []

        # 兼容单端点简化配置 + 多端点 [llm.cloud] / [llm.local] / [[llm.endpoints]]
        raw_list = cfg.get("endpoints")
        if isinstance(raw_list, list) and raw_list:
            for item in raw_list:
                endpoints.append(ModelEndpoint.model_validate(item))
        else:
            for key, default_local in (("cloud", False), ("local", True)):
                block = cfg.get(key)
                if isinstance(block, dict) and block.get("model"):
                    endpoints.append(
                        ModelEndpoint(
                            name=str(block.get("name") or key),
                            provider=ProviderKind(str(block.get("provider") or ("ollama" if default_local else "openai"))),
                            model=str(block["model"]),
                            base_url=str(block.get("base_url") or ""),
                            api_key_env=block.get("api_key_env"),
                            is_local=bool(block.get("is_local", default_local)),
                            supports_vision=bool(block.get("supports_vision", False)),
                            timeout_seconds=float(block.get("timeout_seconds", cfg.get("timeout_seconds", 45.0))),
                        )
                    )
            if not endpoints and cfg.get("model"):
                provider = ProviderKind(str(cfg.get("provider") or "openai"))
                endpoints.append(
                    ModelEndpoint(
                        name="default",
                        provider=provider,
                        model=str(cfg["model"]),
                        base_url=str(cfg.get("base_url") or ""),
                        api_key_env=cfg.get("api_key_env"),
                        is_local=bool(cfg.get("is_local", provider in {ProviderKind.OLLAMA, ProviderKind.MOCK})),
                        supports_vision=bool(cfg.get("supports_vision", False)),
                        timeout_seconds=float(cfg.get("timeout_seconds", 45.0)),
                    )
                )

        policy = RouterPolicy(
            prefer_local=bool(cfg.get("prefer_local", False)),
            redact_before_cloud=bool(cfg.get("redact_before_cloud", True)),
            allow_cloud_for_sensitive=bool(cfg.get("allow_cloud_for_sensitive", False)),
        )
        return cls(endpoints, gateway=gateway, policy=policy)

    def _candidates(
        self,
        *,
        task: TaskType,
        data_class: DataClass,
        require_vision: bool = False,
    ) -> list[RouteSelection]:
        sensitive = data_class in {DataClass.SENSITIVE, DataClass.RESTRICTED}
        must_local = sensitive and not self.policy.allow_cloud_for_sensitive

        pool = list(self._ordered)
        if must_local:
            pool = [e for e in pool if e.is_local]
            if not pool:
                raise PrivacyRouteError(
                    f"数据级别为 {data_class.value}，必须使用本地模型端点，但当前未配置 is_local=True 的端点"
                )
        if require_vision:
            vision_pool = [e for e in pool if e.supports_vision]
            if vision_pool:
                pool = vision_pool
            else:
                raise LLMError(f"任务 {task.value} 需要视觉能力，但合规端点均不支持 supports_vision")

        # 排序：显式 task 映射 > prefer_local > 原始声明顺序
        preferred_name = self.policy.task_endpoint_map.get(task)

        def _rank(ep: ModelEndpoint) -> tuple[int, int]:
            is_mapped = 0 if ep.name == preferred_name else 1
            if must_local or self.policy.prefer_local:
                locality = 0 if ep.is_local else 1
            else:
                locality = 0 if not ep.is_local else 1
            return (is_mapped, locality)

        ordered = sorted(pool, key=_rank)
        selections: list[RouteSelection] = []
        for ep in ordered:
            redact = (not ep.is_local) and self.policy.redact_before_cloud
            reason = (
                f"敏感级别 {data_class.value} 强制本地端点 {ep.name}"
                if must_local
                else f"任务 {task.value} 选择 {'本地' if ep.is_local else '云端'}端点 {ep.name}"
            )
            selections.append(RouteSelection(endpoint=ep, redact_pii=redact, reason=reason))
        return selections

    def select(
        self,
        *,
        task: TaskType,
        data_class: DataClass = DataClass.INTERNAL,
        require_vision: bool = False,
    ) -> RouteSelection:
        return self._candidates(task=task, data_class=data_class, require_vision=require_vision)[0]

    def _apply_redaction(
        self, messages: list[LLMMessage], redact: bool
    ) -> tuple[list[LLMMessage], list[RedactionResult]]:
        if not redact:
            return messages, []
        out: list[LLMMessage] = []
        results: list[RedactionResult] = []
        for m in messages:
            if m.role == "system":
                out.append(m)
                continue
            res = self.redactor.redact(m.content)
            results.append(res)
            out.append(LLMMessage(role=m.role, content=res.redacted_text, images=m.images))
        return out, results

    @staticmethod
    def _restore_text(text: str, redactions: list[RedactionResult]) -> str:
        restored = text
        for res in redactions:
            restored = res.restore(restored)
        return restored

    async def complete(
        self,
        messages: list[LLMMessage],
        *,
        task: TaskType,
        data_class: DataClass = DataClass.INTERNAL,
        json_mode: bool = False,
        require_vision: bool = False,
        restore_pii: bool = True,
    ) -> tuple[LLMResponse, RouteSelection]:
        candidates = self._candidates(task=task, data_class=data_class, require_vision=require_vision)
        last_err: Exception | None = None

        for sel in candidates:
            prepared, redactions = self._apply_redaction(messages, sel.redact_pii)
            try:
                resp = await self.gateway.complete(sel.endpoint, prepared, json_mode=json_mode)
                if restore_pii and redactions:
                    resp.text = self._restore_text(resp.text, redactions)
                return resp, sel
            except LLMError as exc:
                last_err = exc
                continue

        raise LLMError(f"所有候选端点均调用失败（task={task.value}）：{last_err}")

    async def complete_json(
        self,
        messages: list[LLMMessage],
        schema_model: type[TModel],
        *,
        task: TaskType,
        data_class: DataClass = DataClass.INTERNAL,
        require_vision: bool = False,
        retries: int = 1,
        restore_pii: bool = True,
    ) -> tuple[TModel, LLMResponse, RouteSelection]:
        candidates = self._candidates(task=task, data_class=data_class, require_vision=require_vision)
        last_err: Exception | None = None

        for sel in candidates:
            prepared, redactions = self._apply_redaction(messages, sel.redact_pii)
            try:
                model_obj, resp = await self.gateway.complete_json(
                    sel.endpoint,
                    prepared,
                    schema_model,
                    retries=retries,
                )
                if restore_pii and redactions:
                    raw_json = self._restore_text(model_obj.model_dump_json(), redactions)
                    model_obj = schema_model.model_validate_json(raw_json)
                    resp.text = self._restore_text(resp.text, redactions)
                return model_obj, resp, sel
            except LLMError as exc:
                last_err = exc
                continue

        raise LLMError(f"所有候选端点结构化抽取均失败（task={task.value}）：{last_err}")


__all__ = [
    "ModelRouter",
    "PrivacyRouteError",
    "RouteSelection",
    "RouterPolicy",
    "TaskType",
]
