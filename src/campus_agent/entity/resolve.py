"""实体归并：跨来源的课程与账号对齐。

这是融合的地基 —— 一门课在四个平台有四个名字，一个学生在四个平台有四个 ID。
本模块只**提出候选**，不自动落定（除非是完全确定的等价）。

设计原则：
  - 归一化（去空白/标点/全角半角/大小写）优先于相似度。
  - 相似度用中文字符二元组 Jaccard，对中文课程名比编辑距离更稳。
  - 每个候选都要带**可解释的理由**，人工确认时一眼能看懂为什么被提议。
  - 低于阈值的永不自动连接；宁可不合并，不要推错人。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable

from ..models import Account, Course, CourseAlias, Platform

# ---------------------------------------------------------------- 归一化

_PUNCT = re.compile(r"[\s\-_·．、,，.。;；:：!！?？'\"“”‘’()（）\[\]【】<>《》/\\|+*#@~`$%^&]")
_CJK_RANGE = ("\u4e00", "\u9fff")


def normalize_name(text: str | None) -> str:
    """归一化课程名/姓名：全角转半角、去标点空白、转小写。"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text)
    s = _PUNCT.sub("", s)
    return s.lower()


def bigrams(text: str) -> set[str]:
    """字符二元组集合。中文短串用 bigram 比 unigram 稳。"""
    s = normalize_name(text)
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


def jaccard(a: str | None, b: str | None) -> float:
    ga, gb = bigrams(a or ""), bigrams(b or "")
    if not ga or not gb:
        return 0.0
    inter = len(ga & gb)
    union = len(ga | gb)
    return inter / union if union else 0.0


def is_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


# ---------------------------------------------------------------- 候选


@dataclass
class CourseAliasCandidate:
    platform: Platform
    platform_course_id: str
    raw_name: str
    course_id: str | None
    course_name: str | None
    score: float
    reasons: list[str] = field(default_factory=list)
    auto: bool = False

    def as_dict(self) -> dict:
        return {
            "platform": self.platform.value,
            "platform_course_id": self.platform_course_id,
            "raw_name": self.raw_name,
            "course_id": self.course_id,
            "course_name": self.course_name,
            "score": round(self.score, 3),
            "reasons": list(self.reasons),
            "auto": self.auto,
        }


@dataclass
class AccountLinkCandidate:
    account_id: str
    platform: Platform
    external_id: str
    display_name: str
    score: float
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "account_id": self.account_id,
            "platform": self.platform.value,
            "external_id": self.external_id,
            "display_name": self.display_name,
            "score": round(self.score, 3),
            "reasons": list(self.reasons),
        }


# ---------------------------------------------------------------- 课程归并


def score_course_pair(
    *,
    raw_name: str,
    raw_code: str | None,
    raw_term: str | None,
    raw_teachers: Iterable[str],
    course: Course,
) -> tuple[float, list[str]]:
    """给「一个来源里的课程」与「库里已有课程」打分。返回 (分数, 理由)。"""
    reasons: list[str] = []
    score = 0.0

    n_raw = normalize_name(raw_name)
    n_cur = normalize_name(course.name)

    # 1) 课程代码一致 —— 最硬的证据
    if raw_code and course.code and raw_code.strip().upper() == course.code.strip().upper():
        score += 0.55
        reasons.append(f"课程代码一致（{raw_code}）")

    # 2) 归一化名称一致度
    if n_raw and n_raw == n_cur:
        score += 0.65
        reasons.append(f"课程名归一化后完全一致（{raw_name}）")
    elif n_raw and n_cur and (n_raw in n_cur or n_cur in n_raw):
        score += 0.35
        reasons.append(f"课程名互为子串（{raw_name} ↔ {course.name}）")
    else:
        sim = jaccard(raw_name, course.name)
        if sim >= 0.2:
            score += 0.65 * min(sim / 0.6, 1.0)
            reasons.append(f"课程名相似度 {sim:.2f}")

    # 3) 学期一致 —— 不一致是强负信号
    if raw_term and course.term:
        if raw_term.strip() == course.term.strip():
            score += 0.10
            reasons.append(f"学期一致（{raw_term}）")
        else:
            score -= 0.30
            reasons.append(f"学期不一致（{raw_term} vs {course.term}）")

    # 4) 任课教师命中
    raw_t = {normalize_name(t) for t in raw_teachers if t}
    cur_t = {normalize_name(t) for t in course.teacher_names if t}
    hit = raw_t & cur_t
    if hit:
        score += 0.10
        reasons.append(f"任课教师命中（{'、'.join(sorted(hit))}）")

    return max(0.0, min(score, 1.0)), reasons


