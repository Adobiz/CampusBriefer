"""实体归并测试（无 pytest，直接 python3 tests/test_entity.py 运行）。"""

from __future__ import annotations

import sys
from datetime import datetime, timezone

sys.path.insert(0, "src")

from campus_agent.entity.resolve import (  # noqa: E402
    jaccard,
    normalize_name,
    propose_account_links,
    propose_course_aliases,
    score_account_pair,
    score_course_pair,
)
from campus_agent.models import Account, Course, CourseAlias, Platform  # noqa: E402

PASSED = 0
FAILED = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"PASS {name}")
    else:
        FAILED += 1
        print(f"FAIL {name} {detail}")


def test_normalize() -> None:
    check(
        "归一化去标点空白与全角",
        normalize_name("《数据结构》  （第３版）") == normalize_name("数据结构(第3版)"),
        repr(normalize_name("《数据结构》  （第３版）")),
    )
    check("空值安全", normalize_name(None) == "" and normalize_name("") == "")


def test_jaccard() -> None:
    check("完全相同=1.0", jaccard("数据结构", "数据结构") == 1.0)
    check("完全不同≈0", jaccard("数据结构", "高等数学") < 0.2)
    check("近名中相似度居中", 0.2 < jaccard("数据结构", "数据结构基础") < 1.0)


def test_course_scoring() -> None:
    course = Course(
        id="crs_1",
        code="CS301",
        name="数据结构",
        term="2026-秋",
        teacher_names=["王老师"],
    )
    score, reasons = score_course_pair(
        raw_name="数据结构",
        raw_code="CS301",
        raw_term="2026-秋",
        raw_teachers=["王老师"],
        course=course,
    )
    check("全命中分数高", score >= 0.9, f"score={score}")
    check("理由可解释且非空", bool(reasons) and all(r for r in reasons), str(reasons))
    check(
        "理由含代码一致",
        any("课程代码" in r for r in reasons),
        str(reasons),
    )

    score2, reasons2 = score_course_pair(
        raw_name="高等数学",
        raw_code=None,
        raw_term="2025-秋",
        raw_teachers=[],
        course=course,
    )
    check("学期不一致扣分", score2 < 0.5, f"score={score2}")
    check(
        "学期不一致被记录",
        any("学期不一致" in r for r in reasons2),
        str(reasons2),
    )


def test_alias_proposals() -> None:
    courses = [
        Course(id="crs_1", code="CS301", name="数据结构", term="2026-秋", teacher_names=["王老师"]),
        Course(id="crs_2", code="M201", name="高等数学", term="2026-秋", teacher_names=["李老师"]),
        Course(id="crs_3", code="CS301A", name="数据结构（上）", term="2026-秋", teacher_names=["王老师"]),
    ]
    aliases = [
        CourseAlias(platform=Platform.XXT, platform_course_id="x1", raw_name="数据结构"),
        CourseAlias(platform=Platform.ZHIDAO, platform_course_id="z1", raw_name=" 数据结构 （上）"),
        CourseAlias(platform=Platform.YBK, platform_course_id="y1", raw_name="完全无关的名字"),
        # 已挂载的别名不应再被提议
        CourseAlias(
            platform=Platform.XXT,
            platform_course_id="x2",
            raw_name="数据结构",
            course_id="crs_1",
        ),
    ]
    context = {
        ("xxt", "x1"): {"code": "CS301", "term": "2026-秋", "teachers": ["王老师"]},
        ("zhidao", "z1"): {"term": "2026-秋"},
    }
    cands = propose_course_aliases(
        courses, aliases, auto_threshold=0.95, propose_threshold=0.6, context=context
    )
    by_key = {(c.platform.value, c.platform_course_id): c for c in cands}
    check("代码加同名可自动认定", ("xxt", "x1") in by_key, str(list(by_key)))
    if ("xxt", "x1") in by_key:
        check("自动认定指向正确课程", by_key[("xxt", "x1")].course_id == "crs_1")
        check("自动认定分数达标", by_key[("xxt", "x1")].score >= 0.95, str(by_key[("xxt", "x1")].score))
        check("自动认定标记为 auto", by_key[("xxt", "x1")].auto is True)
    check("近似名进入候选", ("zhidao", "z1") in by_key, str(list(by_key)))
    if ("zhidao", "z1") in by_key:
        check("近似名归到更贴近的课程", by_key[("zhidao", "z1")].course_id == "crs_3",
              by_key[("zhidao", "z1")].course_id)
        check("近似名不自动认定", by_key[("zhidao", "z1")].auto is False)
    check("无关名不提议", ("ybk", "y1") not in by_key, str(list(by_key)))
    check("已挂载别名不重复提议", ("xxt", "x2") not in by_key, str(list(by_key)))
    check("候选都带理由", all(c.reasons for c in cands), str([c.as_dict() for c in cands]))


def test_account_scoring() -> None:
    acc = Account(
        id="acc_1",
        display_name="张三",
        student_no="20240101",
        role="student",
    )
    score, reasons = score_account_pair(
        external_id="u1",
        display_name="张三",
        identifier_hint="20240101",
        account=acc,
    )
    check("学号一致分数高", score >= 0.8, f"score={score}")
    check("理由含学号", any("学号" in r for r in reasons), str(reasons))

    score2, reasons2 = score_account_pair(
        external_id="u2",
        display_name="张三",
        identifier_hint=None,
        account=acc,
    )
    check("仅姓名不足以认定", score2 < 0.6, f"score={score2}")
    check("仅姓名时记录了姓名理由", any("姓名" in r for r in reasons2), str(reasons2))


def test_account_proposals() -> None:
    accounts = [
        Account(id="acc_1", display_name="张三", student_no="20240101"),
        Account(id="acc_2", display_name="李四", student_no="20240102"),
    ]
    platform_accounts = [
        {"platform": "xxt", "external_id": "u1", "display_name": "张三", "identifier_hint": "20240101"},
        {"platform": "zhidao", "external_id": "v1", "display_name": "王五", "identifier_hint": "20240999"},
    ]
    cands = propose_account_links(accounts, platform_accounts, propose_threshold=0.6)
    check("学号一致的账号被提议", len(cands) == 1, str([c.as_dict() for c in cands]))
    if cands:
        check("候选指向正确的人", cands[0].account_id == "acc_1", cands[0].account_id)
        check("候选带理由", bool(cands[0].reasons))


def main() -> int:
    for fn in [
        test_normalize,
        test_jaccard,
        test_course_scoring,
        test_alias_proposals,
        test_account_scoring,
        test_account_proposals,
    ]:
        fn()
    print(f"\n结果: {PASSED}/{PASSED + FAILED} 通过")
    if FAILED:
        print("存在失败用例")
        return 1
    print("全部通过 (exit 0)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
