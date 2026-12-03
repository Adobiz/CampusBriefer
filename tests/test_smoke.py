#!/usr/bin/env python3
"""冒烟测试：事件摄取 + 规范化存储 + 跨平台去重合并。

运行方式（无需 pytest）::

    cd /Users/wxc/campus-agent
    PYTHONPATH=src python3 tests/test_smoke.py

也兼容 ``python3 -m pytest tests/ -q``（函数名 test_*，只用 plain assert）。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from campus_agent.extract import PassthroughExtractor, RuleExtractor  # noqa: E402
from campus_agent.ingest import (  # noqa: E402
    IngestStats,
    ingest_events,
    normalize_title,
    reconcile_items,
)
from campus_agent.models import (  # noqa: E402
    Course,
    CourseAlias,
    ItemStatus,
    Platform,
    RawEvent,
)
from campus_agent.store import Store  # noqa: E402

TZ = timezone(timedelta(hours=8))
OCCURRED = datetime(2026, 3, 1, 9, 0, tzinfo=TZ)


# ---------------------------------------------------------------- 工具


def make_event(
    platform: Platform,
    event_type: str,
    external_id: str,
    payload: dict,
    *,
    occurred_at: datetime | None = None,
) -> RawEvent:
    return RawEvent(
        platform=platform,
        event_type=event_type,
        external_id=external_id,
        occurred_at=occurred_at or OCCURRED,
        payload=payload,
        raw_ref=f"snapshots/{platform.value}/{external_id}.json",
    )


def fresh_store(tmpdir, name: str) -> Store:
    return Store(os.path.join(str(tmpdir), f"{name}.db"))


def ingest(store: Store, raw: RawEvent, *, extractor=None, dry_run: bool = False) -> IngestStats:
    return asyncio.run(
        ingest_events(store, [raw], extractor or RuleExtractor(), dry_run=dry_run)
    )


def ingest_many(
    store: Store, raws: list[RawEvent], *, extractor=None, dry_run: bool = False
) -> IngestStats:
    return asyncio.run(ingest_events(store, raws, extractor or RuleExtractor(), dry_run=dry_run))


# ---------------------------------------------------------------- 1. 幂等


def test_idempotent_ingest(tmpdir):
    print("  [1] 同一个 RawEvent 连喂 3 次")
    with fresh_store(tmpdir, "idempotent") as store:
        raw = make_event(
            Platform.XXT,
            "assignment",
            "xxt-hw-1",
            {
                "title": "第1章作业",
                "content": "完成课后练习 1-5，提交到学习通。",
                "due": "2026-03-10T18:00:00+08:00",
                "courseName": "数据结构",
            },
        )

        stats = ingest_many(store, [raw, raw, raw])
        items = store.list_items()

        assert stats.new_items == 1, f"new_items={stats.new_items}"
        assert stats.duplicates == 2, f"duplicates={stats.duplicates}"
        assert stats.skipped == 0, f"skipped={stats.skipped}"
        assert len(items) == 1, f"items={len(items)}"
        assert store.count_events() == 1, f"events={store.count_events()}"
        assert store.count_sources() == 1, f"sources={store.count_sources()}"
        assert len(store.list_sources(items[0].id)) == 1

        # 再来一次也不新增
        again = ingest(store, raw)
        assert again.duplicates == 1, f"again.duplicates={again.duplicates}"
        assert again.new_items == 0
        assert store.count_items() == 1
        assert store.count_sources() == 1

        # payload 原样保留在 events 表
        stored = store.get_event(Platform.XXT, "xxt-hw-1")
        assert stored is not None
        payload = json.loads(stored["payload_json"])
        assert payload["courseName"] == "数据结构"
        assert payload["title"] == "第1章作业"
        assert stored["raw_hash"], "raw_hash 不应为空"
        assert stored["item_id"] == items[0].id
        assert stored["processed"] == 1

        print(f"      items={store.count_items()} sources={store.count_sources()} "
              f"events={store.count_events()} duplicates={stats.duplicates}")


# ---------------------------------------------------------------- 2. 跨平台去重


def test_cross_platform_dedupe(tmpdir):
    print("  [2] 学习通 vs 云班课：标题不同但归一化相同，due 差 3h")
    with fresh_store(tmpdir, "dedupe") as store:
        xxt = make_event(
            Platform.XXT,
            "assignment",
            "xxt-hw-3",
            {
                "title": "第3章作业",
                "content": "第3章课后习题 1-8。",
                "due": "2026-03-20T18:00:00+08:00",
                "courseName": "数据结构",
                "url": "https://xxt.example/hw/3",
            },
        )
        ybk = make_event(
            Platform.YBK,
            "assignment",
            "ybk-77",
            {
                "title": "第3章 作业!",
                "content": "第3章作业：课后习题 1-8。",
                "due": "2026-03-20T21:00:00+08:00",
                "courseName": "数据结构",
                "url": "https://ybk.example/task/77",
            },
        )

        assert normalize_title("第3章作业") == normalize_title("第3章 作业!")
        assert normalize_title("第3章作业") == "第3章作业"

        stats = ingest_many(store, [xxt, ybk])
        items = store.list_items()

        assert stats.new_items == 1, f"new_items={stats.new_items}"
        assert stats.updated_items == 1, f"updated_items={stats.updated_items}"
        assert stats.conflicts_detected == 0
        assert len(items) == 1, f"items={len(items)}"

        item = items[0]
        assert store.count_sources(item.id) == 2, f"sources={store.count_sources(item.id)}"
        platforms = {s.platform for s in store.list_sources(item.id)}
        assert platforms == {Platform.XXT, Platform.YBK}, f"platforms={platforms}"
        assert item.conflicts == [], f"conflicts={item.conflicts}"
        assert item.status == ItemStatus.OPEN, f"status={item.status}"
        assert item.due_at is not None

        print(f"      item={item.id} sources={store.count_sources(item.id)} "
              f"status={item.status.value} conflicts={len(item.conflicts)}")


# ---------------------------------------------------------------- 3. 冲突检测


def test_conflict_detection(tmpdir):
    print("  [3] 两来源 due 相差 5 天 -> CONFLICT")
    with fresh_store(tmpdir, "conflict") as store:
        a = make_event(
            Platform.XXT,
            "assignment",
            "xxt-hw-4",
            {
                "title": "第4章作业",
                "content": "第4章课后习题。",
                "due": "2026-03-25T23:59:00+08:00",
                "courseName": "数据结构",
            },
        )
        b = make_event(
            Platform.YBK,
            "assignment",
            "ybk-88",
            {
                "title": "第4章 作业！",
                "content": "第4章课后习题（改期）。",
                "due": "2026-03-30T23:59:00+08:00",
                "courseName": "数据结构",
            },
        )

        stats = ingest_many(store, [a, b])
        items = store.list_items()

        assert len(items) == 1, f"items={len(items)}"
        item = items[0]
        assert store.count_sources(item.id) == 2, f"sources={store.count_sources(item.id)}"
        assert stats.conflicts_detected == 1, f"conflicts_detected={stats.conflicts_detected}"
        assert item.status == ItemStatus.CONFLICT, f"status={item.status}"
        assert len(item.conflicts) == 1, f"conflicts={item.conflicts}"

        conflict = item.conflicts[0]
        assert conflict.field == "due_at", f"field={conflict.field}"
        assert conflict.needs_human is True
        assert conflict.resolution == "取最早"
        assert len(conflict.values) == 2, f"values={conflict.values}"
        assert {v.platform for v in conflict.values} == {Platform.XXT, Platform.YBK}

        print(f"      status={item.status.value} conflict={conflict.field} "
              f"values={[v.value for v in conflict.values]} needs_human={conflict.needs_human}")


# ---------------------------------------------------------------- 4. 溯源


def test_traceability(tmpdir):
    print("  [4] excerpt / span 能从 body_raw 原样切回")
    with fresh_store(tmpdir, "trace") as store:
        body = "请完成第3章课后习题 1-8，并把实验报告提交到学习通作业区。"
        raw = make_event(
            Platform.XXT,
            "assignment",
            "xxt-hw-trace",
            {
                "title": "第3章作业",
                "content": body,
                "due": "2026-03-20T18:00:00+08:00",
                "courseName": "数据结构",
            },
        )
        ingest(store, raw)

        item = store.list_items()[0]
        sources = store.list_sources(item.id)
        assert len(sources) == 1, f"sources={len(sources)}"

        source = sources[0]
        assert item.body_raw == body
        assert source.excerpt, "excerpt 不应为空"
        assert source.span, "span 不应为空"
        assert source.raw_hash, "raw_hash 不应为空"

        start_text, end_text = source.span.split(":")
        start, end = int(start_text), int(end_text)
        assert 0 <= start < end <= len(item.body_raw), f"span={source.span}"
        assert item.body_raw[start:end] == source.excerpt, "span 切出的片段必须等于 excerpt"
        assert source.excerpt == body[:120]

        print(f"      span={source.span} excerpt={source.excerpt!r}")


# ---------------------------------------------------------------- 5. 对账


def test_reconcile_expires_overdue(tmpdir):
    print("  [5] 过去的 due_at -> reconcile -> EXPIRED（CONFLICT 不动）")
    with fresh_store(tmpdir, "reconcile") as store:
        overdue = make_event(
            Platform.XXT,
            "assignment",
            "xxt-old-1",
            {
                "title": "第一章作业",
                "content": "早就过期了。",
                "due": "2020-01-01T00:00:00+08:00",
            },
        )
        conflict_a = make_event(
            Platform.XXT,
            "assignment",
            "xxt-old-2",
            {"title": "旧作业", "due": "2020-01-01T00:00:00+08:00"},
        )
        conflict_b = make_event(
            Platform.YBK,
            "assignment",
            "ybk-old-2",
            {"title": "旧作业!", "due": "2020-01-06T00:00:00+08:00"},
        )

        ingest_many(store, [overdue, conflict_a, conflict_b])

        by_title = {i.title: i for i in store.list_items()}
        assert set(by_title) == {"第一章作业", "旧作业"}, f"titles={set(by_title)}"
        assert by_title["第一章作业"].status == ItemStatus.OPEN
        assert by_title["旧作业"].status == ItemStatus.CONFLICT

        changed = reconcile_items(store)
        assert changed == 1, f"changed={changed}"

        after = {i.title: i for i in store.list_items()}
        assert after["第一章作业"].status == ItemStatus.EXPIRED
        assert after["旧作业"].status == ItemStatus.CONFLICT, "CONFLICT 不应被对账改掉"

        assert store.count_audit("reconcile") == 1, store.list_audit()

        statuses = {title: it.status.value for title, it in after.items()}
        print(f"      changed={changed} statuses={statuses}")


# ---------------------------------------------------------------- 6. 审计


def test_audit_append_only(tmpdir):
    print("  [6] audit 追加写，且 UPDATE/DELETE 被拒")
    db_path = os.path.join(str(tmpdir), "audit.db")
    with Store(db_path) as store:
        before = store.count_audit()
        audit_id = store.audit(
            "approve", "item", "itm_x", actor_account_id="acc_1", detail={"ok": True}
        )
        after = store.count_audit()
        assert after == before + 1, f"{before} -> {after}"

        rows = store.list_audit(limit=1)
        assert rows[0]["action"] == "approve"
        assert rows[0]["target_id"] == "itm_x"
        assert rows[0]["detail"] == {"ok": True}

    conn = sqlite3.connect(db_path)
    try:
        for sql in (
            "UPDATE audit_log SET action = 'hacked' WHERE id = ?",
            "DELETE FROM audit_log WHERE id = ?",
        ):
            try:
                conn.execute(sql, (audit_id,))
                conn.commit()
            except sqlite3.DatabaseError:
                conn.rollback()
            else:
                raise AssertionError(f"审计被改动了: {sql}")
    finally:
        conn.close()

    print(f"      audit rows {before} -> {after}，UPDATE/DELETE 均被 SQLite ABORT")


# ---------------------------------------------------------------- 7. 辅助实体


def test_auxiliary_store(tmpdir):
    print("  [7] 课程别名 / 同步水位 / 导入批次 / 人工队列")
    db_path = os.path.join(str(tmpdir), "aux.db")
    with Store(db_path) as store:
        course = Course(
            id="crs_ds",
            code="CS301",
            name="数据结构",
            term="2026-秋",
            org_unit="计算机学院",
            teacher_names=["张老师"],
            aliases=[
                CourseAlias(
                    platform=Platform.XXT,
                    platform_course_id="xxt-course-9",
                    raw_name="数据结构(2026秋)",
                    short_name="DS",
                )
            ],
        )
        store.upsert_course(course)

        found = store.find_course_by_alias(Platform.XXT, "xxt-course-9")
        assert found is not None and found.id == "crs_ds", found
        assert found.teacher_names == ["张老师"]

        store.set_sync_state(
            Platform.XXT,
            "acc_1",
            cursor="2026-03-01T00:00:00+08:00",
            last_pull_at=OCCURRED,
            parse_failure_rate=0.25,
            health="degraded",
        )
        state = store.get_sync_state(Platform.XXT, "acc_1")
        assert state is not None
        assert state.cursor == "2026-03-01T00:00:00+08:00"
        assert state.parse_failure_rate == 0.25
        assert state.health == "degraded"
        assert state.last_pull_at is not None

        run_id = store.record_import_run(
            Platform.XXT,
            "2026秋季成绩导出.xlsx",
            period_start="2026-09-01",
            period_end="2026-12-31",
            row_count=42,
            mapping={"成绩": "score", "学号": "student_no"},
            notes="第一次导入",
        )
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                "SELECT platform, source_label, row_count, notes FROM import_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
        finally:
            conn.close()
        assert row == ("xxt", "2026秋季成绩导出.xlsx", 42, "第一次导入"), row

        task_id = store.add_review_task("itm_x", "时间冲突", suggested_action="人工确认截止时间")
        tasks = store.list_review_tasks(state="pending")
        assert [t["id"] for t in tasks] == [task_id]

        print(f"      course={found.id} sync_state={state.health} "
              f"import_run={run_id} review_tasks={len(tasks)}")


# ---------------------------------------------------------------- 8. dry run


def test_dry_run_writes_nothing(tmpdir):
    print("  [8] dry_run 只统计不写库，但幂等判定仍生效")
    with fresh_store(tmpdir, "dryrun") as store:
        a = make_event(
            Platform.XXT,
            "assignment",
            "xxt-dry-1",
            {"title": "干跑作业一", "due": "2026-04-01T18:00:00+08:00"},
        )
        b = make_event(
            Platform.YBK,
            "exam",
            "ybk-dry-2",
            {"title": "干跑考试二", "due": "2026-04-02T09:00:00+08:00"},
        )

        stats = ingest_many(store, [a, b], dry_run=True)
        assert stats.new_items == 2, f"new_items={stats.new_items}"
        assert stats.duplicates == 0
        assert store.count_events() == 0, f"events={store.count_events()}"
        assert store.count_items() == 0, f"items={store.count_items()}"
        assert store.count_sources() == 0
        assert store.count_audit() == 0

        real = ingest_many(store, [a, b])
        assert real.new_items == 2, f"new_items={real.new_items}"

        again = ingest_many(store, [a, b], dry_run=True)
        assert again.duplicates == 2, f"duplicates={again.duplicates}"
        assert again.new_items == 0
        assert store.count_items() == 2, "dry_run 不得写入"

        print(f"      dry new={stats.new_items} duplicates_then={again.duplicates} "
              f"items_in_db={store.count_items()}")


# ---------------------------------------------------------------- 入口

TESTS = [
    ("idempotent_ingest", test_idempotent_ingest),
    ("cross_platform_dedupe", test_cross_platform_dedupe),
    ("conflict_detection", test_conflict_detection),
    ("traceability", test_traceability),
    ("reconcile_expires_overdue", test_reconcile_expires_overdue),
    ("audit_append_only", test_audit_append_only),
    ("auxiliary_store", test_auxiliary_store),
    ("dry_run_writes_nothing", test_dry_run_writes_nothing),
]


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="campus-agent-smoke-")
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
