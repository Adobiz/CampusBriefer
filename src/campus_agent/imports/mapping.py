"""配置驱动的列映射 + 口径归一（TOML）。

把「机构后台导出的表格」翻译成与钉钉同构的 canonical 行，再交给
:mod:`campus_agent.imports.runner` 组装成 :class:`~campus_agent.models.RawEvent`。

设计要点：

- **列名多候选**：一个 canonical 字段对应若干候选列名，按配置顺序取第一个非空。
- **归一化规则**：``strip`` / ``regex_replace`` / ``format=datetime`` / ``to_ratio`` / ``type``。
- **口径归一**：``progress`` 一律归一为 ``0–1`` 比例，原值留在 ``raw_metric``。
  单位歧义（``85.5%`` vs ``0.855``）按 ``unit`` 配置 + 取值范围启发式判断，
  命中启发式时在 canonical 行标记 ``progress_unit_assumed=True``，最终写进 ImportRun notes。
- **计算式**：``[column_rules.progress] computed = "xxx"`` 引用
  ``[computed.xxx]`` 的 ``numerator`` / ``denominator``（各自是若干列求和），
  用于智慧树「(看完视频数 + 做完章测试数) / 总数」这类非单列口径。
"""

from __future__ import annotations

import hashlib
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from ..extract import (
    EXCERPT_LIMIT,
    TZ_CN,
    build_source,
    item_id_for,
    parse_datetime,
    resolve_kind,
    stringify,
)
from ..models import Item, Platform, RawEvent

try:  # 3.9+ 标准库；tzdata 缺失时退化为固定 +08:00
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]
    ZoneInfoNotFoundError = ValueError  # type: ignore[assignment,misc]


class MappingError(ValueError):
    """映射配置缺字段 / 平台名非法 / TOML 语法错误。"""


#: 进度字段的特殊处理键，不参与通用列循环。
_PROGRESS_FIELDS = ("progress", "raw_metric")

#: 固定偏移兜底（中国无夏令时）。
_FIXED_OFFSETS = {
    "asia/shanghai": 8,
    "asia/chongqing": 8,
    "asia/harbin": 8,
    "asia/urumqi": 8,
    "prc": 8,
}


# ---------------------------------------------------------------- 配置模型


@dataclass
class Mapping:
    """一份可回溯的映射配置。``mapping_version`` 是口径版本号。"""

    platform: Platform
    source_label: str
    kind: str
    mapping_version: str
    columns: dict[str, list[str]] = field(default_factory=dict)
    column_rules: dict[str, dict[str, Any]] = field(default_factory=dict)
    computed: dict[str, dict[str, Any]] = field(default_factory=dict)
    period_field: str | None = None
    progress_semantics: str | None = None
    title_template: str | None = None
    source_path: str = ""
    config_sha256: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def rule(self, name: str) -> dict[str, Any]:
        rule = self.column_rules.get(name)
        return rule if isinstance(rule, dict) else {}

    def as_dict(self) -> dict[str, Any]:
        """可 JSON 序列化，写进 ``import_runs.mapping_json``。"""
        return {
            "platform": self.platform.value,
            "source_label": self.source_label,
            "kind": self.kind,
            "mapping_version": self.mapping_version,
            "period_field": self.period_field,
            "progress_semantics": self.progress_semantics,
            "title_template": self.title_template,
            "columns": {k: list(v) for k, v in self.columns.items()},
            "column_rules": self.column_rules,
            "computed": self.computed,
            "config_sha256": self.config_sha256,
            "source_path": self.source_path,
        }


def _as_candidates(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if str(v).strip()]
    return [str(value)]


