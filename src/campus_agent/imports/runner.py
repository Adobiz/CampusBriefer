"""批量导入流程编排：导出文件 -> canonical 行 -> RawEvent -> ingest。

职责边界：

- 读文件、算 sha256、批次幂等（同一 ``(platform, source_label, file_sha256, period)``
  不重复导入）。
- 按 TOML 配置做列映射与口径归一，组装 ``RawEvent``（``source_tier=EXPORT``）。
- 调用现有 :func:`campus_agent.ingest.ingest_events` 复用硬键幂等 / 软键去重 /
  冲突检测，不重写摄取逻辑。
- 写 ``import_runs`` 批次与 ``audit_log``（``action="import"``）。

批次幂等：批次键 = ``(platform, source_label, file_sha256, period,
mapping_version)``，通过 :meth:`Store.find_import_run` 查询；``period`` 为空时
退化为 ``(platform, source_label, file_sha256)``。口径版本不同的两次导入不会
被当作同一批次。即使查询失效，``external_id`` 由「文件 sha + 行号 + 标题哈希」
派生，同一文件重放仍会被摄取层的硬键幂等挡住，不会产生重复 Item。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..ingest import IngestStats, ingest_events
from ..models import Platform, RawEvent, SourceTier, content_hash, utcnow
from ..store import Store
from .mapping import CanonicalRowExtractor, Mapping, canonicalize, load_mapping
from .reader import Table, read_table

#: 同一文件哈希 + 行号 + 标题 -> 稳定 external_id 的命名空间前缀。
EXTERNAL_ID_PREFIX = "exp"


@dataclass
class ImportResult:
    import_run_id: str | None
    rows_read: int
    items_created: int
    items_updated: int
    skipped_duplicates: int
    warnings: list[str] = field(default_factory=list)
    mapping_version: str | None = None
    period: str | None = None
    dry_run: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "import_run_id": self.import_run_id,
            "rows_read": self.rows_read,
            "items_created": self.items_created,
            "items_updated": self.items_updated,
            "skipped_duplicates": self.skipped_duplicates,
            "warnings": list(self.warnings),
            "mapping_version": self.mapping_version,
            "period": self.period,
            "dry_run": self.dry_run,
        }


def external_id_for(file_sha256: str, row_no: int, title: str | None) -> str:
    """稳定 external_id：同文件同一行永远得到同一个 id。"""
    digest = content_hash(title or "")[:8]
    return f"{EXTERNAL_ID_PREFIX}_{file_sha256[:8]}_{row_no:04d}_{digest}"


class ImportRunner:
    """配置驱动的导入器。无状态，可复用；``extractor`` 可注入。"""

    def __init__(self, extractor: Any | None = None) -> None:
        self.extractor = extractor or CanonicalRowExtractor()

    async def run(
        self,
        store: Store,
        mapping_path: str | Path,
        file_path: str | Path,
        *,
        dry_run: bool = False,
        exporter: str | None = None,
    ) -> ImportResult:
        mapping = load_mapping(mapping_path)
        table = read_table(file_path)
        rows_read = table.row_count

        warnings: list[str] = []
        if rows_read == 0:
            warnings.append("文件没有数据行（仅有表头或为空表）")

        # ---- 批次幂等：先按 period_field 轻量取 period，再查 import_runs ----
        # 批次键 = (platform, source_label, file_sha256, period, mapping_version)。
        # period 为空时退化为 (platform, source_label, file_sha256)。
        period = _read_period(table, mapping)
        same_version, latest = _find_prior_import(
            store,
            platform=mapping.platform,
            source_label=mapping.source_label,
            file_sha256=table.file_sha256,
            period=period,
            mapping_version=mapping.mapping_version,
        )
        if same_version is not None:
            warnings.append(
                f"该批次已导入（import_run_id={same_version['id']}，"
                f"row_count={same_version['row_count']}，"
                f"mapping_version={same_version['mapping_version']}），跳过重复导入"
            )
            if period is None:
                warnings.append(
                    "period 为空，批次按 platform + source_label + file_sha256 判定"
                )
            return ImportResult(
                import_run_id=same_version["id"],
                rows_read=rows_read,
                items_created=0,
                items_updated=0,
                skipped_duplicates=rows_read,
                warnings=warnings,
                mapping_version=mapping.mapping_version,
                period=period,
                dry_run=dry_run,
            )

        # 同一文件、不同口径：不跳过批次，但要显式说明这是「新口径重导」。
        remapped_from: str | None = None
        if (
            latest is not None
            and int(latest.get("row_count") or 0) > 0
            and _norm(latest.get("mapping_version")) != _norm(mapping.mapping_version)
        ):
            remapped_from = str(latest.get("mapping_version") or "") or None
            warnings.append(
                f"同一文件在新口径下重新导入（旧批次 {latest.get('id')} 使用 "
                f"mapping_version={remapped_from}，当前 {mapping.mapping_version}）"
            )

        # ---- 列映射 + 口径归一 ----
        canonical = canonicalize(table, mapping)
        warnings.extend(canonical.warnings)
        if period is None:
            period = _pick_period(canonical.rows)

        # ---- canonical 行 -> RawEvent ----
        fetched_at = utcnow()
        events = [
            self._build_event(mapping, table, row, index, fetched_at)
            for index, row in enumerate(canonical.rows, start=1)
        ]

        # ---- 复用现有摄取管道 ----
        stats: IngestStats = await ingest_events(
            store, events, self.extractor, dry_run=dry_run
        )
        if stats.skipped:
            warnings.append(f"{stats.skipped} 行被摄取层跳过（抽取失败或 external_id 为空）")

        result = ImportResult(
            import_run_id=None,
            rows_read=rows_read,
            items_created=stats.new_items,
            items_updated=stats.updated_items,
            skipped_duplicates=stats.duplicates,
            warnings=warnings,
            mapping_version=mapping.mapping_version,
            period=period,
            dry_run=dry_run,
        )

        if dry_run:
            return result

        # ---- 批次 + 审计（append-only）----
        period_start, period_end = _period_bounds(mapping, period)
        imported_count = stats.new_items + stats.updated_items
        notes = _build_notes(
            mapping=mapping,
            period=period,
            rows_read=rows_read,
            stats=stats,
            assumed_rows=canonical.assumed_progress_rows,
            warnings=warnings,
            table=table,
            exporter=exporter,
            remapped_from=remapped_from,
        )
        mapping_payload = mapping.as_dict()
        mapping_payload.update(
            {
                "file_sha256": table.file_sha256,
                "file_name": table.file_name,
                "file_path": table.source_path,
                "period": period,
                "exporter": exporter,
                "imported_count": imported_count,
                "assumed_progress_rows": canonical.assumed_progress_rows,
                "warnings": list(warnings),
            }
        )

        run_id = store.record_import_run(
            mapping.platform,
            mapping.source_label,
            period_start=period_start,
            period_end=period_end,
            row_count=rows_read,
            mapping=mapping_payload,
            notes=notes,
            file_sha256=table.file_sha256,
            mapping_version=mapping.mapping_version,
            imported_count=imported_count,
            period=period,
        )
        store.audit(
            "import",
            "import_run",
            run_id,
            detail={
                "platform": mapping.platform.value,
                "source_label": mapping.source_label,
                "mapping_version": mapping.mapping_version,
                "period": period,
                "file_sha256": table.file_sha256,
                "file_name": table.file_name,
                "exporter": exporter,
                "row_count": rows_read,
                "imported_count": imported_count,
                "items_created": stats.new_items,
                "items_updated": stats.updated_items,
                "assumed_progress_rows": canonical.assumed_progress_rows,
                "remapped_from": remapped_from,
            },
        )

        result.import_run_id = run_id
        return result

    # -- 内部 -----------------------------------------------------

    def _build_event(
        self,
        mapping: Mapping,
        table: Table,
        row: dict[str, Any],
        row_no: int,
        fetched_at: datetime,
    ) -> RawEvent:
        payload = {k: v for k, v in row.items()}
        payload.update(
            {
                # 让 resolve_kind 能按配置的 kind 定 ItemKind
                "type": mapping.kind,
                # 来源证据类型：导出文件
                "evidence_type": "export",
                "source_label": mapping.source_label,
                "mapping_version": mapping.mapping_version,
                "progress_semantics": mapping.progress_semantics,
                "row_number": row_no,
                "file_sha256": table.file_sha256,
                "file_name": table.file_name,
            }
        )
        return RawEvent(
            platform=mapping.platform,
            event_type=mapping.kind,
            external_id=external_id_for(table.file_sha256, row_no, row.get("title")),
            occurred_at=fetched_at,
            fetched_at=fetched_at,
            payload=payload,
            raw_ref=f"{table.source_path}#row={row_no}",
            source_tier=SourceTier.EXPORT,
        )


# ---------------------------------------------------------------- 批次台账


def _norm(value: Any) -> Any:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _same_batch(
    run: dict[str, Any] | None,
    *,
    source_label: str,
    file_sha256: str,
    period: str | None,
    mapping_version: str,
) -> dict[str, Any] | None:
    """判断一条 import_runs 记录是否与本次导入同批次（含口径版本）。"""
    if not isinstance(run, dict):
        return None
    if _norm(run.get("source_label")) != _norm(source_label):
        return None
    if run.get("file_sha256") != file_sha256:
        return None
    # period 为空时按文件哈希判定，不比较 period（见 docs §4）。
    if period is not None and _norm(run.get("period")) != _norm(period):
        return None
    if _norm(run.get("mapping_version")) != _norm(mapping_version):
        return None
    row_count = int(run.get("row_count") or 0)
    if row_count <= 0:
        return None
    return {
        "id": run.get("id"),
        "row_count": row_count,
        "mapping_version": run.get("mapping_version"),
        "period": run.get("period"),
    }


def _find_prior_import(
    store: Store,
    *,
    platform: Platform,
    source_label: str,
    file_sha256: str,
    period: str | None,
    mapping_version: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """返回 ``(同版本既有批次, 该文件最近一次批次)``。

    批次键 = ``(platform, source_label, file_sha256, period, mapping_version)``。
    主查询走 :meth:`Store.find_import_run`；它没有 ``mapping_version`` 过滤参数，
    因此当最近一批属于别的口径时，再用 :meth:`Store.list_import_runs` 精确找一次
    同版本批次，避免 ``v1 -> v2 -> v1`` 把 v1 重复登记。
    """
    latest = store.find_import_run(
        platform,
        source_label=source_label,
        file_sha256=file_sha256,
        period=period,
    )
    same = _same_batch(
        latest,
        source_label=source_label,
        file_sha256=file_sha256,
        period=period,
        mapping_version=mapping_version,
    )
    if same is not None:
        return same, latest

    for candidate in store.list_import_runs(platform, limit=500):
        same = _same_batch(
            candidate,
            source_label=source_label,
            file_sha256=file_sha256,
            period=period,
            mapping_version=mapping_version,
        )
        if same is not None:
            return same, latest

    return None, latest


def _read_period(table: Table, mapping: Mapping) -> str | None:
    """轻量取 period：不跑完整映射，直接从 period_field 列取首个非空值。"""
    if not mapping.period_field:
        return None
    for value in table.column(mapping.period_field):
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def _pick_period(rows: list[dict[str, Any]]) -> str | None:
    for row in rows:
        value = row.get("period")
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def _as_date(text: Any) -> str | None:
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _period_bounds(mapping: Mapping, period: str | None) -> tuple[str | None, str | None]:
    """批次起止时间：优先配置里的显式值，其次解析 period 的区间写法。"""
    start = _as_date(mapping.raw.get("period_start"))
    end = _as_date(mapping.raw.get("period_end"))
    if start or end:
        return start, end
    if not period:
        return None, None
    for sep in ("~", "至", " - ", "—"):
        if sep in period:
            left, _, right = period.partition(sep)
            return _as_date(left), _as_date(right)
    return None, None


def _build_notes(
    *,
    mapping: Mapping,
    period: str | None,
    rows_read: int,
    stats: IngestStats,
    assumed_rows: int,
    warnings: list[str],
    table: Table,
    exporter: str | None = None,
    remapped_from: str | None = None,
) -> str:
    parts = [
        f"mapping_version={mapping.mapping_version}",
        f"file={table.file_name}",
        f"file_sha256={table.file_sha256[:16]}…",
        f"rows={rows_read}",
        f"created={stats.new_items}",
        f"updated={stats.updated_items}",
        f"duplicates={stats.duplicates}",
    ]
    if exporter:
        parts.append(f"exporter={exporter}")
    if period:
        parts.append(f"period={period}")
    else:
        parts.append(
            "period 为空：批次按 platform + source_label + 文件哈希(file_sha256) 判定"
        )
    if remapped_from:
        parts.append(f"同一文件在新口径下重新导入（旧 mapping_version={remapped_from}）")
    if mapping.progress_semantics:
        parts.append(f"progress_semantics={mapping.progress_semantics}")
    if assumed_rows:
        parts.append(f"progress_unit_assumed_rows={assumed_rows}")
    note = "; ".join(parts)
    if warnings:
        joined = " | ".join(warnings[:10])
        if len(warnings) > 10:
            joined += f" | …(+{len(warnings) - 10})"
        note += "; warnings=" + joined
    return note


__all__ = [
    "EXTERNAL_ID_PREFIX",
    "ImportResult",
    "ImportRunner",
    "external_id_for",
]
