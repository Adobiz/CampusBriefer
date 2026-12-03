#!/usr/bin/env python3
"""决策层测试：优先级 / 置信闸门 / 时效 / 目标解析。

运行方式（无需 pytest）::

    cd /Users/wxc/campus-agent
    PYTHONPATH=src python3 tests/test_decision.py

也兼容 ``python3 -m pytest tests/ -q``（函数名 test_*，只用 plain assert）。
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
import tempfile
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from campus_agent.decision import (  # noqa: E402
    apply_priority,
    build_freshness_report,
    evaluate,
    freshness_label,
    resolve_targets,
    run_gate,
    score_item,
)
from campus_agent.models import (  # noqa: E402
    Account,
    DataClass,
    EvidenceType,
    Item,
    ItemKind,
    ItemStatus,
    Platform,
    Role,
    Source,
    SourceTier,
)
from campus_agent.store import Store  # noqa: E402

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=TZ)


# ---------------------------------------------------------------- 工具


def has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def make_source(
    *,
    platform: Platform = Platform.DINGTALK,
    external_id: str = "dt_1",
    excerpt: str | None = "请在周五 18:00 前提交到作业区。",
    authoritative: bool = True,
    fetched_at: datetime | None = None,
    published_at: datetime | None = None,
    evidence_type: EvidenceType = EvidenceType.API,
) -> Source:
    return Source(
        platform=platform,
        external_id=external_id,
        evidence_type=evidence_type,
        excerpt=excerpt,
        authoritative=authoritative,
        fetched_at=fetched_at or NOW,
        published_at=published_at or NOW,
    )


def make_item(**overrides) -> Item:
    defaults = {
        "id": "itm_test",
        "kind": ItemKind.ASSIGNMENT,
        "title": "第3章作业",
        "status": ItemStatus.OPEN,
        "confidence": 0.92,
        "owner_account_id": "acc_stu",
        "audience_account_ids": [],
        "audience_roles": [],
        "due_at": NOW + timedelta(days=3),
        "source_tier": SourceTier.REALTIME,
        "data_as_of": NOW,
        "data_class": DataClass.INTERNAL,
        "sources": [make_source()],
    }
    defaults.update(overrides)
    return Item(**defaults)


def fresh_store(tmpdir: str, name: str) -> Store:
    return Store(os.path.join(str(tmpdir), f"{name}.db"))


def student(account_id: str, name: str = "学生") -> Account:
    return Account(id=account_id, display_name=name, role=Role.STUDENT)


# ---------------------------------------------------------------- 1. 优先级可解释


def test_priority_is_explainable(tmpdir):
    print("  [1] 逾期 Item 的分数可解释，理由全部是中文短句")
    item = make_item(
        id="itm_overdue",
        due_at=NOW - timedelta(days=2),
        data_as_of=NOW - timedelta(days=5),
    )
    audience = Account(id="acc_stu", display_name="张三", role=Role.STUDENT)

    score = score_item(
        item,
        now=NOW,
        audience=audience,
        data_as_of=NOW - timedelta(days=5),
    )

    assert score.total > 0.5, f"total={score.total}"
    assert 0.0 <= score.total <= 1.0, f"total={score.total}"
    assert set(score.components) == {
        "urgency",
        "impact",
        "staleness",
        "authority",
        "personal_relevance",
        "freshness_gap",
    }, score.components
    assert len(score.reasons) == 6, f"reasons={score.reasons}"

    for index, reason in enumerate(score.reasons):
        assert isinstance(reason, str), f"reasons[{index}] 不是字符串"
        assert reason.strip(), f"reasons[{index}] 为空"
        assert has_cjk(reason), f"reasons[{index}] 不是中文：{reason!r}"
        assert len(reason) <= 90, f"reasons[{index}] 太长：{reason!r}"

    joined = "；".join(score.reasons)
    assert "已逾期" in joined, joined
    assert "数据滞后" in joined, joined
    assert score.components["urgency"] == 1.0, score.components
    assert score.components["staleness"] > 0.0, score.components

    applied = apply_priority(item, score)
    assert applied is not item
    assert applied.priority_score == round(score.total, 4)
    assert applied.priority_reasons == score.reasons
    assert item.priority_score == 0.0, "原对象不应被修改"
    assert item.priority_reasons == [], "原对象不应被修改"

    print(f"      total={score.total} components={score.components}")
    print(f"      reasons={score.reasons}")


# ---------------------------------------------------------------- 2. 紧迫度单调


def test_urgency_monotonic(tmpdir):
    print("  [2] 截止越近，优先级越高")
    audience = Account(id="acc_stu", display_name="张三", role=Role.STUDENT)

    def total_for(due: datetime) -> float:
        return score_item(
            make_item(id="itm_urgent", due_at=due),
            now=NOW,
            audience=audience,
        ).total

    near = total_for(NOW + timedelta(hours=1))
    mid = total_for(NOW + timedelta(days=3))
    far = total_for(NOW + timedelta(days=10))

    assert near > mid > far, f"near={near} mid={mid} far={far}"

    urgency_near = score_item(
        make_item(id="itm_u1", due_at=NOW + timedelta(hours=1)),
        now=NOW,
        audience=audience,
    ).components["urgency"]
    urgency_mid = score_item(
        make_item(id="itm_u2", due_at=NOW + timedelta(days=3)),
        now=NOW,
        audience=audience,
    ).components["urgency"]
    urgency_far = score_item(
        make_item(id="itm_u3", due_at=NOW + timedelta(days=10)),
        now=NOW,
        audience=audience,
    ).components["urgency"]
    assert urgency_near == 0.95, urgency_near
    assert urgency_mid == 0.60, urgency_mid
    assert urgency_far == 0.20, urgency_far

    print(f"      totals: 1h={near} 3d={mid} 10d={far}")
    print(f"      urgency: {urgency_near} > {urgency_mid} > {urgency_far}")


# ---------------------------------------------------------------- 3. 闸门四分支


def test_gate_branches(tmpdir):
    print("  [3] 闸门：push / 低置信 review / 冲突 review / 无溯源 block")

    push = evaluate(make_item(id="itm_push", confidence=0.92))
    assert push.action == "push", push
    assert push.pass_through is True
    assert push.reasons, "push 也要有理由"

    low = evaluate(make_item(id="itm_low", confidence=0.62))
    assert low.action == "review", low
    assert low.pass_through is False
    assert any(
        "0.62" in reason and "0.75" in reason for reason in low.reasons
    ), low.reasons

    conflict = evaluate(
        make_item(id="itm_conflict", status=ItemStatus.CONFLICT, confidence=0.92)
    )
    assert conflict.action == "review", conflict
    assert any("冲突" in reason for reason in conflict.reasons), conflict.reasons

    blocked = evaluate(make_item(id="itm_block", sources=[]))
    assert blocked.action == "block", blocked
    assert blocked.pass_through is False
    assert any("来源" in reason for reason in blocked.reasons), blocked.reasons

    # 高风险与显式确认也走 review。
    exam = evaluate(make_item(id="itm_exam", kind=ItemKind.EXAM, confidence=0.92))
    assert exam.action == "review", exam
    assert any("需人工确认" in reason for reason in exam.reasons), exam.reasons

    confirm = evaluate(
        make_item(id="itm_confirm", confidence=0.92, requires_confirmation=True)
    )
    assert confirm.action == "review", confirm

    print(
        f"      push={push.action} low={low.action} "
        f"conflict={conflict.action} block={blocked.action}"
    )


# ---------------------------------------------------------------- 4. 队列幂等


def test_gate_review_queue_is_idempotent(tmpdir):
    print("  [4] 同一 item 连续过闸门，pending 队列只有 1 条")
    with fresh_store(tmpdir, "gate_queue") as store:
        item = make_item(id="itm_dup", confidence=0.50)
        store.upsert_item(item)

        first = asyncio.run(run_gate(store, [item]))
        second = asyncio.run(run_gate(store, [item]))

        assert first["review"] == ["itm_dup"], first
        assert second["review"] == ["itm_dup"], second
        assert first["push"] == [] and first["block"] == []

        pending = store.list_review_tasks(state="pending")
        assert len(pending) == 1, pending
        assert pending[0]["item_id"] == "itm_dup"
        assert "低于阈值" in pending[0]["reason"], pending[0]["reason"]

        assert store.count_audit("gate") == 2, store.list_audit()

        print(
            f"      pending={len(pending)} audit_gate={store.count_audit('gate')} "
            f"reason={pending[0]['reason']!r}"
        )


# ---------------------------------------------------------------- 5. 时效报告


def test_freshness_report_flags_stale_export(tmpdir):
    print("  [5] 旧导出数据 -> 该平台 is_stale=True 且 note 含「滞后」")
    with fresh_store(tmpdir, "freshness") as store:
        old = NOW - timedelta(days=5)
        source = make_source(
            platform=Platform.XXT,
            external_id="xxt-old-1",
            evidence_type=EvidenceType.EXPORT,
            fetched_at=old,
            published_at=old,
        )
        item = make_item(
            id="itm_fresh",
            source_tier=SourceTier.EXPORT,
            data_as_of=old,
            owner_account_id="acc_xxt",
            due_at=NOW + timedelta(days=1),
            sources=[source],
        )
        store.upsert_item(item)
        for entry in item.sources:
            store.add_source(item.id, entry)
        store.set_sync_state(
            Platform.XXT,
            "acc_xxt",
            last_pull_at=old,
            health="degraded",
        )

        report = build_freshness_report(store, [item], now=NOW)
        assert report.generated_at == NOW

        entry = next(
            (p for p in report.per_platform if p.platform == Platform.XXT),
            None,
        )
        assert entry is not None, report.per_platform
        assert entry.item_count == 1, entry
        assert entry.latest_data_as_of == old, entry.latest_data_as_of
        assert entry.sync_health == "degraded", entry.sync_health
        assert entry.is_stale is True, entry
        assert "滞后" in entry.note, entry.note
        assert "xxt" in report.stale_sources, report.stale_sources

        print(f"      platform={entry.platform.value} stale={entry.is_stale}")
        print(f"      note={entry.note}")


# ---------------------------------------------------------------- 6. 时效标签


def test_freshness_label(tmpdir):
    print("  [6] REALTIME 无标签；EXPORT 返回「数据截至 ...」")
    realtime = make_item(
        id="itm_rt",
        source_tier=SourceTier.REALTIME,
        data_as_of=NOW,
    )
    assert freshness_label(realtime) is None

    exported = make_item(
        id="itm_export",
        source_tier=SourceTier.EXPORT,
        data_as_of=NOW - timedelta(days=2, hours=1),
        sources=[
            make_source(
                platform=Platform.XXT,
                external_id="xxt-label",
                evidence_type=EvidenceType.EXPORT,
                fetched_at=NOW - timedelta(days=2, hours=1),
            )
        ],
    )
    label = freshness_label(exported)
    assert label is not None, "EXPORT 应有标签"
    assert label.startswith("数据截至"), label
    assert re.search(r"\d{2}-\d{2} \d{2}:\d{2}", label), label

    print(f"      realtime={freshness_label(realtime)!r} export={label!r}")


# ---------------------------------------------------------------- 7. 权限隔离


def test_sensitive_targets_are_isolated(tmpdir):
    print("  [7] SENSITIVE 不按角色广播：只到 owner 与 HR/管理员")
    accounts = [
        student("acc_owner", "学生甲"),
        Account(id="acc_hr", display_name="人事", role=Role.HR),
        Account(id="acc_admin", display_name="教务", role=Role.ADMIN),
        student("acc_s1", "学生乙"),
        student("acc_s2", "学生丙"),
        student("acc_s3", "学生丁"),
    ]
    student_ids = {"acc_s1", "acc_s2", "acc_s3"}
    allowed = {"acc_owner", "acc_hr", "acc_admin"}

    # 显式点名 HR/管理员 + 按 student 角色广播：学生必须被拦截。
    item = make_item(
        id="itm_sensitive",
        owner_account_id="acc_owner",
        audience_account_ids=["acc_hr", "acc_admin"],
        audience_roles=[Role.STUDENT],
        data_class=DataClass.SENSITIVE,
    )
    decision = resolve_targets(item, accounts, now=NOW)

    assert decision.suppressed is False, decision
    assert set(decision.targets) == allowed, decision.targets
    assert not (set(decision.targets) & student_ids), decision.targets
    assert any("数据分级" in reason for reason in decision.reasons), decision.reasons

    # 只按角色广播：学生目标被全部过滤，只剩归属人。
    role_only = make_item(
        id="itm_sensitive_role",
        owner_account_id="acc_owner",
        audience_account_ids=[],
        audience_roles=[Role.STUDENT],
        data_class=DataClass.SENSITIVE,
    )
    role_decision = resolve_targets(role_only, accounts, now=NOW)
    assert set(role_decision.targets) == {"acc_owner"}, role_decision.targets
    assert not (set(role_decision.targets) & student_ids), role_decision.targets

    # 对照：非敏感数据按角色广播是正常的。
    normal = make_item(
        id="itm_normal",
        owner_account_id="acc_owner",
        audience_account_ids=[],
        audience_roles=[Role.STUDENT],
        data_class=DataClass.INTERNAL,
    )
    normal_decision = resolve_targets(normal, accounts, now=NOW)
    assert student_ids <= set(normal_decision.targets), normal_decision.targets

    print(f"      targets={decision.targets}")
    print(f"      role_only={role_decision.targets} reasons={role_decision.reasons}")


# ---------------------------------------------------------------- 8. 抑制


def test_target_suppression(tmpdir):
    print("  [8] 已过期 / 无受众公告 -> suppressed")
    accounts = [student("acc_stu", "张三")]

    overdue = make_item(
        id="itm_overdue_target",
        owner_account_id="acc_stu",
        due_at=NOW - timedelta(days=1),
    )
    overdue_decision = resolve_targets(overdue, accounts, now=NOW)
    assert overdue_decision.suppressed is True
    assert overdue_decision.targets == []
    assert "已过期" in (overdue_decision.suppress_reason or ""), overdue_decision

    notice = make_item(
        id="itm_notice_target",
        kind=ItemKind.NOTICE,
        owner_account_id="acc_stu",
        audience_account_ids=[],
        audience_roles=[Role.STUDENT],
        due_at=NOW + timedelta(days=1),
    )
    notice_decision = resolve_targets(notice, accounts, now=NOW)
    assert notice_decision.suppressed is True
    assert notice_decision.targets == []
    assert "群公告" in (notice_decision.suppress_reason or ""), notice_decision

    print(
        f"      overdue={overdue_decision.suppress_reason!r} "
        f"notice={notice_decision.suppress_reason!r}"
    )


# ---------------------------------------------------------------- 入口

TESTS = [
    ("priority_is_explainable", test_priority_is_explainable),
    ("urgency_monotonic", test_urgency_monotonic),
    ("gate_branches", test_gate_branches),
    ("gate_review_queue_is_idempotent", test_gate_review_queue_is_idempotent),
    ("freshness_report_flags_stale_export", test_freshness_report_flags_stale_export),
    ("freshness_label", test_freshness_label),
    ("sensitive_targets_are_isolated", test_sensitive_targets_are_isolated),
    ("target_suppression", test_target_suppression),
]


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="campus-agent-decision-")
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