def load_mapping(path: str | Path) -> Mapping:
    """读 TOML 映射配置。``mapping_version`` 缺省时用配置内容哈希派生。"""
    p = Path(path).expanduser()
    if not p.is_file():
        raise MappingError(f"映射配置不存在: {p}")
    raw_bytes = p.read_bytes()
    try:
        cfg = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise MappingError(f"解析映射配置失败 {p.name}: {exc}") from exc

    if "platform" not in cfg:
        raise MappingError(f"{p.name} 缺少必填项 platform")
    try:
        platform = Platform(str(cfg["platform"]).strip().lower())
    except ValueError as exc:
        raise MappingError(f"{p.name} platform 非法: {cfg['platform']!r}") from exc

    columns_raw = cfg.get("columns") or {}
    if not isinstance(columns_raw, dict):
        raise MappingError(f"{p.name} [columns] 必须是表")
    columns = {str(k): _as_candidates(v) for k, v in columns_raw.items()}

    rules_raw = cfg.get("column_rules") or {}
    if not isinstance(rules_raw, dict):
        raise MappingError(f"{p.name} [column_rules] 必须是表")
    column_rules = {str(k): v for k, v in rules_raw.items() if isinstance(v, dict)}

    computed_raw = cfg.get("computed") or {}
    if not isinstance(computed_raw, dict):
        raise MappingError(f"{p.name} [computed] 必须是表")
    computed = {str(k): v for k, v in computed_raw.items() if isinstance(v, dict)}

    kind = str(cfg.get("kind") or "other").strip().lower()
    config_sha = hashlib.sha256(raw_bytes).hexdigest()
    mapping_version = str(cfg.get("mapping_version") or f"{kind}-{config_sha[:12]}")

    return Mapping(
        platform=platform,
        source_label=str(cfg.get("source_label") or p.name),
        kind=kind,
        mapping_version=mapping_version,
        columns=columns,
        column_rules=column_rules,
        computed=computed,
        period_field=(str(cfg["period_field"]) if cfg.get("period_field") else None),
        progress_semantics=(
            str(cfg["progress_semantics"]) if cfg.get("progress_semantics") else None
        ),
        title_template=(str(cfg["title_template"]) if cfg.get("title_template") else None),
        source_path=str(p),
        config_sha256=config_sha,
        raw=cfg,
    )


# ---------------------------------------------------------------- 值归一化


def resolve_timezone(name: str | None) -> timezone | Any:
    """IANA 时区 -> tzinfo；tzdata 缺失时对 Asia/Shanghai 退化为固定 +08:00。"""
    if not name:
        return TZ_CN
    key = str(name).strip()
    if ZoneInfo is not None:
        try:
            return ZoneInfo(key)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    offset = _FIXED_OFFSETS.get(key.lower())
    if offset is not None:
        return timezone(timedelta(hours=offset))
    return TZ_CN


def _to_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("，", "")
    if not text:
        return None
    text = text.rstrip("%％").strip()
    text = re.sub(r"(分钟|分|秒|次|个|人|小时)$", "", text).strip()
    try:
        return float(text)
    except ValueError:
        return None


def _parse_datetime(value: Any, rule: dict[str, Any]) -> str | None:
    """按配置的时区与格式列表解析，产出带偏移的 ISO 8601 字符串。"""
    tz = resolve_timezone(rule.get("timezone") or "Asia/Shanghai")

    dt: datetime | None = None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, time.min)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            dt = None
        if dt is None:
            for fmt in rule.get("formats") or []:
                try:
                    dt = datetime.strptime(text, str(fmt))
                    break
                except ValueError:
                    continue
        if dt is None:
            # 最后用项目已有的宽松解析（覆盖 epoch / 中文日期），再统一时区
            parsed = parse_datetime(text)
            if parsed is not None:
                dt = parsed
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        dt = None  # 数字不做日期猜测，避免把成绩/学号当时间
    else:
        dt = None

    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    else:
        dt = dt.astimezone(tz)
    return dt.isoformat()


def _apply_text_rules(value: Any, rule: dict[str, Any]) -> Any:
    if not isinstance(value, str):
        return value
    if rule.get("strip"):
        value = value.strip()
    replacements = rule.get("regex_replace") or []
    if isinstance(replacements, (list, tuple)):
        for pair in replacements:
            if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                continue
            pattern, repl = str(pair[0]), str(pair[1])
            try:
                value = re.sub(pattern, repl, value)
            except re.error:
                continue
    if rule.get("strip"):
        value = value.strip()
    return value


