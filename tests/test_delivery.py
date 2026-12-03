#!/usr/bin/env python3
"""触达层测试：卡片渲染 / 时效 / 冲突 / 简报 / Markdown / golden。

运行方式（无需 pytest）::

    cd /Users/wxc/campus-agent
    PYTHONPATH=src python3 tests/test_delivery.py

golden 快照首次运行会生成到 ``tests/golden/``，之后严格逐字节比对
（统一用 ``json.dumps(..., sort_keys=True, ensure_ascii=False, indent=2)``）。
"""

from __future__ import annotations

import asyncio
import json
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from campus_agent.delivery import (  # noqa: E402
    DeliveryEnvelope,
    LoggingSender,
    NoopSender,
    build_evening_digest,
    build_morning_digest,
    build_weekly_digest,
    render_card,
    to_markdown,
)
from campus_agent.models import (  # noqa: E402
    Conflict,
    ConflictValue,
    EvidenceType,
    Item,
    ItemKind,
    ItemStatus,
    Platform,
    Source,
    SourceTier,
)
from campus_agent.store import Store  # noqa: E402

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 3, 10, 8, 0, tzinfo=TZ)  # 周二上午
NOW_EVENING = datetime(2026, 3, 10, 20, 0, tzinfo=TZ)
GOLDEN = Path(__file__).resolve().parent / "golden"


# ---------------------------------------------------------------- 构造


def src(
    platform: Platform,
    external_id: str,
    *,
    url: str | None = None,
    excerpt: str | None = "原文片段",
    fetched_at: datetime | None = None,
) -> Source:
    return Source(
        platform=platform,
        external_id=external_id,
        evidence_type=EvidenceType.API,
        url=url,
        excerpt=excerpt,
        published_at=fetched_at or NOW - timedelta(days=1),
        fetched_at=fetched_at or NOW - timedelta(days=1),
    )


def make_item(
    item_id: str,
    title: str,
    *,
    kind: ItemKind = ItemKind.ASSIGNMENT,
    due_at: datetime | None = None,
    start_at: datetime | None = None,
    course_id: str | None = "数据结构",
    status: ItemStatus = ItemStatus.OPEN,
    source_tier: SourceTier = SourceTier.REALTIME,
    data_as_of: datetime | None = None,
    priority_score: float = 0.0,
    summary_l1: str | None = None,
    sources: list[Source] | None = None,
    conflicts: list[Conflict] | None = None,
) -> Item:
    return Item(
        id=item_id,
        kind=kind,
        title=title,
        summary_l1=summary_l1,
        course_id=course_id,
        due_at=due_at,
        start_at=start_at,
        status=status,
        source_tier=source_tier,
        data_as_of=data_as_of,
        priority_score=priority_score,
        sources=list(sources or []),
        conflicts=list(conflicts or []),
    )


def transaction_item() -> Item:
    return make_item(
        "itm_hw_3",
        "第3章作业",
        due_at=datetime(2026, 3, 12, 18, 0, tzinfo=TZ),
        source_tier=SourceTier.EXPORT,
        data_as_of=datetime(2026, 3, 10, 6, 0, tzinfo=TZ),
        summary_l1="提交第3章课后习题 1-8 的实验报告 PDF",
        sources=[
            src(
                Platform.XXT,
                "xxt-hw-3",
                url="https://xxt.example/hw/3",
                excerpt="请提交第3章课后习题",
            ),
            src(
                Platform.YBK,
                "ybk-3",
                url=None,
                excerpt="第3章作业：课后习题 1-8",
            ),
        ],
    )


