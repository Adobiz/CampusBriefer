"""规范化存储层 —— SQLite。

设计约束（见 docs/ARCHITECTURE.md §4 / §8）：

- `events` 是原始事件流，`(platform, external_id)` 唯一，是**硬键幂等**的落点。
- `items` / `item_sources` 是融合结果与溯源证据。
- `audit_log` 只允许 INSERT：DDL 里挂了 BEFORE UPDATE / BEFORE DELETE 触发器，
  任何修改/删除都会被 SQLite 直接 ABORT。
- 每条方法开一条短连接（`:memory:` 例外，复用同一条连接），避免跨线程共享句柄。
- 时间统一以 ISO 8601 字符串存库；读回时补上时区（naive 视为 Asia/Shanghai）。

说明：`items` 额外带一列 `merge_key`（JSON：归一化标题 + course_key）。
canonical schema 没有这个字段，但它只是软键去重的**派生索引**，
不替代也不改名任何既有字段；不存它就得在每次去重时重新猜课程名，无法稳定复现。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .models import (
    Account,
    Conflict,
    Course,
    CourseAlias,
    DataClass,
    EvidenceType,
    Item,
    ItemKind,
    ItemStatus,
    Platform,
    PlatformAccount,
    RawEvent,
    Role,
    Source,
    SyncState,
    content_hash,
    utcnow,
)

# 固定 +08:00：中国无夏令时，不依赖 tzdata 是否安装。
TZ_CN = timezone(timedelta(hours=8))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id            TEXT PRIMARY KEY,
    platform      TEXT NOT NULL,
    external_id   TEXT NOT NULL,
    event_type    TEXT NOT NULL,
    occurred_at   TEXT,
    fetched_at    TEXT,
    actor         TEXT,
    payload_json  TEXT NOT NULL DEFAULT '{}',
    raw_ref       TEXT,
    raw_hash      TEXT,
    dedup_key     TEXT,
    processed     INTEGER NOT NULL DEFAULT 0,
    item_id       TEXT,
    created_at    TEXT NOT NULL,
    UNIQUE (platform, external_id)
);
CREATE INDEX IF NOT EXISTS idx_events_item  ON events (item_id);
CREATE INDEX IF NOT EXISTS idx_events_dedup ON events (dedup_key);
CREATE INDEX IF NOT EXISTS idx_events_raw_hash ON events (raw_hash);

CREATE TABLE IF NOT EXISTS items (
    id                    TEXT PRIMARY KEY,
    kind                  TEXT NOT NULL,
    title                 TEXT NOT NULL,
    body_raw              TEXT,
    summary_l1            TEXT,
    summary_l2            TEXT,
    course_id             TEXT,
    owner_account_id      TEXT,
    audience_json         TEXT NOT NULL DEFAULT '{}',
    start_at              TEXT,
    due_at                TEXT,
    timezone              TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    due_expr_raw          TEXT,
    due_anchor_at         TEXT,
    status                TEXT NOT NULL DEFAULT 'open',
    importance            REAL NOT NULL DEFAULT 0.5,
    confidence            REAL NOT NULL DEFAULT 0.0,
    requires_confirmation INTEGER NOT NULL DEFAULT 0,
    data_class            TEXT NOT NULL DEFAULT 'internal',
    priority_score        REAL NOT NULL DEFAULT 0.0,
    priority_json         TEXT NOT NULL DEFAULT '[]',
    conflicts_json        TEXT NOT NULL DEFAULT '[]',
    supersedes_json       TEXT NOT NULL DEFAULT '[]',
    superseded_by         TEXT,
    first_seen_at         TEXT NOT NULL,
    last_updated_at       TEXT NOT NULL,
    merge_key             TEXT
);
CREATE INDEX IF NOT EXISTS idx_items_status_kind ON items (status, kind);
CREATE INDEX IF NOT EXISTS idx_items_due_at ON items (due_at);
CREATE INDEX IF NOT EXISTS idx_items_course ON items (course_id);

CREATE TABLE IF NOT EXISTS item_sources (
    id            TEXT PRIMARY KEY,
    item_id       TEXT NOT NULL,
    platform      TEXT NOT NULL,
    external_id   TEXT NOT NULL,
    evidence_type TEXT NOT NULL DEFAULT 'api',
    url           TEXT,
    published_at  TEXT,
    fetched_at    TEXT,
    raw_hash      TEXT,
    excerpt       TEXT,
    span          TEXT,
    snapshot_ref  TEXT,
    authoritative INTEGER NOT NULL DEFAULT 0,
    UNIQUE (item_id, platform, external_id)
);
CREATE INDEX IF NOT EXISTS idx_sources_item ON item_sources (item_id);
CREATE INDEX IF NOT EXISTS idx_sources_platform_ext ON item_sources (platform, external_id);

CREATE TABLE IF NOT EXISTS courses (
    id                TEXT PRIMARY KEY,
    code              TEXT,
    name              TEXT NOT NULL,
    term              TEXT,
    org_unit          TEXT,
    teacher_names_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS course_aliases (
    platform           TEXT NOT NULL,
    platform_course_id TEXT NOT NULL,
    raw_name           TEXT NOT NULL,
    short_name         TEXT,
    course_id          TEXT NOT NULL,
    PRIMARY KEY (platform, platform_course_id)
);
CREATE INDEX IF NOT EXISTS idx_aliases_course ON course_aliases (course_id);

CREATE TABLE IF NOT EXISTS accounts (
    id           TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    student_no   TEXT,
    staff_no     TEXT,
    role         TEXT NOT NULL DEFAULT 'student',
    org_unit     TEXT,
    data_class   TEXT NOT NULL DEFAULT 'internal'
);

CREATE TABLE IF NOT EXISTS account_platform_accounts (
    account_id       TEXT NOT NULL,
    platform         TEXT NOT NULL,
    external_id      TEXT NOT NULL,
    identifier_hint  TEXT,
    link_confidence  REAL NOT NULL DEFAULT 0.0,
    verified         INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (account_id, platform, external_id)
);

CREATE TABLE IF NOT EXISTS sync_state (
    platform           TEXT NOT NULL,
    account_id         TEXT NOT NULL,
    cursor             TEXT,
    last_pull_at       TEXT,
    last_reconcile_at  TEXT,
    parse_failure_rate REAL NOT NULL DEFAULT 0.0,
    health             TEXT NOT NULL DEFAULT 'ok',
    PRIMARY KEY (platform, account_id)
);

CREATE TABLE IF NOT EXISTS review_tasks (
    id                   TEXT PRIMARY KEY,
    item_id              TEXT NOT NULL,
    reason               TEXT NOT NULL,
    suggested_action     TEXT,
    state                TEXT NOT NULL DEFAULT 'pending',
    reviewer_account_id  TEXT,
    decided_at           TEXT
);
CREATE INDEX IF NOT EXISTS idx_review_state ON review_tasks (state);

CREATE TABLE IF NOT EXISTS audit_log (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    at                TEXT NOT NULL,
    actor_account_id  TEXT,
    action            TEXT NOT NULL,
    target_type       TEXT NOT NULL,
    target_id         TEXT,
    detail_json       TEXT,
    ip                TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_target ON audit_log (target_type, target_id);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log (action);

-- 审计不可改不可删：只允许 INSERT。
CREATE TRIGGER IF NOT EXISTS audit_log_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: UPDATE is forbidden');
END;
CREATE TRIGGER IF NOT EXISTS audit_log_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: DELETE is forbidden');
END;

CREATE TABLE IF NOT EXISTS import_runs (
    id              TEXT PRIMARY KEY,
    platform        TEXT NOT NULL,
    source_label    TEXT NOT NULL,
    period_start    TEXT,
    period_end      TEXT,
    fetched_at      TEXT NOT NULL,
    row_count       INTEGER NOT NULL DEFAULT 0,
    mapping_json    TEXT,
    notes           TEXT,
    file_sha256     TEXT,
    mapping_version TEXT,
    imported_count  INTEGER NOT NULL DEFAULT 0,
    period          TEXT
);
"""