def normalize_scalar(field_name: str, value: Any, rule: dict[str, Any]) -> tuple[Any, str | None]:
    """单字段归一化。返回 ``(值, 警告)``，解析失败给 ``None`` 而不抛异常。"""
    if value is None:
        return None, None

    value = _apply_text_rules(value, rule)
    if isinstance(value, str) and not value.strip():
        return None, None

    fmt = str(rule.get("format") or "").lower()
    if fmt == "datetime":
        parsed = _parse_datetime(value, rule)
        if parsed is None:
            return None, f"{field_name}: 无法解析时间 {value!r}，已置空"
        return parsed, None

    kind = str(rule.get("type") or "").lower()
    if kind in ("float", "number", "decimal"):
        number = _to_number(value)
        if number is None:
            return None, f"{field_name}: 无法解析为数值 {value!r}，已置空"
        return number, None
    if kind in ("int", "integer"):
        number = _to_number(value)
        if number is None:
            return None, f"{field_name}: 无法解析为整数 {value!r}，已置空"
        return int(number), None
    if kind in ("str", "string", "text"):
        return str(value).strip(), None

    return value, None


# ---------------------------------------------------------------- 进度口径


def to_ratio(value: Any, rule: dict[str, Any]) -> tuple[float | None, bool, str | None]:
    """把原始进度值归一为 0–1。

    返回 ``(ratio, assumed, note)``。``assumed`` 表示该值靠取值范围推断，
    不是配置或 ``%`` 号明确告诉我们的。
    """
    if value is None:
        return None, False, None

    explicit_percent = False
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None, False, None
        explicit_percent = text.endswith("%") or text.endswith("％")
    number = _to_number(value)
    if number is None:
        return None, False, f"进度无法解析: {value!r}"

    unit = str(rule.get("unit") or "auto").strip().lower()
    note: str | None = None
    assumed = False

    if explicit_percent:
        ratio = number / 100.0
    elif unit in ("percent", "pct", "%", "0-100"):
        if 0.0 <= number <= 1.0:
            # 配置说百分比，但取值落在比例区间：不二次放大，并标记推断。
            ratio, assumed = number, True
            note = "unit=percent 但取值在 0–1 内，按已是比例处理"
        else:
            ratio = number / 100.0
    elif unit in ("ratio", "fraction", "proportion", "0-1"):
        ratio = number
    else:  # auto / 未配置：纯靠取值范围
        if 0.0 <= number <= 1.0:
            ratio = number
        else:
            ratio = number / 100.0
        assumed = True
        note = "unit=auto，按取值范围启发式判断"

    if ratio < 0.0:
        ratio = 0.0
        note = (note + "；" if note else "") + "负值裁剪为 0"
    elif ratio > 1.0:
        ratio = 1.0
        note = (note + "；" if note else "") + f"超过 100% 裁剪为 1（原值 {number}）"

    return ratio, assumed, note


def _sum_terms(row: dict[str, Any], terms: Any) -> tuple[float | None, bool]:
    """对若干列求和。term 可以是列名，也可以是候选列名列表。

    返回 ``(和, 是否至少命中一列)``。
    """
    if terms is None:
        return None, False
    if isinstance(terms, (str, int)):
        terms = [terms]
    if not isinstance(terms, (list, tuple)):
        return None, False

    total = 0.0
    hit = False
    for term in terms:
        candidates = _as_candidates(term)
        if not candidates:
            continue
        value, _ = _pick(row, candidates)
        number = _to_number(value)
        if number is None:
            continue
        total += number
        hit = True
    return (total if hit else None), hit


def _computed_ratio(
    row: dict[str, Any], mapping: Mapping, name: str
) -> tuple[float | None, float | None, float | None, str | None]:
    spec = mapping.computed.get(name)
    if not isinstance(spec, dict):
        return None, None, None, f"computed 规则 {name!r} 未定义"
    numerator, num_hit = _sum_terms(row, spec.get("numerator"))
    denominator, den_hit = _sum_terms(row, spec.get("denominator"))
    if not num_hit or not den_hit:
        return None, numerator, denominator, f"computed {name!r} 分子/分母列缺失"
    if denominator is None or denominator == 0:
        return None, numerator, denominator, f"computed {name!r} 分母为 0"
    ratio = numerator / denominator  # type: ignore[operator]
    if ratio < 0.0:
        ratio = 0.0
    elif ratio > 1.0:
        ratio = 1.0
    return ratio, numerator, denominator, None


# ---------------------------------------------------------------- 行映射