def digest_items() -> list[Item]:
    """5 条不同 due_at 的事务，覆盖早/晚/周的边界。"""
    return [
        make_item(
            "itm_overdue",
            "逾期实验报告",
            due_at=datetime(2026, 3, 9, 18, 0, tzinfo=TZ),
            source_tier=SourceTier.EXPORT,
            data_as_of=datetime(2026, 3, 9, 6, 0, tzinfo=TZ),
            priority_score=0.6,
            summary_l1="逾期实验报告需尽快补交",
            sources=[src(Platform.XXT, "xxt-overdue", url="https://xxt.example/hw/overdue")],
        ),
        make_item(
            "itm_today",
            "今日数据结构作业",
            due_at=datetime(2026, 3, 10, 12, 0, tzinfo=TZ),
            source_tier=SourceTier.EXPORT,
            data_as_of=datetime(2026, 3, 9, 6, 0, tzinfo=TZ),
            priority_score=0.9,
            summary_l1="今天中午前提交数据结构作业",
            sources=[src(Platform.XXT, "xxt-today", url="https://xxt.example/hw/today")],
        ),
        make_item(
            "itm_tomorrow_am",
            "明日早八小测",
            kind=ItemKind.QUIZ,
            due_at=datetime(2026, 3, 11, 7, 0, tzinfo=TZ),
            source_tier=SourceTier.REALTIME,
            priority_score=0.8,
            summary_l1="明早 7:00 前完成小测",
            sources=[
                src(
                    Platform.YBK,
                    "ybk-quiz",
                    url="https://ybk.example/quiz/1",
                    fetched_at=datetime(2026, 3, 10, 6, 0, tzinfo=TZ),
                )
            ],
        ),
        make_item(
            "itm_tomorrow_pm",
            "后天上午考试",
            kind=ItemKind.EXAM,
            due_at=datetime(2026, 3, 12, 10, 0, tzinfo=TZ),
            source_tier=SourceTier.EXPORT,
            data_as_of=datetime(2026, 3, 9, 6, 0, tzinfo=TZ),
            priority_score=0.7,
            summary_l1="后天上午 10:00 考试",
            sources=[src(Platform.XXT, "xxt-exam", url="https://xxt.example/exam/1")],
        ),
        make_item(
            "itm_far",
            "期末大作业",
            due_at=datetime(2026, 3, 20, 9, 0, tzinfo=TZ),
            source_tier=SourceTier.EXPORT,
            data_as_of=datetime(2026, 3, 8, 0, 0, tzinfo=TZ),
            priority_score=0.5,
            summary_l1="期末大作业选题与提交",
            sources=[
                src(
                    Platform.ZHIDAO,
                    "zhidao-final",
                    url="https://zhidao.example/final",
                    fetched_at=datetime(2026, 3, 8, 0, 0, tzinfo=TZ),
                )
            ],
        ),
    ]


def sources_map(items: list[Item]) -> dict[str, list[Source]]:
    return {item.id: list(item.sources) for item in items}


# ---------------------------------------------------------------- 1. 事务卡

GOLDEN_TRANSACTION: DeliveryEnvelope | None = None


def test_transaction_card() -> DeliveryEnvelope:
    global GOLDEN_TRANSACTION
    item = transaction_item()
    envelope = render_card(item, item.sources, now=NOW)
    GOLDEN_TRANSACTION = envelope

    joined = "\n".join(envelope.lines)
    assert envelope.card_type == "transaction", envelope.card_type
    assert envelope.title == "第3章作业", envelope.title
    assert "截止：03-12 18:00" in joined, joined
    assert "来源：2 条（学习通、云班课）" in joined, joined
    assert "数据截至 03-10 06:00" in joined, joined
    assert envelope.actions[0].url == "https://xxt.example/hw/3", envelope.actions
    assert envelope.meta["card"]["header"]["title"]["content"] == "第3章作业"

    print(
        f"      card_type={envelope.card_type} due={envelope.meta['due_at']} "
        f"actions={[a.url for a in envelope.actions]}"
    )
    return envelope


# ---------------------------------------------------------------- 2. 时效标签


def test_freshness_label() -> None:
    base = transaction_item()
    export_env = render_card(base, base.sources, now=NOW)
    export_summary = next(line for line in export_env.lines if line.startswith("摘要："))
    assert "数据截至 03-10 06:00" in export_summary, export_summary

    realtime_item = base.model_copy(update={"source_tier": SourceTier.REALTIME, "data_as_of": None})
    realtime_env = render_card(realtime_item, realtime_item.sources, now=NOW)
    realtime_summary = next(line for line in realtime_env.lines if line.startswith("摘要："))
    assert "数据截至" not in realtime_summary, realtime_summary

    print(f"      export={export_summary!r}")
    print(f"      realtime={realtime_summary!r}")

    # 跨年必须带年份
    next_year = base.model_copy(update={"due_at": datetime(2027, 1, 5, 18, 0, tzinfo=TZ)})
    next_year_env = render_card(next_year, next_year.sources, now=NOW)
    assert "截止：2027-01-05 18:00" in next_year_env.lines, next_year_env.lines


# ---------------------------------------------------------------- 3. 冲突升级


