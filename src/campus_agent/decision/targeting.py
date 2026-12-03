"""目标解析：这条事务该推给谁。

规则：

1. 基础目标 = ``owner_account_id`` ∪ ``audience_account_ids`` ∪
   按 ``audience_roles`` 匹配出的账号。
2. **数据权限隔离**：``SENSITIVE`` / ``RESTRICTED`` 只允许归属人本人，
   或角色为 ``hr`` / ``admin`` 的账号；按角色广播在这类数据上直接失效。
3. 已过期（``due_at < now`` 且状态不是 ``CANCELLED``）→ 抑制，不再推送；
   逾期追踪由 digest 负责，不在单条事务推送里做。
4. ``NOTICE`` 且没有显式受众 → 抑制，改为群公告。

抑制时 ``targets`` 返回空列表：调用方不需要再判断"虽然有目标但别推"。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ..models import Account, DataClass, Item, ItemKind, ItemStatus, Role

TZ_CN = timezone(timedelta(hours=8))

#: 敏感数据允许接收的特权角色。
PRIVILEGED_ROLES: frozenset[Role] = frozenset({Role.HR, Role.ADMIN})

#: 敏感数据分级。
ISOLATED_DATA_CLASSES: frozenset[DataClass] = frozenset(
    {DataClass.SENSITIVE, DataClass.RESTRICTED}
)


@dataclass
class TargetDecision:
    """单条事务的目标解析结果。"""

    targets: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    suppressed: bool = False
    suppress_reason: str | None = None


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_CN)
    return dt


def _role_of(account: Account) -> Role:
    role = account.role
    return role if isinstance(role, Role) else Role(str(role))


def resolve_targets(
    item: Item,
    accounts: list[Account],
    *,
    now: datetime,
) -> TargetDecision:
    """解析推送目标，并执行数据权限隔离与抑制规则。"""
    current = _aware(now)
    if current is None:
        raise ValueError("now 不能为空")

    by_id = {account.id: account for account in accounts}
    reasons: list[str] = []

    # 基础目标：保持稳定顺序，便于测试与审计复现。
    targets: list[str] = []
    seen: set[str] = set()

    def add(account_id: str | None) -> None:
        if account_id and account_id not in seen:
            seen.add(account_id)
            targets.append(account_id)

    owner = item.owner_account_id
    if owner:
        add(owner)
        owner_name = by_id[owner].display_name if owner in by_id else owner
        reasons.append(f"归属人：{owner_name}（{owner}）")

    if item.audience_account_ids:
        for account_id in item.audience_account_ids:
            add(account_id)
        reasons.append(f"受众名单命中 {len(item.audience_account_ids)} 人")

    role_matched: list[str] = []
    for account in accounts:
        if _role_of(account) in item.audience_roles:
            add(account.id)
            role_matched.append(account.id)
    if item.audience_roles:
        role_text = "、".join(role.value for role in item.audience_roles)
        reasons.append(
            f"角色匹配 {len(role_matched)} 人（受众角色：{role_text}）"
        )

    # 数据权限隔离：敏感/高敏数据不得按角色广播。
    if item.data_class in ISOLATED_DATA_CLASSES:
        allowed: set[str] = set()
        if owner:
            allowed.add(owner)
        allowed.update(
            account.id
            for account in accounts
            if _role_of(account) in PRIVILEGED_ROLES
        )

        dropped = [target for target in targets if target not in allowed]
        targets = [target for target in targets if target in allowed]
        isolated_reason = (
            f"数据分级 {item.data_class.value}：仅保留归属人与 HR/管理员，"
            f"拦截 {len(dropped)} 个账号"
        )
        if dropped:
            preview = "、".join(dropped[:3])
            suffix = " 等" if len(dropped) > 3 else ""
            isolated_reason += f"（{preview}{suffix}）"
        reasons.append(isolated_reason)

    if not targets:
        reasons.append("未解析到任何目标账号")

    # 抑制规则。先判过期，再判无受众公告。
    suppress_reason: str | None = None
    due = _aware(item.due_at)
    if due is not None and due < current and item.status != ItemStatus.CANCELLED:
        suppress_reason = "已过期，不再推送"
    elif item.kind == ItemKind.NOTICE and not item.audience_account_ids:
        suppress_reason = "公告未指定受众，改为群公告"

    if suppress_reason is not None:
        reasons.append(f"抑制：{suppress_reason}")
        return TargetDecision(
            targets=[],
            reasons=reasons,
            suppressed=True,
            suppress_reason=suppress_reason,
        )

    return TargetDecision(
        targets=targets,
        reasons=reasons,
        suppressed=False,
        suppress_reason=None,
    )


__all__ = [
    "ISOLATED_DATA_CLASSES",
    "PRIVILEGED_ROLES",
    "TargetDecision",
    "resolve_targets",
]