def _pick(row: dict[str, Any], candidates: list[str]) -> tuple[Any, str | None]:
    for name in candidates:
        if name not in row:
            continue
        value = row[name]
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value, name
    return None, None


def _render_template(template: str, row: dict[str, Any]) -> str | None:
    def repl(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        value = row.get(key)
        if value is None:
            return ""
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return str(value).strip()

    text = re.sub(r"\{([^{}]+)\}", repl, template)
    text = re.sub(r"\s+", " ", text).strip()
    if "·" in text:
        parts = [p.strip() for p in text.split("·")]
        text = " · ".join(p for p in parts if p)
    return text.strip(" ·-|/,;") or None


@dataclass
class CanonicalResult:
    rows: list[dict[str, Any]]
    warnings: list[str] = field(default_factory=list)
    assumed_progress_rows: int = 0
    missing_columns: list[str] = field(default_factory=list)

    @property
    def row_count(self) -> int:
        return len(self.rows)


def _aggregate_warnings(raw: list[str], limit: int = 50) -> list[str]:
    """同名告警合并计数并限流，避免一万行导出刷出十万条 warning。"""
    counts: dict[str, int] = {}
    for message in raw:
        counts[message] = counts.get(message, 0) + 1
    aggregated = [
        f"{message}（{count} 行）" if count > 1 else message
        for message, count in counts.items()
    ]
    if len(aggregated) > limit:
        extra = len(aggregated) - limit
        aggregated = aggregated[:limit] + [f"…另有 {extra} 类告警未展示"]
    return aggregated


def canonicalize(table: Any, mapping: Mapping) -> CanonicalResult:
    """``Table`` -> canonical 行 + 告警。见 :func:`to_canonical_rows`。"""
    headers = set(table.headers)
    warnings: list[str] = []
    missing: list[str] = []

    for field_name, candidates in mapping.columns.items():
        if field_name in _PROGRESS_FIELDS:
            if field_name == "progress" and mapping.rule("progress").get("computed"):
                continue
        if candidates and not any(c in headers for c in candidates):
            # title 可以由 title_template 提供，不算缺列
            if field_name == "title" and mapping.title_template:
                continue
            missing.append(field_name)

    if mapping.period_field and mapping.period_field not in headers:
        missing.append(f"period({mapping.period_field})")

    if missing:
        warnings.append(
            "以下字段的候选列在文件里都不存在，可能导出模板已变更: "
            + ", ".join(missing)
        )

    computed_name = str(mapping.rule("progress").get("computed") or "").strip()
    progress_rule = mapping.rule("progress")
    assumed_rows = 0
    rows: list[dict[str, Any]] = []

    for raw_row in table.rows:
        canon: dict[str, Any] = {}

        for field_name, candidates in mapping.columns.items():
            if field_name in _PROGRESS_FIELDS:
                continue
            value, _col = _pick(raw_row, candidates)
            if field_name == "due_at" and value is not None:
                canon["due_at_raw"] = str(value).strip()
            normalized, warn = normalize_scalar(field_name, value, mapping.rule(field_name))
            if warn:
                warnings.append(warn)
            canon[field_name] = normalized

        if mapping.period_field:
            period_value, _ = _pick(raw_row, [mapping.period_field])
            canon["period"] = str(period_value).strip() if period_value is not None else None

        if mapping.title_template:
            rendered = _render_template(mapping.title_template, raw_row)
            if rendered:
                canon["title"] = rendered

        if computed_name:
            ratio, numerator, denominator, warn = _computed_ratio(
                raw_row, mapping, computed_name
            )
            if warn:
                warnings.append(warn)
            canon["progress"] = ratio
            canon["progress_numerator"] = numerator
            canon["progress_denominator"] = denominator
            canon["progress_unit_assumed"] = False
            if numerator is not None and denominator is not None:
                canon["raw_metric"] = f"{numerator:g}/{denominator:g}"
        else:
            raw_progress, _ = _pick(raw_row, mapping.columns.get("progress", []))
            ratio, assumed, note = to_ratio(raw_progress, progress_rule)
            canon["progress"] = ratio
            canon["progress_unit_assumed"] = bool(assumed)
            if assumed:
                assumed_rows += 1
            if note:
                warnings.append(f"progress: {note}（值={raw_progress!r}）")
            raw_metric, _ = _pick(raw_row, mapping.columns.get("raw_metric", []))
            canon["raw_metric"] = raw_metric if raw_metric is not None else raw_progress

        if _is_empty_row(canon):
            continue
        rows.append(canon)

    if assumed_rows:
        warnings.append(
            f"{assumed_rows} 行进度单位靠取值范围推断（progress_unit_assumed），"
            "已记入 ImportRun notes，口径见 progress_semantics"
        )

    return CanonicalResult(
        rows=rows,
        warnings=_aggregate_warnings(warnings),
        assumed_progress_rows=assumed_rows,
        missing_columns=missing,
    )


def _is_empty_row(canon: dict[str, Any]) -> bool:
    core = ("title", "course", "due_at", "student", "score", "progress")
    if canon.get("period") is not None or canon.get("due_at_raw") is not None:
        return False
    return all(canon.get(k) is None for k in core)


def to_canonical_rows(table: Any, mapping: Mapping) -> list[dict[str, Any]]:
    """``Table`` -> canonical 字段字典列表。

    字段键：``title / course / due_at / due_at_raw / student / score /
    progress / raw_metric / period`` 以及配置里出现的其它列
    （如 ``status`` / ``signed_at``）。``progress`` 恒为 0–1。
    """
    return canonicalize(table, mapping).rows


# ---------------------------------------------------------------- 抽取器


class CanonicalRowExtractor:
    """把 canonical payload 直通成 :class:`Item`。

    不复用 ``PassthroughExtractor`` 的取值键，因为 canonical 行用的是
    ``course`` / ``student`` / ``progress`` 这类归一化键名；但输出契约一致
    （``extract(RawEvent) -> Item``，含 sources 与可回溯 excerpt/span）。
    """

    extractor_name = "canonical_row"

    structured_confidence = 0.9

    _LABELS = {
        "student": "学生",
        "course": "课程",
        "period": "学期",
        "status": "状态",
        "signed_at": "签到时间",
        "study_minutes": "学习时长(分钟)",
    }

    def course_hint(self, raw: RawEvent) -> str | None:
        payload = raw.payload or {}
        return stringify(payload.get("course"))

    def extract(self, raw: RawEvent) -> Item:
        payload = raw.payload or {}

        title = stringify(payload.get("title"))
        course = stringify(payload.get("course"))
        student = stringify(payload.get("student"))
        if not title:
            if course and student:
                title = f"{course} · {student}"
            elif course:
                title = course
            else:
                title = f"{raw.event_type}:{raw.external_id}"

        body_raw = self._body(payload)
        excerpt = body_raw[:EXCERPT_LIMIT] if body_raw else None
        span = f"0:{len(excerpt)}" if excerpt else None

        return Item(
            id=item_id_for(raw),
            kind=resolve_kind(raw.event_type, payload),
            title=title,
            body_raw=body_raw,
            due_at=parse_datetime(payload.get("due_at")),
            due_expr_raw=stringify(payload.get("due_at_raw")),
            start_at=parse_datetime(payload.get("start_at")),
            confidence=self.structured_confidence,
            requires_confirmation=False,
            sources=[build_source(raw, excerpt=excerpt, span=span, payload=payload)],
        )

    def _body(self, payload: dict[str, Any]) -> str | None:
        parts: list[str] = []
        for key, label in self._LABELS.items():
            value = payload.get(key)
            if value is None or value == "":
                continue
            parts.append(f"{label}: {value}")

        score = payload.get("score")
        if score is not None:
            parts.append(f"成绩: {score}")

        progress = payload.get("progress")
        if isinstance(progress, (int, float)):
            parts.append(f"进度: {float(progress):.1%}")
        elif progress is not None:
            parts.append(f"进度: {progress}")

        raw_metric = payload.get("raw_metric")
        if raw_metric is not None and str(raw_metric) != "":
            parts.append(f"原始指标: {raw_metric}")

        return "；".join(parts) or None


__all__ = [
    "CanonicalResult",
    "CanonicalRowExtractor",
    "Mapping",
    "MappingError",
    "canonicalize",
    "load_mapping",
    "normalize_scalar",
    "resolve_timezone",
    "to_canonical_rows",
    "to_ratio",
]