def test_conflict_escalation() -> None:
    item = make_item(
        "itm_conflict",
        "第4章作业",
        status=ItemStatus.CONFLICT,
        due_at=datetime(2026, 3, 25, 23, 59, tzinfo=TZ),
        sources=[
            src(Platform.XXT, "xxt-hw-4", url="https://xxt.example/hw/4"),
            src(Platform.YBK, "ybk-hw-4", url="https://ybk.example/hw/4"),
        ],
        conflicts=[
            Conflict(
                field="due_at",
                values=[
                    ConflictValue(
                        value="2026-03-25T23:59:00+08:00",
                        platform=Platform.XXT,
                        source_ref="xxt:xxt-hw-4",
                    ),
                    ConflictValue(
                        value="2026-03-30T23:59:00+08:00",
                        platform=Platform.YBK,
                        source_ref="ybk:ybk-hw-4",
                    ),
                ],
                resolution="取最早",
                needs_human=True,
            )
        ],
    )
    envelope = render_card(item, item.sources, now=NOW)
    body = "\n".join(envelope.lines)

    assert envelope.card_type == "conflict", envelope.card_type
    assert "due_at" in body, body
    assert "学习通" in body and "云班课" in body, body
    assert "此条需人工确认" in body, body
    assert "03-25 23:59" in body, body
    assert any(a.url == "https://ybk.example/hw/4" for a in envelope.actions), envelope.actions

    print(f"      conflict body={envelope.lines!r}")


# ---------------------------------------------------------------- 4. 无溯源降级


def test_no_excerpt_degrade() -> None:
    item = make_item(
        "itm_no_trace",
        "无摘录公告",
        kind=ItemKind.NOTICE,
        summary_l1="这条有摘要但没有原文摘录",
        sources=[src(Platform.XXT, "xxt-no-trace", url="https://xxt.example/n/1", excerpt=None)],
    )
    envelope = render_card(item, item.sources, now=NOW)
    summary = next(line for line in envelope.lines if line.startswith("摘要："))
    assert "摘要不可用，仅原文" in summary, summary
    assert "这条有摘要但没有原文摘录" not in summary, summary
    print(f"      summary={summary!r}")


# ---------------------------------------------------------------- 5. L1 截断


def test_summary_truncation() -> None:
    long_text = "测" * 300
    item = make_item(
        "itm_long",
        "超长摘要作业",
        due_at=datetime(2026, 3, 12, 18, 0, tzinfo=TZ),
        summary_l1=long_text,
        sources=[src(Platform.XXT, "xxt-long", url="https://xxt.example/hw/long")],
    )
    envelope = render_card(item, item.sources, now=NOW)
    summary = next(line for line in envelope.lines if line.startswith("摘要："))
    text = summary[len("摘要：") :]
    assert len(text) <= 100, len(text)
    assert text.endswith("…"), text[-10:]
    print(f"      len={len(text)} tail={text[-12:]!r}")


# ---------------------------------------------------------------- 6. 简报

GOLDEN_MORNING: DeliveryEnvelope | None = None
GOLDEN_EVENING: DeliveryEnvelope | None = None
GOLDEN_WEEKLY: DeliveryEnvelope | None = None


def test_digests() -> None:
    global GOLDEN_MORNING, GOLDEN_EVENING, GOLDEN_WEEKLY
    items = digest_items()
    by_item = sources_map(items)

    morning = build_morning_digest(items, by_item, NOW)
    evening = build_evening_digest(items, by_item, NOW_EVENING)
    weekly = build_weekly_digest(items, by_item, NOW)
    GOLDEN_MORNING, GOLDEN_EVENING, GOLDEN_WEEKLY = morning, evening, weekly

    morning_text = "\n".join(morning.lines)
    assert "逾期实验报告" in morning_text
    assert "今日数据结构作业" in morning_text
    assert "明日早八小测" in morning_text
    assert "后天上午考试" not in morning_text, "50h 后到期不应进早报 24h 组"
    assert "期末大作业" not in morning_text
    assert "今日课表" not in morning_text, "没有课表条目时必须跳过该分组"
    assert "数据截至 03-10 08:00" in morning_text
    assert "学习通 侧数据可能滞后" in morning_text

    evening_text = "\n".join(evening.lines)
    assert "明日早八小测" in evening_text
    assert "【即将到期（48 小时内）】" in evening_text
    assert "后天上午考试" in evening_text
    assert "【逾期未完成】" in evening_text
    assert "逾期实验报告" in evening_text
    assert "期末大作业" not in evening_text

    weekly_text = "\n".join(weekly.lines)
    ordered = [
        weekly_text.index("今日数据结构作业"),
        weekly_text.index("明日早八小测"),
        weekly_text.index("后天上午考试"),
    ]
    assert ordered == sorted(ordered), ordered
    assert "学习通：3 条" in weekly_text, weekly_text
    assert "云班课：1 条" in weekly_text, weekly_text
    assert "知到：1 条" in weekly_text, weekly_text
    assert "是否滞后：是" in weekly_text
    assert "是否滞后：否" in weekly_text
    assert "数据截至 03-10 08:00，学习通、知到 侧数据可能滞后" in weekly_text

    print(f"      morning groups={[g['title'] for g in morning.meta['groups']]}")
    print(f"      evening groups={[g['title'] for g in evening.meta['groups']]}")
    print(f"      weekly groups={[g['title'] for g in weekly.meta['groups']]}")

    # 有课表条目时必须出现「今日课表」分组
    live = make_item(
        "itm_live",
        "今日直播课",
        kind=ItemKind.LIVE,
        start_at=datetime(2026, 3, 10, 10, 0, tzinfo=TZ),
        sources=[src(Platform.YBK, "ybk-live", url="https://ybk.example/live/1")],
    )
    with_schedule = build_morning_digest([live], {live.id: live.sources}, NOW)
    assert "【今日课表】" in with_schedule.lines, with_schedule.lines
    assert "10:00 今日直播课" in "\n".join(with_schedule.lines), with_schedule.lines