def propose_course_aliases(
    courses: list[Course],
    aliases: list[CourseAlias],
    *,
    auto_threshold: float = 0.95,
    propose_threshold: float = 0.60,
    context: dict[tuple[str, str], dict] | None = None,
) -> list[CourseAliasCandidate]:
    """给尚未挂到课程上的别名提出归并候选。

    - score ≥ auto_threshold：判为同一门课（完全一致才允许自动），返回 auto=True
    - propose_threshold ≤ score < auto_threshold：作为候选交给人确认
    - 其余：不提

    `context` 形如 `{("xxt", "x1"): {"code": "CS301", "term": "2026-秋", "teachers": ["王老师"]}}`，
    补充别名本身不带的信息（平台导出往往只有课程名）。
    """
    context = context or {}
    linked = {
        (a.platform.value, a.platform_course_id)
        for a in aliases
        if getattr(a, "course_id", None)
    }

    out: list[CourseAliasCandidate] = []
    for alias in aliases:
        key = (alias.platform.value, alias.platform_course_id)
        if key in linked:
            continue
        ctx = context.get(key, {})
        best: CourseAliasCandidate | None = None
        for course in courses:
            score, reasons = score_course_pair(
                raw_name=alias.raw_name,
                raw_code=ctx.get("code"),
                raw_term=ctx.get("term"),
                raw_teachers=ctx.get("teachers", ()),
                course=course,
            )
            if score <= 0:
                continue
            cand = CourseAliasCandidate(
                platform=alias.platform,
                platform_course_id=alias.platform_course_id,
                raw_name=alias.raw_name,
                course_id=course.id,
                course_name=course.name,
                score=score,
                reasons=reasons,
                auto=score >= auto_threshold,
            )
            if best is None or cand.score > best.score:
                best = cand
        if best is not None and best.score >= propose_threshold:
            out.append(best)
    return sorted(out, key=lambda c: -c.score)


# ---------------------------------------------------------------- 账号归并


def score_account_pair(
    *,
    external_id: str,
    display_name: str,
    identifier_hint: str | None,
    account: Account,
) -> tuple[float, list[str]]:
    """把一个平台账号与库里的人对上。

    优先级：学号/工号 > 手机号 > 姓名+单位 > 姓名
    姓名单独不足以认定（重名太多）。
    """
    reasons: list[str] = []
    score = 0.0

    hint = (identifier_hint or "").strip()
    if hint and account.student_no and hint == account.student_no:
        score += 0.6
        reasons.append(f"学号一致（{hint}）")
    if hint and account.staff_no and hint == account.staff_no:
        score += 0.6
        reasons.append(f"工号一致（{hint}）")

    if hint and account.student_no and hint != account.student_no:
        # 可能是手机号：与学号无关，单独给弱信号
        if len(hint) >= 7 and hint[-4:].isdigit():
            score += 0.15
            reasons.append("疑似手机号后缀，仅弱信号")

    if display_name and account.display_name:
        if normalize_name(display_name) == normalize_name(account.display_name):
            score += 0.25
            reasons.append(f"姓名一致（{display_name}）")
        else:
            sim = jaccard(display_name, account.display_name)
            if sim >= 0.6:
                score += 0.10
                reasons.append(f"姓名相似度 {sim:.2f}")

    return max(0.0, min(score, 1.0)), reasons


def propose_account_links(
    accounts: list[Account],
    platform_accounts: list[dict],
    *,
    propose_threshold: float = 0.60,
    auto_threshold: float = 0.95,
) -> list[AccountLinkCandidate]:
    """给未确认的平台账号提出归属候选。

    `platform_accounts` 每项形如：
        {"platform": "xxt", "external_id": "12345", "display_name": "张三", "identifier_hint": "20240101"}
    """
    known = {
        (pa.platform.value, pa.external_id)
        for acc in accounts
        for pa in acc.platform_accounts
        if pa.verified
    }
    out: list[AccountLinkCandidate] = []
    for pa in platform_accounts:
        key = (pa.get("platform"), pa.get("external_id"))
        if key in known:
            continue
        platform = Platform(pa["platform"])
        best: AccountLinkCandidate | None = None
        for acc in accounts:
            score, reasons = score_account_pair(
                external_id=pa.get("external_id", ""),
                display_name=pa.get("display_name") or "",
                identifier_hint=pa.get("identifier_hint"),
                account=acc,
            )
            if score <= 0:
                continue
            cand = AccountLinkCandidate(
                account_id=acc.id,
                platform=platform,
                external_id=pa.get("external_id", ""),
                display_name=pa.get("display_name") or "",
                score=score,
                reasons=reasons,
            )
            if best is None or cand.score > best.score:
                best = cand
        if best is not None and best.score >= propose_threshold:
            out.append(best)
    return sorted(out, key=lambda c: -c.score)
