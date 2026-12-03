#!/usr/bin/env python3
"""批量导入管线测试（CSV/XLSX 读取、列映射、口径归一、批次/行级幂等、审计）。

运行方式（本仓库没装 pytest，直接跑）::

    cd /Users/wxc/campus-agent
    PYTHONPATH=src python3 tests/test_imports.py

也兼容 ``python3 -m pytest tests/test_imports.py -q``（只用 plain assert）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sys
import tempfile
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from openpyxl import Workbook  # noqa: E402

from campus_agent.imports import (  # noqa: E402
    ImportRunner,
    Table,
    load_mapping,
    read_table,
    to_canonical_rows,
    to_ratio,
)
from campus_agent.models import Platform  # noqa: E402
from campus_agent.store import Store  # noqa: E402

CONFIG_DIR = ROOT / "config" / "mappings"
XXT = CONFIG_DIR / "xxt_homework.example.toml"
ZHIDAO = CONFIG_DIR / "zhidao_progress.example.toml"
YBK = CONFIG_DIR / "ybk_attendance.example.toml"


# ---------------------------------------------------------------- 工具


def make_table(headers: list[str], rows: list[dict], sha: str = "0" * 64) -> Table:
    return Table(
        headers=list(headers),
        rows=list(rows),
        source_path="<memory>",
        file_sha256=sha,
    )


def write_bytes(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def write_text(path: Path, text: str, encoding: str = "utf-8-sig") -> Path:
    return write_bytes(path, text.encode(encoding))


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


XXT_CSV = (
    "学期,作业名称,课程名称,截止时间,学号,任务点完成率,成绩\n"
    "2026-2027-1,第1章作业,数据结构,2026-09-05 23:59,20230101,85.5,88\n"
    "2026-2027-1,第2章作业,数据结构,2026-09-12 23:59,20230101,70,90\n"
    "2026-2027-1,第3章作业,数据结构,2026-09-19 23:59,20230102,60,80\n"
)


def fresh_store(tmpdir: str, name: str) -> Store:
    return Store(os.path.join(tmpdir, f"{name}.db"))


# ---------------------------------------------------------------- 1. CSV 读取


def test_csv_encoding_and_sha(tmpdir):
    print("  [1] CSV：utf-8-sig 与 gbk 都能读，sha256 稳定")

    utf = write_text(Path(tmpdir) / "utf8.csv", XXT_CSV, "utf-8-sig")
    t_utf = read_table(utf)
    assert t_utf.headers[0] == "学期", t_utf.headers
    assert t_utf.rows[0]["作业名称"] == "第1章作业"
    assert t_utf.rows[0]["学号"] == "20230101"
    assert t_utf.encoding == "utf-8-sig", t_utf.encoding
    assert t_utf.file_sha256 == sha256_of(utf)
    assert read_table(utf).file_sha256 == t_utf.file_sha256, "sha256 必须稳定"

    gbk = write_bytes(Path(tmpdir) / "gbk.csv", XXT_CSV.encode("gbk"))
    t_gbk = read_table(gbk)
    assert t_gbk.encoding == "gbk", f"encoding={t_gbk.encoding}"
    assert t_gbk.rows[0]["作业名称"] == "第1章作业", t_gbk.rows[0]
    assert t_gbk.headers == t_utf.headers
    assert t_gbk.file_sha256 == sha256_of(gbk)

    print(f"      utf8={t_utf.row_count}行/{t_utf.encoding} "
          f"gbk={t_gbk.row_count}行/{t_gbk.encoding} sha={t_utf.file_sha256[:12]}…")


# ---------------------------------------------------------------- 2. xlsx


def test_xlsx_roundtrip_and_import(tmpdir):
    print("  [2] XLSX：openpyxl 生成真实文件 -> 读取 -> 走完导入")

    path = Path(tmpdir) / "超星作业导出.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "作业统计"
    ws.append(["学期", "作业名称", "课程名称", "截止时间", "学号", "任务点完成率", "成绩"])
    ws.append(["2026-2027-1", "第1章作业", "数据结构", "2026-09-05 23:59", "20230101", 85.5, 88.0])
    ws.append(["2026-2027-1", "第2章作业", "数据结构", "2026-09-12 23:59", "20230102", 70, 90])
    wb.save(path)

    table = read_table(path)
    assert table.sheet_name == "作业统计", table.sheet_name
    assert table.headers[1] == "作业名称", table.headers
    assert table.row_count == 2, table.row_count
    assert table.rows[0]["任务点完成率"] == 85.5
    assert isinstance(table.rows[0]["任务点完成率"], float), "数值应保持原类型"
    assert table.file_sha256 == sha256_of(path)
    assert read_table(path).file_sha256 == table.file_sha256

    db_path = Path(tmpdir) / "xlsx.db"
    with Store(db_path) as store:
        result = asyncio.run(ImportRunner().run(store, XXT, path))
        assert result.rows_read == 2, result.rows_read
        assert result.items_created == 2, result.as_dict()
        assert store.count_items() == 2

    print(f"      sheet={table.sheet_name} rows={table.row_count} "
          f"created={result.items_created} sha={table.file_sha256[:12]}…")


# ---------------------------------------------------------------- 3. 列映射


def test_column_mapping_multi_candidate_and_rules(tmpdir):
    print("  [3] 列映射：多候选列名按顺序命中，strip + regex_replace 生效")

    mapping = load_mapping(XXT)

    # 同时存在「作业名称」与「作业标题」：按配置顺序应取「作业名称」。
    rows = to_canonical_rows(
        make_table(
            ["作业名称", "作业标题", "课程", "截止时间", "成绩", "任务点完成率"],
            [
                {
                    "作业名称": "  第 1  章 作业 ",
                    "作业标题": "不该被选中",
                    "课程": "数据结构",
                    "截止时间": "2026-09-05 23:59",
                    "成绩": "88.5",
                    "任务点完成率": 85.5,
                }
            ],
        ),
        mapping,
    )
    assert len(rows) == 1, len(rows)
    row = rows[0]
    assert row["title"] == "第 1 章 作业", repr(row["title"])
    assert row["course"] == "数据结构"
    assert row["score"] == 88.5, row["score"]
    assert isinstance(row["score"], float)

    # 只给「作业标题」时回退到第二个候选。
    rows2 = to_canonical_rows(
        make_table(["作业标题"], [{"作业标题": "第2章作业"}]), mapping
    )
    assert rows2[0]["title"] == "第2章作业", rows2[0]["title"]

    print(f"      title={row['title']!r} score={row['score']} "
          f"fallback={rows2[0]['title']!r}")


# ---------------------------------------------------------------- 4. 日期归一


def test_datetime_normalization(tmpdir):
    print("  [4] 日期：ISO 输出带 +08:00，多格式回退，解析失败为 None")

    mapping = load_mapping(XXT)
    headers = ["截止时间"]
    rows = [
        {"截止时间": "2026-09-05 23:59"},
        {"截止时间": "2026/09/06 08:30"},
        {"截止时间": "这不是时间"},
        {"截止时间": datetime(2026, 9, 7, 10, 0)},
    ]
    canon = to_canonical_rows(make_table(headers, rows), mapping)

    assert canon[0]["due_at"] == "2026-09-05T23:59:00+08:00", canon[0]["due_at"]
    assert canon[1]["due_at"] == "2026-09-06T08:30:00+08:00", canon[1]["due_at"]
    assert canon[2]["due_at"] is None, canon[2]["due_at"]
    assert canon[2]["due_at_raw"] == "这不是时间"
    assert canon[3]["due_at"] == "2026-09-07T10:00:00+08:00", canon[3]["due_at"]

    print(f"      {canon[0]['due_at']} / {canon[1]['due_at']} / "
          f"unparsed={canon[2]['due_at']}")


# ---------------------------------------------------------------- 5. 进度归一


def test_progress_normalization(tmpdir):
    print("  [5] 进度：85.5 -> 0.855，0.855 不二次放大，歧义标记 assumed")

    mapping = load_mapping(XXT)
    rows = to_canonical_rows(
        make_table(
            ["作业名称", "任务点完成率"],
            [
                {"作业名称": "百分数", "任务点完成率": 85.5},
                {"作业名称": "已是比例", "任务点完成率": 0.855},
            ],
        ),
        mapping,
    )
    percent_row, ratio_row = rows

    assert abs(percent_row["progress"] - 0.855) < 1e-9, percent_row["progress"]
    assert percent_row["progress_unit_assumed"] is False
    assert percent_row["raw_metric"] == 85.5, "原值必须保留在 raw_metric"

    assert abs(ratio_row["progress"] - 0.855) < 1e-9, ratio_row["progress"]
    assert ratio_row["progress"] is not None and ratio_row["progress"] <= 1.0, "不得二次放大"
    assert ratio_row["progress_unit_assumed"] is True, "0.855 应按启发式标记 assumed"

    # unit=auto 时任何值都靠取值范围推断
    auto_mapping = load_mapping(XXT)
    auto_mapping.column_rules["progress"]["unit"] = "auto"
    auto_row = to_canonical_rows(
        make_table(["作业名称", "任务点完成率"], [{"作业名称": "自动", "任务点完成率": 50}]),
        auto_mapping,
    )[0]
    assert abs(auto_row["progress"] - 0.5) < 1e-9, auto_row["progress"]
    assert auto_row["progress_unit_assumed"] is True

    # 显式百分号不靠猜测
    ratio, assumed, _note = to_ratio("85.5%", {"unit": "auto"})
    assert abs(ratio - 0.855) < 1e-9 and assumed is False, (ratio, assumed)

    print(f"      85.5 -> {percent_row['progress']:.3f} (assumed=False) · "
          f"0.855 -> {ratio_row['progress']:.3f} (assumed=True) · "
          f"auto 50 -> {auto_row['progress']:.2f}")


# ---------------------------------------------------------------- 6. 智慧树口径


def test_zhidao_computed_formula(tmpdir):
    print("  [6] 智慧树：computed = (看完视频+章测试)/(总视频+总章测试)")

    mapping = load_mapping(ZHIDAO)
    rows = to_canonical_rows(
        make_table(
            [
                "学期",
                "课程名称",
                "学生姓名",
                "学号",
                "已观看视频数",
                "章节测验完成数",
                "总视频数",
                "总章节测验数",
                "学习时长(分钟)",
            ],
            [
                {
                    "学期": "2026-2027-1",
                    "课程名称": "高等数学",
                    "学生姓名": "张三",
                    "学号": "20230101",
                    "已观看视频数": 8,
                    "章节测验完成数": 6,
                    "总视频数": 10,
                    "总章节测验数": 10,
                    "学习时长(分钟)": "120",
                }
            ],
        ),
        mapping,
    )
    assert len(rows) == 1
    row = rows[0]
    assert abs(row["progress"] - 0.7) < 1e-9, row["progress"]  # (8+6)/(10+10)
    assert row["progress_numerator"] == 14
    assert row["progress_denominator"] == 20
    assert row["raw_metric"] == "14/20", row["raw_metric"]
    assert row["title"] == "高等数学 · 张三", row["title"]
    assert row["study_minutes"] == 120

    print(f"      (8+6)/(10+10)={row['progress']:.2f} title={row['title']!r} "
          f"raw={row['raw_metric']}")


# ---------------------------------------------------------------- 7. 云班课


def test_ybk_attendance_mapping(tmpdir):
    print("  [7] 云班课：出勤导出 -> attendance，状态/次数/签到时间")

    mapping = load_mapping(YBK)
    rows = to_canonical_rows(
        make_table(
            ["班课名称", "教师姓名", "学号", "出勤状态", "出勤次数", "签到时间"],
            [
                {
                    "班课名称": "数据结构01班",
                    "教师姓名": "张老师",
                    "学号": "20230101",
                    "出勤状态": " 出勤 ",
                    "出勤次数": "12",
                    "签到时间": "2026-09-05 08:00",
                }
            ],
        ),
        mapping,
    )
    row = rows[0]
    assert row["course"] == "数据结构01班"
    assert row["student"] == "20230101"
    assert row["status"] == "出勤", repr(row["status"])
    assert row["attendance_count"] == 12
    assert row["signed_at"] == "2026-09-05T08:00:00+08:00", row["signed_at"]
    assert row["title"] == "数据结构01班 · 20230101", row["title"]

    with Store(Path(tmpdir) / "ybk.db") as store:
        result = asyncio.run(ImportRunner().run(store, YBK, write_text(
            Path(tmpdir) / "att.csv",
            "班课名称,教师姓名,学号,出勤状态,出勤次数,签到时间\n"
            "数据结构01班,张老师,20230101,出勤,12,2026-09-05 08:00\n",
            "utf-8-sig",
        )))
        assert result.items_created == 1, result.as_dict()
        items = store.list_items()
        assert items[0].kind.value == "attendance", items[0].kind

    print(f"      title={row['title']!r} status={row['status']} "
          f"signed_at={row['signed_at']}")


# ---------------------------------------------------------------- 8. 批次幂等


def test_import_idempotency(tmpdir):
    print("  [8] 幂等：同一文件导入两次不新增，不同文件同内容行被合并")

    csv_path = write_text(Path(tmpdir) / "hw.csv", XXT_CSV)
    runner = ImportRunner()

    with fresh_store(tmpdir, "idem") as store:
        first = asyncio.run(runner.run(store, XXT, csv_path))
        items_after_first = store.count_items()
        events_after_first = store.count_events()
        assert first.rows_read == 3
        assert first.items_created == 3, first.as_dict()
        assert items_after_first == 3, items_after_first

        second = asyncio.run(runner.run(store, XXT, csv_path))
        assert second.skipped_duplicates == second.rows_read == 3, second.as_dict()
        assert second.items_created == 0
        assert second.items_updated == 0
        assert second.import_run_id == first.import_run_id
        assert store.count_items() == items_after_first, "重复导入不得新增 Item"
        assert store.count_events() == events_after_first, "重复导入不得新增事件"
        assert any("已导入" in w for w in second.warnings), second.warnings

        # 不同文件（多一列无关字段 -> sha 不同）但同一批内容行：
        # 走行级软键去重合并，不新增 Item。
        variant = write_text(
            Path(tmpdir) / "hw_v2.csv",
            "学期,作业名称,课程名称,截止时间,学号,任务点完成率,成绩,备注\n"
            "2026-2027-1,第1章作业,数据结构,2026-09-05 23:59,20230101,85.5,88,\n"
            "2026-2027-1,第2章作业,数据结构,2026-09-12 23:59,20230101,70,90,\n"
            "2026-2027-1,第3章作业,数据结构,2026-09-19 23:59,20230102,60,80,\n",
        )
        third = asyncio.run(runner.run(store, XXT, variant))
        assert third.items_created == 0, third.as_dict()
        assert third.items_updated == 3, third.as_dict()
        assert store.count_items() == items_after_first, "跨文件同内容应合并"

        print(f"      1st created={first.items_created} · 2nd skipped={second.skipped_duplicates} "
              f"· 3rd(变体文件) created={third.items_created} updated={third.items_updated} "
              f"· items={store.count_items()}")


# ---------------------------------------------------------------- 9. ImportRun


def test_import_run_recorded(tmpdir):
    print("  [9] ImportRun：公开 API 读回批次 id / row_count / imported_count / 版本 / 哈希 / period")

    csv_path = write_text(Path(tmpdir) / "hw.csv", XXT_CSV)
    db_path = Path(tmpdir) / "run.db"
    mapping = load_mapping(XXT)
    file_sha = sha256_of(csv_path)

    with Store(db_path) as store:
        before_audit = store.count_audit()
        result = asyncio.run(
            ImportRunner().run(store, XXT, csv_path, exporter="张三（教务处）")
        )
        assert result.import_run_id, "必须返回批次 id"
        assert store.count_audit() == before_audit + 1 + result.items_created, (
            "导入应写 1 条 import 审计 + 每条新 item 的 ingest 审计"
        )

        # 1) 只在公开 API 上查批次（不碰 sqlite 内部表）
        row = store.find_import_run(
            Platform.XXT,
            source_label=mapping.source_label,
            file_sha256=file_sha,
            period="2026-2027-1",
        )
        assert row is not None, "find_import_run 必须能查到批次"
        assert row["id"] == result.import_run_id
        assert row["platform"] == "xxt"
        assert row["row_count"] == 3, row["row_count"]
        assert row["imported_count"] == 3, row["imported_count"]
        assert row["mapping_version"] == "xxt-homework-v1", row["mapping_version"]
        assert row["file_sha256"] == file_sha
        assert row["period"] == "2026-2027-1"
        assert row["source_label"] == mapping.source_label

        # 2) 同一 file_sha256 + period 再查一次，仍是同一条记录，计数不变
        again = store.find_import_run(
            Platform.XXT,
            source_label=mapping.source_label,
            file_sha256=file_sha,
            period="2026-2027-1",
        )
        assert again is not None and again["id"] == row["id"]
        assert again["imported_count"] == 3 and again["row_count"] == 3

        # 3) list_import_runs 也是同一条
        runs = store.list_import_runs(Platform.XXT)
        assert [r["id"] for r in runs] == [result.import_run_id], [r["id"] for r in runs]

        mapping_json = json.loads(row["mapping_json"])
        assert mapping_json["mapping_version"] == "xxt-homework-v1", mapping_json
        assert mapping_json["progress_semantics"] == "task_point_rate"
        assert mapping_json["exporter"] == "张三（教务处）"
        assert "2026-2027-1" in (row["notes"] or ""), row["notes"]
        assert "exporter=张三（教务处）" in (row["notes"] or ""), row["notes"]

        # 4) 审计明细仍与批次一致
        import_entries = [
            e for e in store.list_audit(limit=100)
            if e["action"] == "import" and e["target_id"] == result.import_run_id
        ]
        assert len(import_entries) == 1, import_entries
        detail = import_entries[0]["detail"]
        assert detail["file_sha256"] == file_sha
        assert detail["period"] == "2026-2027-1"
        assert detail["row_count"] == 3
        assert detail["mapping_version"] == "xxt-homework-v1"
        assert detail["exporter"] == "张三（教务处）"

        print(f"      run={result.import_run_id} rows={row['row_count']} "
              f"imported={row['imported_count']} period={row['period']} "
              f"mv={row['mapping_version']}")


# ---------------------------------------------------------------- 10. 审计


def test_audit_import(tmpdir):
    print("  [10] 审计：导入后 audit_log 增加，action 含 import")

    csv_path = write_text(Path(tmpdir) / "hw.csv", XXT_CSV)
    with fresh_store(tmpdir, "audit") as store:
        before = store.count_audit()
        asyncio.run(ImportRunner().run(store, XXT, csv_path))
        after = store.count_audit()
        assert after > before, f"{before} -> {after}"
        assert store.count_audit("import") == 1, store.list_audit()

        actions = [e["action"] for e in store.list_audit(limit=100)]
        assert any("import" in a for a in actions), actions
        assert any("ingest" in a for a in actions), actions

        print(f"      audit {before} -> {after} · import={store.count_audit('import')} "
              f"· actions={sorted(set(actions))}")


# ---------------------------------------------------------------- 11. 口径版本


def test_mapping_version_batch_key(tmpdir):
    print("  [11] 口径版本参与批次键：v1 -> v2 不跳过，v2 再导入仍幂等")

    csv_path = write_text(Path(tmpdir) / "hw.csv", XXT_CSV)
    mapping_v1 = load_mapping(XXT)
    file_sha = sha256_of(csv_path)

    v2_config = Path(tmpdir) / "xxt_homework.v2.toml"
    v2_config.write_text(
        XXT.read_text(encoding="utf-8").replace(
            'mapping_version = "xxt-homework-v1"',
            'mapping_version = "xxt-homework-v2"',
        ),
        encoding="utf-8",
    )

    runner = ImportRunner()
    with fresh_store(tmpdir, "versioned") as store:
        r1 = asyncio.run(runner.run(store, XXT, csv_path))
        assert r1.mapping_version == "xxt-homework-v1", r1.as_dict()
        assert len(store.list_import_runs(Platform.XXT)) == 1

        # 同一文件、不同口径：必须形成新批次，而不是被当成“已导入”跳过
        r2 = asyncio.run(runner.run(store, v2_config, csv_path))
        assert r2.mapping_version == "xxt-homework-v2", r2.as_dict()
        assert r2.import_run_id != r1.import_run_id, "不同口径不得复用批次 id"
        assert any("新口径" in w for w in r2.warnings), r2.warnings

        runs = store.list_import_runs(Platform.XXT)
        assert len(runs) == 2, [r["id"] for r in runs]
        versions = {r["mapping_version"] for r in runs}
        assert versions == {"xxt-homework-v1", "xxt-homework-v2"}, versions

        v2_row = next(r for r in runs if r["mapping_version"] == "xxt-homework-v2")
        assert "同一文件在新口径下重新导入" in (v2_row["notes"] or ""), v2_row["notes"]
        assert v2_row["row_count"] == 3, v2_row["row_count"]
        assert v2_row["imported_count"] == 0, v2_row["imported_count"]
        assert v2_row["period"] == "2026-2027-1"
        assert v2_row["file_sha256"] == file_sha
        # 行级硬键幂等：同名同行的原始事件不会重复写
        assert r2.skipped_duplicates == 3, r2.as_dict()

        # 同一文件、同一口径再来一次：批次幂等必须命中（即使最新一批是别的版本）
        r3 = asyncio.run(runner.run(store, v2_config, csv_path))
        assert r3.import_run_id == r2.import_run_id, (r3.import_run_id, r2.import_run_id)
        assert r3.skipped_duplicates == r3.rows_read == 3
        assert len(store.list_import_runs(Platform.XXT)) == 2
        assert store.find_import_run(
            Platform.XXT,
            source_label=mapping_v1.source_label,
            file_sha256=file_sha,
            period="2026-2027-1",
        ) is not None

        print(f"      v1={r1.import_run_id} v2={r2.import_run_id} "
              f"v2再次导入 skipped={r3.skipped_duplicates} batches={len(runs)}")


# ---------------------------------------------------------------- 12. 空 period


def test_empty_period_idempotency(tmpdir):
    print("  [12] period 为空：仍按文件哈希幂等，notes 说明判定方式")

    csv_path = write_text(
        Path(tmpdir) / "att.csv",
        "班课名称,教师姓名,学号,出勤状态,出勤次数,签到时间\n"
        "数据结构01班,张老师,20230101,出勤,12,2026-09-05 08:00\n",
    )
    mapping = load_mapping(YBK)
    file_sha = sha256_of(csv_path)

    with fresh_store(tmpdir, "noperiod") as store:
        first = asyncio.run(ImportRunner().run(store, YBK, csv_path))
        assert first.period is None, first.as_dict()

        run = store.find_import_run(
            Platform.YBK,
            source_label=mapping.source_label,
            file_sha256=file_sha,
        )
        assert run is not None, "period 为空时仍必须能查到批次"
        assert run["period"] is None, run["period"]
        assert "文件哈希" in (run["notes"] or ""), run["notes"]
        assert run["row_count"] == 1 and run["imported_count"] == 1, dict(run)

        second = asyncio.run(ImportRunner().run(store, YBK, csv_path))
        assert second.import_run_id == first.import_run_id
        assert second.skipped_duplicates == second.rows_read == 1, second.as_dict()
        assert any("period 为空" in w for w in second.warnings), second.warnings
        assert len(store.list_import_runs(Platform.YBK)) == 1

        print(f"      run={run['id']} period={run['period']} "
              f"rows={run['row_count']} imported={run['imported_count']} "
              f"· 重复导入 skipped={second.skipped_duplicates}")


# ---------------------------------------------------------------- 入口

TESTS = [
    ("csv_encoding_and_sha", test_csv_encoding_and_sha),
    ("xlsx_roundtrip_and_import", test_xlsx_roundtrip_and_import),
    ("column_mapping_multi_candidate_and_rules", test_column_mapping_multi_candidate_and_rules),
    ("datetime_normalization", test_datetime_normalization),
    ("progress_normalization", test_progress_normalization),
    ("zhidao_computed_formula", test_zhidao_computed_formula),
    ("ybk_attendance_mapping", test_ybk_attendance_mapping),
    ("import_idempotency", test_import_idempotency),
    ("import_run_recorded", test_import_run_recorded),
    ("audit_import", test_audit_import),
    ("mapping_version_batch_key", test_mapping_version_batch_key),
    ("empty_period_idempotency", test_empty_period_idempotency),
]


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="campus-agent-imports-")
    failures = 0
    try:
        for name, fn in TESTS:
            print(f"=== {name}")
            try:
                fn(tmpdir)
            except Exception:
                failures += 1
                print(f"FAIL {name}")
                traceback.print_exc()
            else:
                print(f"PASS {name}\n")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    total = len(TESTS)
    print(f"结果: {total - failures}/{total} 通过")
    if failures:
        print(f"失败 {failures} 项")
        return 1
    print("全部通过 (exit 0)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
