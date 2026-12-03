"""统一数据模型 —— 与 schema/canonical.schema.yaml 保持一一对应。

这里只放"热路径"上会用到的实体。YAML 是契约文档，本文件是运行时代码。
两边不一致时，以 YAML 为准并修这里。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def content_hash(*parts: Any) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(json.dumps(p, sort_keys=True, ensure_ascii=False, default=str).encode())
        h.update(b"\x00")
    return h.hexdigest()


class Platform(str, Enum):
    DINGTALK = "dingtalk"
    XXT = "xxt"
    ZHIDAO = "zhidao"
    YBK = "ybk"
    MANUAL = "manual"


class Role(str, Enum):
    STUDENT = "student"
    TEACHER = "teacher"
    STAFF = "staff"
    HR = "hr"
    ADMIN = "admin"


class ItemKind(str, Enum):
    ASSIGNMENT = "assignment"
    EXAM = "exam"
    QUIZ = "quiz"
    ATTENDANCE = "attendance"
    LIVE = "live"
    NOTICE = "notice"
    ADMIN = "admin"
    HOMEWORK_REVIEW = "homework_review"
    OTHER = "other"


class ItemStatus(str, Enum):
    OPEN = "open"
    DONE = "done"
    CANCELLED = "cancelled"
    CONFLICT = "conflict"
    EXPIRED = "expired"


class EvidenceType(str, Enum):
    API = "api"
    EMAIL = "email"
    EXPORT = "export"
    EXPORT_AUTOMATION = "export_automation"
    RPA = "rpa"
    MANUAL = "manual"


class SourceTier(str, Enum):
    """来源时效等级。教学平台只有批量供数（export），钉钉是实时（realtime）。"""

    REALTIME = "realtime"
    EXPORT = "export"
    MANUAL = "manual"


class DataClass(str, Enum):
    PUBLIC = "public"
    INTERNAL = "internal"
    SENSITIVE = "sensitive"
    RESTRICTED = "restricted"


class RawEvent(BaseModel):
    """采集层产出。未加工。"""

    platform: Platform
    event_type: str
    external_id: str
    occurred_at: datetime
    fetched_at: datetime = Field(default_factory=utcnow)
    actor: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    raw_ref: str | None = None
    raw_hash: str = ""
    source_tier: SourceTier = SourceTier.REALTIME

    def dedup_key(self) -> str:
        return content_hash(self.platform.value, self.event_type, self.payload)

    def ensure_hash(self) -> str:
        if not self.raw_hash:
            self.raw_hash = content_hash(self.platform.value, self.external_id, self.payload)
        return self.raw_hash


class PlatformAccount(BaseModel):
    platform: Platform
    external_id: str
    identifier_hint: str | None = None
    link_confidence: float = 0.0
    verified: bool = False


class Account(BaseModel):
    id: str
    display_name: str
    student_no: str | None = None
    staff_no: str | None = None
    role: Role = Role.STUDENT
    org_unit: str | None = None
    data_class: DataClass = DataClass.INTERNAL
    platform_accounts: list[PlatformAccount] = Field(default_factory=list)


class CourseAlias(BaseModel):
    platform: Platform
    platform_course_id: str
    raw_name: str
    short_name: str | None = None
    course_id: str | None = None
    link_confidence: float = 0.0
    verified: bool = False
    proposed_by: str | None = None


class Course(BaseModel):
    id: str
    code: str | None = None
    name: str
    term: str | None = None
    org_unit: str | None = None
    teacher_names: list[str] = Field(default_factory=list)
    aliases: list[CourseAlias] = Field(default_factory=list)


class Source(BaseModel):
    """一条抽取结论的证据。溯源与去重的物理载体。"""

    platform: Platform
    external_id: str
    evidence_type: EvidenceType = EvidenceType.API
    url: str | None = None
    published_at: datetime | None = None
    fetched_at: datetime = Field(default_factory=utcnow)
    raw_hash: str = ""
    excerpt: str | None = None
    span: str | None = None
    snapshot_ref: str | None = None
    authoritative: bool = False


class ConflictValue(BaseModel):
    value: str
    platform: Platform
    source_ref: str | None = None


class Conflict(BaseModel):
    field: str
    values: list[ConflictValue] = Field(default_factory=list)
    resolution: str | None = None
    needs_human: bool = False


class Item(BaseModel):
    """统一事务。作业/考试/待办/公告/行政事务都在这里。"""

    id: str
    kind: ItemKind = ItemKind.OTHER
    title: str
    body_raw: str | None = None
    summary_l1: str | None = None
    summary_l2: str | None = None
    course_id: str | None = None
    owner_account_id: str | None = None
    audience_account_ids: list[str] = Field(default_factory=list)
    audience_roles: list[Role] = Field(default_factory=list)
    start_at: datetime | None = None
    due_at: datetime | None = None
    timezone: str = "Asia/Shanghai"
    due_expr_raw: str | None = None
    due_anchor_at: datetime | None = None
    status: ItemStatus = ItemStatus.OPEN
    source_tier: SourceTier = SourceTier.REALTIME
    data_as_of: datetime | None = None
    importance: float = 0.5
    confidence: float = 0.0
    requires_confirmation: bool = False
    data_class: DataClass = DataClass.INTERNAL
    priority_score: float = 0.0
    priority_reasons: list[str] = Field(default_factory=list)
    sources: list[Source] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    supersedes: list[str] = Field(default_factory=list)
    superseded_by: str | None = None
    first_seen_at: datetime = Field(default_factory=utcnow)
    last_updated_at: datetime = Field(default_factory=utcnow)


class Grade(BaseModel):
    id: str
    account_id: str
    course_id: str
    score: float | None = None
    max_score: float | None = None
    grade_point: float | None = None
    published_at: datetime | None = None
    visible: bool = False
    data_class: DataClass = DataClass.SENSITIVE


class Document(BaseModel):
    id: str
    name: str
    mime: str | None = None
    size_bytes: int | None = None
    sha256: str = ""
    storage_path: str = ""
    owner_platform: Platform = Platform.MANUAL
    data_class: DataClass = DataClass.INTERNAL
    item_id: str | None = None
    expires_at: datetime | None = None


class ReviewTask(BaseModel):
    """人工确认队列。低置信或高风险事项进这里，不自动推送。"""

    id: str
    item_id: str
    reason: str
    suggested_action: str | None = None
    state: str = "pending"
    reviewer_account_id: str | None = None
    decided_at: datetime | None = None


class SyncState(BaseModel):
    platform: Platform
    account_id: str
    cursor: str | None = None
    last_pull_at: datetime | None = None
    last_reconcile_at: datetime | None = None
    parse_failure_rate: float = 0.0
    health: str = "ok"


class ImportRun(BaseModel):
    """批量导入批次。教学平台只能经导出文件进入系统，批次即版本。"""

    id: str
    platform: Platform
    source_label: str | None = None
    period_start: datetime | None = None
    period_end: datetime | None = None
    fetched_at: datetime = Field(default_factory=utcnow)
    file_sha256: str | None = None
    row_count: int = 0
    imported_count: int = 0
    mapping_version: str | None = None
    mapping_json: dict[str, Any] | None = None
    notes: str | None = None