# ---------------------------------------------------------------- 7. Markdown


def test_markdown() -> None:
    assert GOLDEN_TRANSACTION is not None
    assert GOLDEN_MORNING is not None
    md = to_markdown(GOLDEN_TRANSACTION)
    assert "# 第3章作业" in md, md
    assert "截止：03-12 18:00" in md, md
    assert "[查看原文 · 学习通](https://xxt.example/hw/3)" in md, md

    digest_md = to_markdown(GOLDEN_MORNING)
    assert "# 今日早报" in digest_md, digest_md
    for title in ("逾期实验报告", "今日数据结构作业", "明日早八小测"):
        assert title in digest_md, title
    assert "## 今日待办" in digest_md, digest_md
    print(f"      markdown lines={len(md.splitlines())} digest_lines={len(digest_md.splitlines())}")


# ---------------------------------------------------------------- 8. golden


def _assert_golden(name: str, envelope: DeliveryEnvelope) -> None:
    payload = json.dumps(
        envelope.model_dump(mode="json"),
        sort_keys=True,
        ensure_ascii=False,
        indent=2,
    )
    GOLDEN.mkdir(parents=True, exist_ok=True)
    path = GOLDEN / f"{name}.json"
    if not path.exists():
        path.write_text(payload + "\n", encoding="utf-8")
        print(f"      created golden {path.name}")
    stored = path.read_text(encoding="utf-8").rstrip("\n")
    if stored != payload:
        raise AssertionError(f"golden 不一致: {path}")


def test_golden() -> None:
    assert GOLDEN_TRANSACTION and GOLDEN_MORNING and GOLDEN_EVENING and GOLDEN_WEEKLY
    _assert_golden("transaction_card", GOLDEN_TRANSACTION)
    _assert_golden("morning_digest", GOLDEN_MORNING)
    _assert_golden("evening_digest", GOLDEN_EVENING)
    _assert_golden("weekly_digest", GOLDEN_WEEKLY)
    print(f"      golden files={sorted(p.name for p in GOLDEN.glob('*.json'))}")


# ---------------------------------------------------------------- 9. sender


def test_senders() -> None:
    assert GOLDEN_TRANSACTION is not None
    noop = NoopSender()
    receipt = asyncio.run(noop.send(GOLDEN_TRANSACTION))
    assert receipt.ok and receipt.message_id == "noop-1"
    assert len(noop.sent) == 1

    with Store(":memory:") as store:
        sender = LoggingSender(store, actor_account_id="acc_test")
        receipt = asyncio.run(sender.send(GOLDEN_TRANSACTION))
        assert receipt.ok, receipt.error
        assert store.count_audit("push") == 1, store.list_audit()
        entry = store.list_audit(limit=1)[0]
        assert entry["action"] == "push"
        assert entry["target_type"] == "delivery"
        assert entry["target_id"] == "itm_hw_3"
        assert entry["detail"]["card_type"] == "transaction"
        assert entry["detail"]["urls"] == ["https://xxt.example/hw/3"]
    print(f"      noop={noop.receipts[0].message_id} audit={receipt.message_id}")


# ---------------------------------------------------------------- 入口

TESTS = [
    ("transaction_card", test_transaction_card),
    ("freshness_label", test_freshness_label),
    ("conflict_escalation", test_conflict_escalation),
    ("no_excerpt_degrade", test_no_excerpt_degrade),
    ("summary_truncation", test_summary_truncation),
    ("digests", test_digests),
    ("markdown", test_markdown),
    ("golden", test_golden),
    ("senders", test_senders),
]


def main() -> int:
    failures = 0
    for name, fn in TESTS:
        print(f"=== {name}")
        try:
            fn()
        except Exception:
            failures += 1
            print(f"FAIL {name}")
            traceback.print_exc()
        else:
            print(f"PASS {name}\n")

    total = len(TESTS)
    print(f"结果: {total - failures}/{total} 通过")
    if failures:
        print(f"失败 {failures} 项")
        return 1
    print("全部通过 (exit 0)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
