"""外发云端模型前的 PII（个人敏感信息）脱敏与还原。

设计约束（docs/ARCHITECTURE.md §8）：
- 外送云端模型前，把手机号、身份证号、邮箱、带标签的学号/工号替换为占位符；
- 本地模型（Ollama / vLLM）路由默认跳过脱敏以保持最高抽取精度；
- 返回可逆映射表，便于把模型输出还原回原文口径，同时保证溯源校验能对上原文。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# 按匹配特异性从高到低排列，避免短数字误吞长证件号。
_ID_CARD_RE = re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_LABELED_ID_RE = re.compile(r"((?:学号|工号|员工编号|证件号)\s*[:：]?\s*)([A-Za-z0-9_-]{6,20})")


@dataclass
class RedactionResult:
    """一次脱敏的结果与可逆映射。"""

    original_text: str
    redacted_text: str
    token_to_original: dict[str, str] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def has_redactions(self) -> bool:
        return bool(self.token_to_original)

    def restore(self, text: str) -> str:
        """把占位符还原为原始值。"""
        if not text or not self.token_to_original:
            return text
        restored = text
        # 先替较长占位符，避免前缀冲突。
        for token in sorted(self.token_to_original, key=len, reverse=True):
            restored = restored.replace(token, self.token_to_original[token])
        return restored


class PIIRedactor:
    """确定性正则 PII 脱敏器（无外部依赖）。"""

    def redact(self, text: str) -> RedactionResult:
        if not text:
            return RedactionResult(original_text="", redacted_text="")

        token_to_original: dict[str, str] = {}
        value_to_token: dict[str, str] = {}
        counts: dict[str, int] = {}

        def _alloc(kind: str, raw: str) -> str:
            if raw in value_to_token:
                return value_to_token[raw]
            idx = counts.get(kind, 0) + 1
            counts[kind] = idx
            token = f"[{kind}_{idx}]"
            token_to_original[token] = raw
            value_to_token[raw] = token
            return token

        out = text
        out = _ID_CARD_RE.sub(lambda m: _alloc("ID_CARD", m.group(0)), out)
        out = _PHONE_RE.sub(lambda m: _alloc("PHONE", m.group(0)), out)
        out = _EMAIL_RE.sub(lambda m: _alloc("EMAIL", m.group(0)), out)
        out = _LABELED_ID_RE.sub(
            lambda m: f"{m.group(1)}{_alloc('USER_NO', m.group(2))}",
            out,
        )

        return RedactionResult(
            original_text=text,
            redacted_text=out,
            token_to_original=token_to_original,
            counts=counts,
        )


__all__ = ["PIIRedactor", "RedactionResult"]
