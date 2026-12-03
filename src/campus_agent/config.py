"""应用配置。

秘密只从环境变量读；配置文件里只放非秘密项。
`<key>_env = "ENV_NAME"` 表示该配置项的值从环境变量 ENV_NAME 取。
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_SCHEDULE: dict[str, str] = {
    "pull_realtime": "*/5 * * * *",
    "import_batch": "10 3 * * *",
    "decide_push": "*/15 * * * *",
    "digest_morning": "30 7 * * *",
    "digest_evening": "30 20 * * *",
    "digest_weekly": "0 8 * * 1",
    "reconcile": "0 4 * * *",
}


class ConfigError(RuntimeError):
    pass


def _resolve(table: dict[str, Any], key: str, *, required: bool = False) -> Any:
    """取配置值：先看 `<key>_env` 指向的环境变量，再看字面量。"""
    env_name = table.get(f"{key}_env")
    if env_name:
        value = os.environ.get(str(env_name))
        if value:
            return value
        if required:
            raise ConfigError(
                f"环境变量 {env_name} 未设置（配置项 {key} 需要它）"
            )
        return table.get(key)
    return table.get(key)


@dataclass
class AppConfig:
    root: Path
    timezone: str = "Asia/Shanghai"
    db_path: Path = Path("data/campus.db")
    object_dir: Path = Path("data/objects")
    inbox_dirs: list[Path] = field(default_factory=lambda: [Path("data/inbox")])
    archive_dir: Path = Path("data/archive")
    mapping_dir: Path = Path("config/mappings")
    schedule: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_SCHEDULE))
    gate_threshold: float = 0.75
    stale_after_hours_export: float = 48.0
    stale_after_hours_realtime: float = 0.5
    before_due_hours: list[int] = field(default_factory=lambda: [72, 24, 2])
    max_overdue_reminders: int = 5
    dingtalk_table: dict[str, Any] = field(default_factory=dict)
    llm: dict[str, Any] = field(default_factory=dict)
    persona_mode: str = "hybrid"
    source_path: Path | None = None

    # ------------------------------------------------------------ 加载

    @classmethod
    def load(cls, path: str | Path) -> "AppConfig":
        p = Path(path).expanduser()
        if not p.exists():
            raise ConfigError(f"配置文件不存在：{p}")
        with p.open("rb") as fh:
            data = tomllib.load(fh)
        return cls.from_dict(data, root=p.parent.parent, source_path=p)

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        root: Path | None = None,
        source_path: Path | None = None,
    ) -> "AppConfig":
        root = root or Path.cwd()
        app = data.get("app", {}) or {}
        imports = data.get("imports", {}) or {}
        gate = data.get("gate", {}) or {}
        reminders = data.get("reminders", {}) or {}
        sched = {**DEFAULT_SCHEDULE, **(data.get("schedule", {}) or {})}

        def _path(value: str | None, default: Path) -> Path:
            p = Path(value) if value else default
            return p if p.is_absolute() else (root / p)

        inbox = [
            _path(str(d), Path("data/inbox"))
            for d in (imports.get("watch_dirs") or ["data/inbox"])
        ]
        return cls(
            root=root,
            timezone=str(app.get("timezone", "Asia/Shanghai")),
            db_path=_path(app.get("db_path"), Path("data/campus.db")),
            object_dir=_path(app.get("object_dir"), Path("data/objects")),
            inbox_dirs=inbox,
            archive_dir=_path(app.get("archive_dir"), Path("data/archive")),
            mapping_dir=_path(imports.get("mapping_dir"), Path("config/mappings")),
            schedule=sched,
            gate_threshold=float(gate.get("confidence_threshold", 0.75)),
            stale_after_hours_export=float(gate.get("stale_after_hours_export", 48)),
            stale_after_hours_realtime=float(gate.get("stale_after_hours_realtime", 0.5)),
            before_due_hours=[int(x) for x in reminders.get("before_due_hours", [72, 24, 2])],
            max_overdue_reminders=int(reminders.get("max_overdue_reminders", 5)),
            dingtalk_table=data.get("dingtalk", {}) or {},
            llm=data.get("llm", {}) or {},
            persona_mode=str((data.get("persona", {}) or {}).get("mode", "hybrid")),
            source_path=source_path,
        )

    # ------------------------------------------------------------ 派生

    def dingtalk_config(self):
        """构造 DingTalkConfig（秘密从环境变量解析）。"""
        from .connectors.dingtalk import DingTalkConfig

        table = dict(self.dingtalk_table)
        for key in ("app_key", "app_secret", "robot_secret"):
            table[key] = _resolve(table, key)
        known = set(DingTalkConfig.model_fields.keys())
        payload = {k: v for k, v in table.items() if k in known}
        return DingTalkConfig(**payload)

    def missing_secrets(self) -> list[str]:
        """列出缺失的秘密项（只报名字，不报值）。"""
        missing: list[str] = []
        table = self.dingtalk_table
        for key in ("app_key", "app_secret"):
            env_name = table.get(f"{key}_env")
            if env_name and not os.environ.get(str(env_name)):
                missing.append(f"dingtalk.{key}（环境变量 {env_name}）")
            elif not env_name and not table.get(key):
                missing.append(f"dingtalk.{key}")
        llm = self.llm
        env_name = llm.get("api_key_env")
        if env_name and not os.environ.get(str(env_name)):
            missing.append(f"llm.api_key（环境变量 {env_name}）")
        for sub in ("cloud", "local"):
            block = llm.get(sub)
            if isinstance(block, dict):
                sub_env = block.get("api_key_env")
                if sub_env and not os.environ.get(str(sub_env)):
                    missing.append(f"llm.{sub}.api_key（环境变量 {sub_env}）")
        return missing

    def model_router(self, *, gateway: Any | None = None):
        """从 [llm] 配置块构造 ModelRouter。"""
        from .llm.router import ModelRouter

        return ModelRouter.from_config_dict(self.llm, gateway=gateway)

    def ensure_dirs(self) -> None:
        for d in [self.db_path.parent, self.object_dir, self.archive_dir, *self.inbox_dirs]:
            d.mkdir(parents=True, exist_ok=True)

    def stale_thresholds(self) -> dict:
        from .models import Platform

        return {
            Platform.DINGTALK: self.stale_after_hours_realtime,
            Platform.XXT: self.stale_after_hours_export,
            Platform.ZHIDAO: self.stale_after_hours_export,
            Platform.YBK: self.stale_after_hours_export,
            Platform.MANUAL: self.stale_after_hours_export,
        }