_ITEM_INSERT = """
INSERT INTO items (
    id, kind, title, body_raw, summary_l1, summary_l2, course_id, owner_account_id,
    audience_json, start_at, due_at, timezone, due_expr_raw, due_anchor_at, status,
    importance, confidence, requires_confirmation, data_class, priority_score,
    priority_json, conflicts_json, supersedes_json, superseded_by,
    first_seen_at, last_updated_at, merge_key
) VALUES (
    :id, :kind, :title, :body_raw, :summary_l1, :summary_l2, :course_id, :owner_account_id,
    :audience_json, :start_at, :due_at, :timezone, :due_expr_raw, :due_anchor_at, :status,
    :importance, :confidence, :requires_confirmation, :data_class, :priority_score,
    :priority_json, :conflicts_json, :supersedes_json, :superseded_by,
    :first_seen_at, :last_updated_at, NULL
)
"""

# 注意：UPDATE 不动 merge_key（由 set_merge_key 单独维护）。
_ITEM_UPDATE = """
UPDATE items SET
    kind = :kind, title = :title, body_raw = :body_raw,
    summary_l1 = :summary_l1, summary_l2 = :summary_l2,
    course_id = :course_id, owner_account_id = :owner_account_id,
    audience_json = :audience_json, start_at = :start_at, due_at = :due_at,
    timezone = :timezone, due_expr_raw = :due_expr_raw, due_anchor_at = :due_anchor_at,
    status = :status, importance = :importance, confidence = :confidence,
    requires_confirmation = :requires_confirmation, data_class = :data_class,
    priority_score = :priority_score, priority_json = :priority_json,
    conflicts_json = :conflicts_json, supersedes_json = :supersedes_json,
    superseded_by = :superseded_by, first_seen_at = :first_seen_at,
    last_updated_at = :last_updated_at
WHERE id = :id
"""


