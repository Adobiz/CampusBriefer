"""批量供数源文件读取：``.csv`` / ``.xlsx`` -> :class:`Table`。

本模块是「导出文件 → 字段映射」之间的第一道关口，只做机械读取，
不做任何业务映射、口径判断或类型猜测：

- CSV 依次尝试 ``utf-8-sig`` / ``gbk`` / ``utf-8`` 解码（国内教务导出常见 GBK）。
- XLSX 用 ``openpyxl`` 的 ``read_only=True, data_only=True``（只读、取公式结果）。
- 首行作表头；空单元格统一为 ``None``；数值保持原类型（xlsx 的 int/float/datetime 不转字符串）。
- 整文件 ``sha256`` 与文件名一起返回，作为批次幂等与回溯的物理锚点。
"""

from __future__ import annotations

import csv
import hashlib
import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: CSV 解码顺序。utf-8-sig 兼容无 BOM 的 utf-8，所以放第一位。
CSV_ENCODINGS: tuple[str, ...] = ("utf-8-sig", "gbk", "utf-8")

#: 支持的后缀。``.xls``（老二进制格式）不在 openpyxl 能力范围内，显式拒绝。
CSV_SUFFIXES = {".csv", ".tsv", ".txt"}
XLSX_SUFFIXES = {".xlsx", ".xlsm"}


class TableReadError(RuntimeError):
    """文件读不了（后缀不支持、全部编码失败、工作簿损坏等）。"""


@dataclass
class Table:
    """一张二维表 + 文件身份。

    ``rows`` 里的键是表头原文（已 strip），值保持原始类型；空单元格是 ``None``。
    """

    headers: list[str]
    rows: list[dict[str, Any]]
    source_path: str
    file_sha256: str
    file_name: str | None = None
    encoding: str | None = None
    sheet_name: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def row_count(self) -> int:
        return len(self.rows)

    def column(self, name: str) -> list[Any]:
        return [row.get(name) for row in self.rows]

    def has_column(self, name: str) -> bool:
        return name in self.headers


def file_sha256(path: str | Path) -> str:
    """整文件 sha256（不做任何解码，字节级）。"""
    h = hashlib.sha256()
    with open(Path(path).expanduser(), "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_table(path: str | Path) -> Table:
    """读 CSV / XLSX 为 :class:`Table`。

    抛 :class:`TableReadError` 表示文件层失败；行级脏数据不在这里拦，
    留给 mapping 层按规则处理。
    """
    p = Path(path).expanduser()
    if not p.is_file():
        raise TableReadError(f"文件不存在: {p}")

    suffix = p.suffix.lower()
    raw = p.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()

    if suffix in CSV_SUFFIXES:
        return _read_csv(raw, p, digest)
    if suffix in XLSX_SUFFIXES:
        return _read_xlsx(p, digest)
    raise TableReadError(
        f"不支持的文件类型 {suffix!r}；只支持 {sorted(CSV_SUFFIXES | XLSX_SUFFIXES)}"
    )


# ---------------------------------------------------------------- CSV


def _decode_csv(raw: bytes) -> tuple[str, str]:
    errors: list[str] = []
    for enc in CSV_ENCODINGS:
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError as exc:  # 试下一个编码
            errors.append(f"{enc}: {exc.reason}")
    raise TableReadError("CSV 解码失败（已尝试 " + ", ".join(CSV_ENCODINGS) + "）: " + "; ".join(errors))


def _sniff_delimiter(text: str) -> str:
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
        return dialect.delimiter
    except csv.Error:
        return ","


def _read_csv(raw: bytes, path: Path, digest: str) -> Table:
    text, encoding = _decode_csv(raw)
    delimiter = _sniff_delimiter(text)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)

    header_row: list[str] | None = None
    rows: list[dict[str, Any]] = []
    headers: list[str] = []

    for cells in reader:
        if header_row is None:
            header_row = cells
            headers = _clean_headers(header_row)
            continue
        if _is_blank(cells):
            continue
        rows.append(_row_dict(headers, cells))

    if header_row is None:
        return Table(
            headers=[],
            rows=[],
            source_path=str(path),
            file_sha256=digest,
            file_name=path.name,
            encoding=encoding,
        )

    return Table(
        headers=headers,
        rows=rows,
        source_path=str(path),
        file_sha256=digest,
        file_name=path.name,
        encoding=encoding,
        extra={"delimiter": delimiter},
    )


# ---------------------------------------------------------------- XLSX


def _read_xlsx(path: Path, digest: str) -> Table:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - 环境已装
        raise TableReadError("读取 .xlsx 需要 openpyxl") from exc

    try:
        wb = load_workbook(filename=str(path), read_only=True, data_only=True)
    except Exception as exc:  # 损坏的工作簿
        raise TableReadError(f"打不开工作簿 {path.name}: {exc!r}") from exc

    try:
        if not wb.worksheets:
            raise TableReadError(f"工作簿没有工作表: {path.name}")
        ws = wb.worksheets[0]

        headers: list[str] = []
        rows: list[dict[str, Any]] = []
        header_seen = False

        for values in ws.iter_rows(values_only=True):
            if not header_seen:
                headers = _clean_headers(list(values))
                header_seen = True
                continue
            if _is_blank(values):
                continue
            rows.append(_row_dict(headers, list(values)))

        return Table(
            headers=headers,
            rows=rows,
            source_path=str(path),
            file_sha256=digest,
            file_name=path.name,
            sheet_name=ws.title,
        )
    finally:
        wb.close()


# ---------------------------------------------------------------- 共用小工具


def _clean_headers(cells: list[Any]) -> list[str]:
    """表头去 BOM/空白；空表头补 ``列N``；重名追加 ``__2``。"""
    out: list[str] = []
    seen: dict[str, int] = {}
    for i, cell in enumerate(cells):
        text = "" if cell is None else str(cell).replace("\ufeff", "").strip()
        if not text:
            text = f"列{i + 1}"
        count = seen.get(text, 0) + 1
        seen[text] = count
        out.append(text if count == 1 else f"{text}__{count}")
    return out


def _is_blank(cells: Any) -> bool:
    for cell in cells:
        if cell is None:
            continue
        if isinstance(cell, str) and not cell.strip():
            continue
        return False
    return True


def _row_dict(headers: list[str], cells: list[Any]) -> dict[str, Any]:
    row: dict[str, Any] = {}
    for i, name in enumerate(headers):
        value = cells[i] if i < len(cells) else None
        if isinstance(value, str) and not value.strip():
            value = None
        row[name] = value
    return row


__all__ = [
    "CSV_ENCODINGS",
    "Table",
    "TableReadError",
    "file_sha256",
    "read_table",
]
