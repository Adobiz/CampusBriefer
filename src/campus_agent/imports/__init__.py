"""批量供数源导入管线（CSV/XLSX -> canonical 行 -> RawEvent -> ingest）。

超星学习通、智慧树/知到、云班课（蓝墨）没有对外读接口，唯一官方数据出口是
机构后台导出的 Excel/CSV。本包把「导出文件」建模为批量供数源：

- :mod:`campus_agent.imports.reader`  文件读取（csv + xlsx）
- :mod:`campus_agent.imports.mapping` 配置驱动的列映射 + 口径归一
- :mod:`campus_agent.imports.runner`  批次幂等与摄取编排

详细规范见 ``docs/IMPORT-PIPELINE.md``。
"""

from __future__ import annotations

from .mapping import (
    CanonicalResult,
    CanonicalRowExtractor,
    Mapping,
    MappingError,
    canonicalize,
    load_mapping,
    to_canonical_rows,
    to_ratio,
)
from .reader import Table, TableReadError, file_sha256, read_table
from .runner import ImportResult, ImportRunner, external_id_for

__all__ = [
    "CanonicalResult",
    "CanonicalRowExtractor",
    "ImportResult",
    "ImportRunner",
    "Mapping",
    "MappingError",
    "Table",
    "TableReadError",
    "canonicalize",
    "external_id_for",
    "file_sha256",
    "load_mapping",
    "read_table",
    "to_canonical_rows",
    "to_ratio",
]