# ---------------------------------------------------------------- 小工具


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _loads(text: Any, default: Any) -> Any:
    if text in (None, ""):
        return default
    if isinstance(text, (list, dict)):
        return text
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _iso(dt: Any) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return dt.isoformat()
    return str(dt)


def _dt(value: Any) -> datetime | None:
    """把库里的 ISO 字符串读成带时区 datetime。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_CN)
    return dt


def _enum_value(value: Any, enum_cls: type) -> str:
    if isinstance(value, enum_cls):
        return value.value
    return enum_cls(str(value)).value


def _item_row(item: Item) -> dict[str, Any]:
    return {
        "id": item.id,
        "kind": _enum_value(item.kind, ItemKind),
        "title": item.title,
        "body_raw": item.body_raw,
        "summary_l1": item.summary_l1,
        "summary_l2": item.summary_l2,
        "course_id": item.course_id,
        "owner_account_id": item.owner_account_id,
        "audience_json": _dumps(
            {
                "account_ids": list(item.audience_account_ids),
                "roles": [r.value for r in item.audience_roles],
            }
        ),
        "start_at": _iso(item.start_at),
        "due_at": _iso(item.due_at),
        "timezone": item.timezone,
        "due_expr_raw": item.due_expr_raw,
        "due_anchor_at": _iso(item.due_anchor_at),
        "status": _enum_value(item.status, ItemStatus),
        "importance": float(item.importance),
        "confidence": float(item.confidence),
        "requires_confirmation": int(bool(item.requires_confirmation)),
        "data_class": _enum_value(item.data_class, DataClass),
        "priority_score": float(item.priority_score),
        "priority_json": _dumps(list(item.priority_reasons)),
        "conflicts_json": _dumps([c.model_dump(mode="json") for c in item.conflicts]),
        "supersedes_json": _dumps(list(item.supersedes)),
        "superseded_by": item.superseded_by,
        "first_seen_at": _iso(item.first_seen_at),
        "last_updated_at": _iso(item.last_updated_at),
    }


def _row_sources(conn: sqlite3.Connection, item_id: str) -> list[Source]:
    rows = conn.execute(
        "SELECT * FROM item_sources WHERE item_id = ? "
        "ORDER BY (published_at IS NULL), published_at, id",
        (item_id,),
    ).fetchall()
    out: list[Source] = []
    for row in rows:
        out.append(
            Source(
                platform=Platform(row["platform"]),
                external_id=row["external_id"],
                evidence_type=row["evidence_type"],
                url=row["url"],
                published_at=_dt(row["published_at"]),
                fetched_at=_dt(row["fetched_at"]) or utcnow(),
                raw_hash=row["raw_hash"] or "",
                excerpt=row["excerpt"],
                span=row["span"],
                snapshot_ref=row["snapshot_ref"],
                authoritative=bool(row["authoritative"]),
            )
        )
    return out


def _row_item(conn: sqlite3.Connection, row: sqlite3.Row) -> Item:
    audience = _loads(row["audience_json"], {})
    if not isinstance(audience, dict):
        audience = {}
    raw_conflicts = _loads(row["conflicts_json"], [])
    conflicts: list[Conflict] = []
    for entry in raw_conflicts if isinstance(raw_conflicts, list) else []:
        try:
            conflicts.append(Conflict.model_validate(entry))
        except Exception:  # 历史脏数据不阻塞读取
            continue
    priority = _loads(row["priority_json"], [])
    if not isinstance(priority, list):
        priority = []
    supersedes = _loads(row["supersedes_json"], [])
    if not isinstance(supersedes, list):
        supersedes = []

    return Item(
        id=row["id"],
        kind=ItemKind(row["kind"]),
        title=row["title"],
        body_raw=row["body_raw"],
        summary_l1=row["summary_l1"],
        summary_l2=row["summary_l2"],
        course_id=row["course_id"],
        owner_account_id=row["owner_account_id"],
        audience_account_ids=list(audience.get("account_ids") or []),
        audience_roles=list(audience.get("roles") or []),
        start_at=_dt(row["start_at"]),
        due_at=_dt(row["due_at"]),
        timezone=row["timezone"],
        due_expr_raw=row["due_expr_raw"],
        due_anchor_at=_dt(row["due_anchor_at"]),
        status=ItemStatus(row["status"]),
        importance=float(row["importance"]),
        confidence=float(row["confidence"]),
        requires_confirmation=bool(row["requires_confirmation"]),
        data_class=DataClass(row["data_class"]),
        priority_score=float(row["priority_score"]),
        priority_reasons=[str(p) for p in priority],
        sources=_row_sources(conn, row["id"]),
        conflicts=conflicts,
        supersedes=[str(s) for s in supersedes],
        superseded_by=row["superseded_by"],
        first_seen_at=_dt(row["first_seen_at"]) or utcnow(),
        last_updated_at=_dt(row["last_updated_at"]) or utcnow(),
    )


# ---------------------------------------------------------------- Store


class Store:
    """SQLite 上的规范化存储。每条方法一个短连接，用完即关。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._mem: sqlite3.Connection | None = None
        if self.db_path != ":memory:":
            path = Path(self.db_path).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db_path = str(path)
        self.init()

    # -- 连接管理 -------------------------------------------------

    def _acquire(self) -> tuple[sqlite3.Connection, bool]:
        if self.db_path == ":memory:":
            if self._mem is None:
                self._mem = sqlite3.connect(":memory:", check_same_thread=False)
                self._mem.row_factory = sqlite3.Row
            return self._mem, False
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn, True

    @contextmanager
    def _cursor(self):
        conn, owned = self._acquire()
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            if owned:
                conn.close()

    def init(self) -> None:
        with self._cursor() as conn:
            conn.executescript(_SCHEMA)
            self._migrate(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """给早期建的库补列。SQLite 的 ADD COLUMN 是幂等友好的，但需要先判断。"""
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(import_runs)").fetchall()
        }
        additions = [
            ("file_sha256", "TEXT"),
            ("mapping_version", "TEXT"),
            ("imported_count", "INTEGER NOT NULL DEFAULT 0"),
            ("period", "TEXT"),
        ]
        for name, decl in additions:
            if name not in columns:
                conn.execute(f"ALTER TABLE import_runs ADD COLUMN {name} {decl}")

    def close(self) -> None:
        if self._mem is not None:
            self._mem.close()
            self._mem = None

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- events ---------------------------------------------------

    def get_event(self, platform: Platform | str, external_id: str) -> dict[str, Any] | None:
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT * FROM events WHERE platform = ? AND external_id = ?",
                (_enum_value(platform, Platform), external_id),
            ).fetchone()
        return dict(row) if row else None

    def upsert_event(self, raw: RawEvent) -> tuple[bool, str | None]:
        """写入一条原始事件。

        返回 ``(是否新事件, 已关联的 item_id)``。
        同 ``(platform, external_id)`` 已存在时返回 ``(False, item_id)``，
        并且**不产生任何新记录**（硬键幂等）。
        """
        platform = _enum_value(raw.platform, Platform)
        raw.ensure_hash()
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT item_id FROM events WHERE platform = ? AND external_id = ?",
                (platform, raw.external_id),
            ).fetchone()
            if row is not None:
                return False, row["item_id"]
            conn.execute(
                """
                INSERT INTO events (
                    id, platform, external_id, event_type, occurred_at, fetched_at,
                    actor, payload_json, raw_ref, raw_hash, dedup_key, processed,
                    item_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)
                """,
                (
                    "evt_" + content_hash(platform, raw.external_id)[:20],
                    platform,
                    raw.external_id,
                    raw.event_type,
                    _iso(raw.occurred_at),
                    _iso(raw.fetched_at),
                    raw.actor,
                    _dumps(raw.payload),
                    raw.raw_ref,
                    raw.raw_hash,
                    raw.dedup_key(),
                    _iso(utcnow()),
                ),
            )
            return True, None

    def mark_event(
        self,
        platform: Platform | str,
        external_id: str,
        item_id: str | None,
        processed: bool = True,
    ) -> None:
        with self._cursor() as conn:
            conn.execute(
                "UPDATE events SET item_id = ?, processed = ? "
                "WHERE platform = ? AND external_id = ?",
                (item_id, int(processed), _enum_value(platform, Platform), external_id),
            )

    def count_events(self) -> int:
        with self._cursor() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])

    # -- items ----------------------------------------------------

    def upsert_item(self, item: Item) -> bool:
        """插入或整行更新 item（不碰 sources / merge_key）。返回是否新建。"""
        row = _item_row(item)
        with self._cursor() as conn:
            exists = conn.execute("SELECT 1 FROM items WHERE id = ?", (item.id,)).fetchone()
            if exists is None:
                conn.execute(_ITEM_INSERT, row)
                return True
            conn.execute(_ITEM_UPDATE, row)
            return False

    def get_item(self, item_id: str) -> Item | None:
        with self._cursor() as conn:
            row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                return None
            return _row_item(conn, row)

    def list_items(
        self,
        status: ItemStatus | str | None = None,
        kind: ItemKind | str | None = None,
    ) -> list[Item]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(_enum_value(status, ItemStatus))
        if kind is not None:
            clauses.append("kind = ?")
            params.append(_enum_value(kind, ItemKind))
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._cursor() as conn:
            rows = conn.execute(
                f"SELECT * FROM items {where} ORDER BY first_seen_at, id", tuple(params)
            ).fetchall()
            return [_row_item(conn, row) for row in rows]

    def count_items(self) -> int:
        with self._cursor() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM items").fetchone()[0])

    def set_merge_key(self, item_id: str, norm_title: str, course_key: str) -> None:
        with self._cursor() as conn:
            conn.execute(
                "UPDATE items SET merge_key = ? WHERE id = ?",
                (_dumps({"norm_title": norm_title, "course_key": course_key}), item_id),
            )

    def get_merge_key(self, item_id: str) -> dict[str, str]:
        with self._cursor() as conn:
            row = conn.execute("SELECT merge_key FROM items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            return {}
        data = _loads(row["merge_key"], {})
        return data if isinstance(data, dict) else {}

    def find_merge_candidate(
        self,
        *,
        kind: ItemKind | str,
        norm_title: str,
        course_key: str,
        due_at: datetime | None = None,
        exclude_item_id: str | None = None,
        window: timedelta = timedelta(hours=24),
        conflict_window: timedelta = timedelta(days=30),
    ) -> Item | None:
        """软键去重：``(kind, 归一化标题, course_key, 截止时间窗口)``。

        两档时间窗：

        - ``window``（±24h）内的候选是"同一次事务"，直接合并；
        - 超出 24h 但在 ``conflict_window``（±30 天）内的候选仍然返回，
          由 ingest 的冲突检测标 CONFLICT —— 否则"两来源 due 差 5 天"这种
          本该挂冲突的情况根本走不到冲突检测。``conflict_window`` 是防止
          "作业1"这种泛标题跨学期误合并的上限。

        任一侧 due_at 缺失时不做时间窗否决，交给冲突检测判断"不一致"。
        只在 open / conflict 的 item 里找（done/cancelled/expired 不是候选）。
        """
        kind_value = _enum_value(kind, ItemKind)
        with self._cursor() as conn:
            rows = conn.execute(
                "SELECT id, due_at, merge_key FROM items "
                "WHERE kind = ? AND status IN ('open', 'conflict') "
                "ORDER BY first_seen_at, id",
                (kind_value,),
            ).fetchall()

        window_seconds = window.total_seconds()
        conflict_seconds = conflict_window.total_seconds()
        picked: str | None = None
        picked_score: float | None = None

        for row in rows:
            if exclude_item_id is not None and row["id"] == exclude_item_id:
                continue
            key = _loads(row["merge_key"], {})
            if not isinstance(key, dict):
                continue
            if (key.get("norm_title") or "") != (norm_title or ""):
                continue
            if (key.get("course_key") or "") != (course_key or ""):
                continue

            other_due = _dt(row["due_at"])
            if other_due is None or due_at is None:
                score = 0.0  # 缺少时刻：不否决，交给冲突检测
            else:
                diff = abs((other_due - due_at).total_seconds())
                if diff <= window_seconds:
                    score = diff
                elif diff <= conflict_seconds:
                    score = window_seconds + diff  # 排在 24h 命中的候选之后
                else:
                    continue
            if picked_score is None or score < picked_score:
                picked, picked_score = row["id"], score

        return self.get_item(picked) if picked else None

    # -- sources --------------------------------------------------

    def add_source(self, item_id: str, source: Source) -> bool:
        """给 item 挂一条证据。同 (platform, external_id) 只插一次。"""
        platform = _enum_value(source.platform, Platform)
        with self._cursor() as conn:
            exists = conn.execute(
                "SELECT 1 FROM item_sources WHERE platform = ? AND external_id = ?",
                (platform, source.external_id),
            ).fetchone()
            if exists is not None:
                return False
            conn.execute(
                """
                INSERT INTO item_sources (
                    id, item_id, platform, external_id, evidence_type, url,
                    published_at, fetched_at, raw_hash, excerpt, span,
                    snapshot_ref, authoritative
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "src_" + content_hash(item_id, platform, source.external_id)[:20],
                    item_id,
                    platform,
                    source.external_id,
                    _enum_value(source.evidence_type, EvidenceType),
                    source.url,
                    _iso(source.published_at),
                    _iso(source.fetched_at),
                    source.raw_hash,
                    source.excerpt,
                    source.span,
                    source.snapshot_ref,
                    int(bool(source.authoritative)),
                ),
            )
            return True

    def list_sources(self, item_id: str) -> list[Source]:
        with self._cursor() as conn:
            return _row_sources(conn, item_id)

    def count_sources(self, item_id: str | None = None) -> int:
        with self._cursor() as conn:
            if item_id is None:
                return int(conn.execute("SELECT COUNT(*) FROM item_sources").fetchone()[0])
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM item_sources WHERE item_id = ?", (item_id,)
                ).fetchone()[0]
            )

    # -- courses --------------------------------------------------

    def upsert_course(self, course: Course) -> None:
        with self._cursor() as conn:
            conn.execute(
                """
                INSERT INTO courses (id, code, name, term, org_unit, teacher_names_json)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    code = excluded.code, name = excluded.name, term = excluded.term,
                    org_unit = excluded.org_unit,
                    teacher_names_json = excluded.teacher_names_json
                """,
                (
                    course.id,
                    course.code,
                    course.name,
                    course.term,
                    course.org_unit,
                    _dumps(list(course.teacher_names)),
                ),
            )
        for alias in course.aliases:
            self.upsert_alias(alias, course.id)

    def upsert_alias(self, alias: CourseAlias, course_id: str) -> None:
        with self._cursor() as conn:
            conn.execute(
                """
                INSERT INTO course_aliases
                    (platform, platform_course_id, raw_name, short_name, course_id)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(platform, platform_course_id) DO UPDATE SET
                    raw_name = excluded.raw_name, short_name = excluded.short_name,
                    course_id = excluded.course_id
                """,
                (
                    _enum_value(alias.platform, Platform),
                    alias.platform_course_id,
                    alias.raw_name,
                    alias.short_name,
                    course_id,
                ),
            )

    def get_course(self, course_id: str) -> Course | None:
        with self._cursor() as conn:
            row = conn.execute("SELECT * FROM courses WHERE id = ?", (course_id,)).fetchone()
        if row is None:
            return None
        return Course(
            id=row["id"],
            code=row["code"],
            name=row["name"],
            term=row["term"],
            org_unit=row["org_unit"],
            teacher_names=[str(n) for n in _loads(row["teacher_names_json"], [])],
        )

    def find_course_by_alias(self, platform: Platform | str, platform_course_id: str) -> Course | None:
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT course_id FROM course_aliases "
                "WHERE platform = ? AND platform_course_id = ?",
                (_enum_value(platform, Platform), platform_course_id),
            ).fetchone()
        return self.get_course(row["course_id"]) if row else None

    # -- accounts -------------------------------------------------

    def upsert_account(self, account: Account) -> None:
        with self._cursor() as conn:
            conn.execute(
                """
                INSERT INTO accounts
                    (id, display_name, student_no, staff_no, role, org_unit, data_class)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    display_name = excluded.display_name, student_no = excluded.student_no,
                    staff_no = excluded.staff_no, role = excluded.role,
                    org_unit = excluded.org_unit, data_class = excluded.data_class
                """,
                (
                    account.id,
                    account.display_name,
                    account.student_no,
                    account.staff_no,
                    _enum_value(account.role, Role),
                    account.org_unit,
                    _enum_value(account.data_class, DataClass),
                ),
            )
            for pa in account.platform_accounts:
                self._link_platform_account(conn, account.id, pa)

    @staticmethod
    def _link_platform_account(
        conn: sqlite3.Connection, account_id: str, pa: PlatformAccount
    ) -> None:
        conn.execute(
            """
            INSERT INTO account_platform_accounts
                (account_id, platform, external_id, identifier_hint, link_confidence, verified)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, platform, external_id) DO UPDATE SET
                identifier_hint = excluded.identifier_hint,
                link_confidence = excluded.link_confidence,
                verified = excluded.verified
            """,
            (
                account_id,
                _enum_value(pa.platform, Platform),
                pa.external_id,
                pa.identifier_hint,
                float(pa.link_confidence),
                int(bool(pa.verified)),
            ),
        )

    # -- sync state -----------------------------------------------

    def get_sync_state(self, platform: Platform | str, account_id: str) -> SyncState | None:
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT * FROM sync_state WHERE platform = ? AND account_id = ?",
                (_enum_value(platform, Platform), account_id),
            ).fetchone()
        if row is None:
            return None
        return SyncState(
            platform=Platform(row["platform"]),
            account_id=row["account_id"],
            cursor=row["cursor"],
            last_pull_at=_dt(row["last_pull_at"]),
            last_reconcile_at=_dt(row["last_reconcile_at"]),
            parse_failure_rate=float(row["parse_failure_rate"]),
            health=row["health"],
        )

    def set_sync_state(
        self,
        platform: Platform | str,
        account_id: str,
        *,
        cursor: str | None = None,
        last_pull_at: datetime | None = None,
        last_reconcile_at: datetime | None = None,
        parse_failure_rate: float = 0.0,
        health: str = "ok",
    ) -> SyncState:
        platform_value = _enum_value(platform, Platform)
        with self._cursor() as conn:
            conn.execute(
                """
                INSERT INTO sync_state (
                    platform, account_id, cursor, last_pull_at, last_reconcile_at,
                    parse_failure_rate, health
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(platform, account_id) DO UPDATE SET
                    cursor = excluded.cursor, last_pull_at = excluded.last_pull_at,
                    last_reconcile_at = excluded.last_reconcile_at,
                    parse_failure_rate = excluded.parse_failure_rate,
                    health = excluded.health
                """,
                (
                    platform_value,
                    account_id,
                    cursor,
                    _iso(last_pull_at),
                    _iso(last_reconcile_at),
                    float(parse_failure_rate),
                    health,
                ),
            )
        state = self.get_sync_state(platform_value, account_id)
        assert state is not None
        return state

    # -- review ---------------------------------------------------

    def add_review_task(
        self,
        item_id: str,
        reason: str,
        *,
        suggested_action: str | None = None,
        reviewer_account_id: str | None = None,
    ) -> str:
        task_id = "rev_" + content_hash(item_id, reason, utcnow().isoformat())[:20]
        with self._cursor() as conn:
            conn.execute(
                """
                INSERT INTO review_tasks (
                    id, item_id, reason, suggested_action, state,
                    reviewer_account_id, decided_at
                ) VALUES (?, ?, ?, ?, 'pending', ?, NULL)
                """,
                (task_id, item_id, reason, suggested_action, reviewer_account_id),
            )
        return task_id

    def list_review_tasks(self, state: str | None = None) -> list[dict[str, Any]]:
        with self._cursor() as conn:
            if state is None:
                rows = conn.execute(
                    "SELECT * FROM review_tasks ORDER BY id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM review_tasks WHERE state = ? ORDER BY id", (state,)
                ).fetchall()
        return [dict(r) for r in rows]

    def decide_review_task(
        self,
        task_id: str,
        state: str,
        *,
        reviewer_account_id: str | None = None,
    ) -> bool:
        """把人工确认队列的一条任务裁决掉。返回是否真的改了状态。"""
        allowed = {"approved", "rejected", "merged", "pending"}
        if state not in allowed:
            raise ValueError(f"未知的复核状态：{state}")
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT state FROM review_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                """
                UPDATE review_tasks
                SET state = ?, reviewer_account_id = ?, decided_at = ?
                WHERE id = ?
                """,
                (state, reviewer_account_id, _iso(utcnow()), task_id),
            )
        return True

    def list_accounts(self) -> list[Account]:
        """列出全部账号（含已核验的平台账号映射）。"""
        with self._cursor() as conn:
            rows = conn.execute("SELECT * FROM accounts ORDER BY id").fetchall()
            pa_rows = conn.execute(
                "SELECT * FROM account_platform_accounts ORDER BY account_id"
            ).fetchall()
        by_account: dict[str, list[PlatformAccount]] = {}
        for r in pa_rows:
            by_account.setdefault(r["account_id"], []).append(
                PlatformAccount(
                    platform=Platform(r["platform"]),
                    external_id=r["external_id"],
                    identifier_hint=r["identifier_hint"],
                    link_confidence=float(r["link_confidence"] or 0.0),
                    verified=bool(r["verified"]),
                )
            )
        return [
            Account(
                id=r["id"],
                display_name=r["display_name"],
                student_no=r["student_no"],
                staff_no=r["staff_no"],
                role=Role(r["role"]),
                org_unit=r["org_unit"],
                data_class=DataClass(r["data_class"]),
                platform_accounts=by_account.get(r["id"], []),
            )
            for r in rows
        ]

    def get_account(self, account_id: str) -> Account | None:
        for acc in self.list_accounts():
            if acc.id == account_id:
                return acc
        return None

    # -- audit（append-only） -------------------------------------

    def audit(
        self,
        action: str,
        target_type: str,
        target_id: str | None = None,
        actor_account_id: str | None = None,
        detail: dict[str, Any] | None = None,
        ip: str | None = None,
    ) -> int:
        with self._cursor() as conn:
            cur = conn.execute(
                """
                INSERT INTO audit_log
                    (at, actor_account_id, action, target_type, target_id, detail_json, ip)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _iso(utcnow()),
                    actor_account_id,
                    action,
                    target_type,
                    target_id,
                    _dumps(detail) if detail is not None else None,
                    ip,
                ),
            )
            return int(cur.lastrowid or 0)

    def count_audit(self, action: str | None = None) -> int:
        with self._cursor() as conn:
            if action is None:
                return int(conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0])
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM audit_log WHERE action = ?", (action,)
                ).fetchone()[0]
            )

    def list_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._cursor() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            entry = dict(row)
            entry["detail"] = _loads(entry.pop("detail_json", None), None)
            out.append(entry)
        return out

    # -- import runs（Excel/CSV 批量导入批次） ---------------------

    def record_import_run(
        self,
        platform: Platform | str,
        source_label: str,
        *,
        period_start: datetime | str | None = None,
        period_end: datetime | str | None = None,
        fetched_at: datetime | None = None,
        row_count: int = 0,
        mapping: dict[str, Any] | None = None,
        notes: str | None = None,
        file_sha256: str | None = None,
        mapping_version: str | None = None,
        imported_count: int = 0,
        period: str | None = None,
    ) -> str:
        platform_value = _enum_value(platform, Platform)
        fetched = fetched_at or utcnow()
        run_id = "imp_" + content_hash(
            platform_value, source_label, _iso(fetched)
        )[:20]
        with self._cursor() as conn:
            conn.execute(
                """
                INSERT INTO import_runs (
                    id, platform, source_label, period_start, period_end,
                    fetched_at, row_count, mapping_json, notes,
                    file_sha256, mapping_version, imported_count, period
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    platform_value,
                    source_label,
                    _iso(period_start),
                    _iso(period_end),
                    _iso(fetched),
                    int(row_count),
                    _dumps(mapping) if mapping is not None else None,
                    notes,
                    file_sha256,
                    mapping_version,
                    int(imported_count),
                    period,
                ),
            )
        return run_id

    def find_import_run(
        self,
        platform: Platform | str,
        source_label: str | None = None,
        *,
        file_sha256: str | None = None,
        period: str | None = None,
    ) -> dict[str, Any] | None:
        """按批次维度查最近一次导入。批次幂等靠它，不再靠扫审计日志。"""
        platform_value = _enum_value(platform, Platform)
        sql = "SELECT * FROM import_runs WHERE platform = ?"
        params: list[Any] = [platform_value]
        if source_label is not None:
            sql += " AND source_label = ?"
            params.append(source_label)
        if file_sha256 is not None:
            sql += " AND file_sha256 = ?"
            params.append(file_sha256)
        if period is not None:
            sql += " AND period = ?"
            params.append(period)
        sql += " ORDER BY fetched_at DESC LIMIT 1"
        with self._cursor() as conn:
            row = conn.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def list_import_runs(
        self,
        platform: Platform | str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM import_runs"
        params: list[Any] = []
        if platform is not None:
            sql += " WHERE platform = ?"
            params.append(_enum_value(platform, Platform))
        sql += " ORDER BY fetched_at DESC LIMIT ?"
        params.append(int(limit))
        with self._cursor() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
