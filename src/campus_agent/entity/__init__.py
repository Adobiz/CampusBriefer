"""实体归并（跨来源对齐）。"""

from .resolve import (
    AccountLinkCandidate,
    CourseAliasCandidate,
    bigrams,
    is_cjk,
    jaccard,
    normalize_name,
    propose_account_links,
    propose_course_aliases,
    score_account_pair,
    score_course_pair,
)

__all__ = [
    "AccountLinkCandidate",
    "CourseAliasCandidate",
    "bigrams",
    "is_cjk",
    "jaccard",
    "normalize_name",
    "propose_account_links",
    "propose_course_aliases",
    "score_account_pair",
    "score_course_pair",
]
