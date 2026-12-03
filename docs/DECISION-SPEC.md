# 决策层规格 · Decision Spec

> 版本 1.0 · 2026-12-02 · 对应代码：`src/campus_agent/decision/`
>
> 决策层回答四个问题：**排多前（priority）→ 能不能自动推（gate）→ 数据有多旧（freshness）→ 推给谁（targeting）**。
> 每个答案都必须带 `reasons`，禁止只给分数或只给结论。

---

## 1. 优先级模型（priority.py）

### 1.1 总分

```
score = 0.30·urgency
      + 0.20·impact
      + 0.15·staleness
      + 0.10·authority
      + 0.10·personal_relevance
      + 0.15·freshness_gap
```

- 每个分量先归一化到 `[0, 1]`，加权求和后再次裁剪到 `[0, 1]`，保留 4 位小数。
- `PriorityScore.total` 是总分；`PriorityScore.components` 是六个分量的字典；
  `PriorityScore.reasons` 是**与分量一一对应的六条中文依据**。
- `score_item(item, *, now, audience=None, data_as_of=None)` 不写库。
- `apply_priority(item, score)` 返回 `item` 的深拷贝，只改副本的
  `priority_score` 与 `priority_reasons`，原对象保持不变。

### 1.2 分量表

| 分量 | 权重 | 取值区间 | 计算方式 | 依据文本示例 |
|---|---:|---|---|---|
| `urgency` 紧迫度 | 0.30 | 0.10–1.00 | 看 `due_at - now` 落在哪一档 | `紧迫度 0.60：截止时间 3 天后（≤3 天档）` |
| `impact` 影响度 | 0.20 | 0.36–0.85 | `0.70×类型基础权重 + 0.30×学分中位 0.50` | `影响度 0.74：作业类（基础权重 0.85）；课程学分未知，按中位 0.50 折算` |
| `staleness` 逾期度 | 0.15 | 0.00–1.00 | `min(已逾期天数 / 7, 1)` | `逾期度 0.29：已逾期 2 天` |
| `authority` 权威度 | 0.10 | 0.10–0.94 | `0.65×平台权重 + 0.35×发布者因子` | `权威度 0.94：来源平台 钉钉（权重 0.90）；来源标记为机构/教师发布` |
| `personal_relevance` 相关度 | 0.10 | 0.20–1.00 | 归属人 / 受众名单 / 受众角色 / 无关 | `相关度 1.00：归属账号本人（张三）` |
| `freshness_gap` 时效缺口 | 0.15 | 0.00–1.00 | 看 `now - data_as_of` 落在哪一档 | `时效缺口 0.80：数据滞后 5 天（≤7 天档）` |

### 1.3 紧迫度分档

| 剩余时间 | 分数 | 理由尾部 |
|---|---:|---|
| 已逾期（`due_at <= now`） | 1.00 | `已逾期 2 天` |
| `≤ 2 小时` | 0.95 | `截止时间 1 小时后（≤2 小时档）` |
| `≤ 24 小时` | 0.80 | `截止时间 20 小时后（≤24 小时档）` |
| `≤ 3 天` | 0.60 | `截止时间 3 天后（≤3 天档）` |
| `≤ 7 天` | 0.40 | `截止时间 5 天后（≤7 天档）` |
| `> 7 天` | 0.20 | `截止时间 10 天后（>7 天档）` |
| 无 `due_at` | 0.10 | `无明确截止时间` |

### 1.4 影响度基础权重

| kind | 基础权重 | 折算后（学分未知） |
|---|---:|---:|
| `exam` 考试 | 1.00 | 0.85 |
| `assignment` 作业 | 0.85 | 0.745 |
| `quiz` 测验 | 0.70 | 0.64 |
| `homework_review` 作业批改 | 0.65 | 0.605 |
| `attendance` 考勤 | 0.60 | 0.57 |
| `live` 直播 | 0.50 | 0.50 |
| `notice` 公告 | 0.45 | 0.465 |
| `admin` 行政 | 0.35 | 0.395 |
| `other` 其他 | 0.30 | 0.36 |

> `admin` 在优先级里分低，不代表可以自动推送——行政类由 §2 的高风险闸门单独拦截。
> 学分字段目前不在 `Item` 上，因此一律按中位 0.50 折算，理由里会显式写明这一点。
> `homework_review` / `live` / `other` 不在规格给出的主排序里，按相近严重程度插入。

### 1.5 权威度

| 来源平台 | 平台权重 |
|---|---:|
| `dingtalk` 钉钉 | 0.90 |
| `xxt` 学习通 | 0.60 |
| `zhidao` 知到 | 0.55 |
| `ybk` 云班课 | 0.50 |
| `manual` 人工录入 | 0.40 |

- 取 item 所有 source 中平台权重最高的一条。
- 发布者因子：任一 source `authoritative=True` → 1.00，且理由写「来源标记为机构/教师发布」；
  否则 → 0.50，理由写「发布者角色未知，按中位 0.50」。
- 没有 source 时权威度 0.10，理由「无来源证据」；这类 item 会被闸门 `block`。

### 1.6 相关度

| 条件 | 分数 | 理由 |
|---|---:|---|
| 未传 `audience` | 0.50 | `未提供受众账号，按中位 0.50` |
| `owner_account_id == audience.id` | 1.00 | `归属账号本人（张三）` |
| `audience.id in audience_account_ids` | 0.90 | `账号在受众名单中（张三）` |
| `audience.role in audience_roles` | 0.70 | `账号角色 student 命中受众角色` |
| 其他 | 0.20 | `与受众无直接关系` |

> 角色命中是对规格中「owner / audience 名单」的补充：只按名单会漏掉「发给全班」的场景，
> 但角色命中只给 0.70，低于明确归属与点名受众。

### 1.7 时效缺口分档

| `now - data_as_of` | 分数 | 示例 |
|---|---:|---|
| `≤ 1 小时` | 0.05 | `数据滞后 20 分钟（≤1 小时档）` |
| `≤ 6 小时` | 0.20 | `数据滞后 4 小时（≤6 小时档）` |
| `≤ 24 小时` | 0.40 | `数据滞后 10 小时（≤24 小时档）` |
| `≤ 3 天` | 0.60 | `数据滞后 2 天（≤3 天档）` |
| `≤ 7 天` | 0.80 | `数据滞后 5 天（≤7 天档）` |
| `> 7 天` | 1.00 | `数据滞后 30 天（>7 天档）` |
| 无时间戳 + 实时源 | 0.00 | `实时源无 data_as_of` |
| 无时间戳 + 批量源 | 0.40 | `批量源缺少数据截至时间，按中位 0.40 估算` |

时间统一按 `Asia/Shanghai`（固定 `+08:00`）比较；naive datetime 视为中国本地时间。

---

## 2. 置信闸门（gate.py）

### 2.1 规则表

按以下顺序收集理由，**阻断优先于复核，复核优先于推送**：

| # | 条件 | 动作 | 理由文案 |
|---|---|---|---|
| 1 | `len(item.sources) == 0` | `block` | `无来源证据，禁止推送` |
| 2 | 所有 source 的 `excerpt` 都为空 | `block` | `来源均无原文片段（excerpt），无法溯源，禁止推送` |
| 3 | `item.confidence < threshold`（默认 0.75） | `review` | `整体置信度 0.62 低于阈值 0.75` |
| 4 | `item.kind in high_risk_kinds` | `review` | `考试/行政类事务需人工确认` |
| 5 | `item.status == CONFLICT` | `review` | `多来源字段冲突未消解` |
| 6 | `item.requires_confirmation == True` | `review` | `抽取结果标记为需人工确认` |
| 7 | 以上都不命中 | `push` | 置信度达标 / 来源可溯源 / 非高风险、非冲突、无需确认 |

- `GateDecision`：`pass_through`、`reasons`、`action`（`push` / `review` / `block`）。
  只有 `push` 的 `pass_through=True`。
- 阻断项如果同时命中复核条件，`action` 仍是 `block`，但 `reasons` 会保留全部复核理由，
  审计里能看出它「本来还会因为什么被复核」。
- `block` 项不写人工队列：没有原文片段的结论连给人看都不该发生；它只进 `audit`。

### 2.2 批量执行 `run_gate`

```python
async def run_gate(store, items, *, threshold=0.75) -> dict[str, list[str]]
```

- 返回 `{"push": [...], "review": [...], "block": [...]}`，值是 `item_id`。
- `review` 项调用 `store.add_review_task(item_id, reason, suggested_action=...)`。
- **不重复入队**：开跑前读一次 `store.list_review_tasks(state="pending")`，
  已处于 pending 的 item 不再插入；同一批次内也会在内存集合里去重。
  这是「先查后写」的尽力而为去重，不是数据库唯一约束；多进程并发入队需要上层加锁。
- 每条 item 写一条 `action="gate"` 的 append-only 审计，`detail` 包含
  `action`、`pass_through`、`confidence`、`threshold`、`reasons`、`review_queued`。
- 审计只追加，不可改不可删（由 `store.py` 的 SQLite 触发器保证）。

---

## 3. 高风险事务清单与人工确认理由

默认 `high_risk_kinds = {ItemKind.EXAM, ItemKind.ADMIN, ItemKind.HOMEWORK_REVIEW}`。

| 类型 | 典型场景 | 为什么必须人工确认 |
|---|---|---|
| `exam` 考试 | 考试改期、换考场、补考安排 | 一条错误时间/地点会同时误导整个班；改期往往只有一次通知，错推的代价远大于晚推。 |
| `admin` 行政 | 请假审批、报销、证明开具、学籍变更 | 涉及资格、金额与个人敏感信息，必须有人对结论负责；自动推送无法承担审批责任。 |
| `homework_review` 作业批改 | 批改结果、申诉、评分口径 | 属于教师侧判断，不是学生事务；错推会泄露他人批改信息或制造评分争议。 |

补充说明：

- 枚举里**没有 `GRADE`**。成绩发布由独立的 `Grade` 实体与权限域处理，默认不进入通用推送；
  与成绩相关的待办会落到 `exam` / `admin` / `notice`，同样受本闸门约束。
- 高风险类型即便置信度 0.99 也进 `review`：**高置信不等于高风险可自动放行**。
- 人工队列中的任务保留原始理由，reviewer 处理后才能决定是否推送。

---

## 4. 时效与覆盖度（freshness.py）

### 4.1 默认滞后阈值

| 平台 | 默认阈值 | 依据 |
|---|---:|---|
| `dingtalk` 钉钉 | 0.5 小时 | 唯一实时源；半小时没有新水位就应视为异常。 |
| `xxt` 学习通 | 48 小时 | 只有后台导出，T+1/周级供数。 |
| `zhidao` 知到 | 48 小时 | 同上。 |
| `ybk` 云班课 | 48 小时 | 同上。 |
| `manual` 人工录入 | 48 小时 | 非实时，按批量源保守处理。 |

可通过 `stale_after_hours: dict[Platform, float]` 覆盖单个平台。

### 4.2 报告字段

`PlatformFreshness`：

| 字段 | 含义 |
|---|---|
| `platform` | 平台枚举。 |
| `item_count` | 该平台有证据的 item 数；跨平台合并的事务会在多个平台各计一次。 |
| `latest_data_as_of` | 该平台最新的 `item.data_as_of`；缺失时退回该平台 source 的 `fetched_at`。 |
| `sync_health` | `store.get_sync_state()` 的健康度（`ok` / `degraded` / `error` / `unknown`）。用该平台 item 的归属人逐个查，取最近一次拉取的水位。 |
| `is_stale` | 最新数据年龄是否超过阈值；批量源完全没有时间戳时也判 `True`（无法确认覆盖度）。 |
| `note` | 中文说明，滞后时必含「该源数据可能滞后」。 |

`FreshnessReport`：

| 字段 | 含义 |
|---|---|
| `generated_at` | 报告生成时刻。 |
| `per_platform` | `PlatformFreshness` 列表，按平台名排序。 |
| `stale_sources` | 所有 `is_stale=True` 的平台值，如 `["xxt"]`。 |

### 4.3 卡片标签 `freshness_label`

- `source_tier == REALTIME` → `None`（实时源不显示时效标签）。
- 批量源 → `数据截至 09-01 08:00`（统一转 `Asia/Shanghai`）。
- 没有 `data_as_of` 时退回最新 source 的 `fetched_at`；两者都没有则 `None`。

### 4.4 日报呈现

日报顶部固定一段「覆盖度」区块，按平台逐行展示：

```
覆盖度（截至 12-02 12:00）
钉钉      12 条   最新 12-02 11:58   健康 ok        无明显滞后
学习通     8 条   最新 11-27 12:00   健康 degraded  该源数据可能滞后：滞后 5 天，阈值 48 小时
知到       0 条   无数据             健康 unknown   本期该平台无条目（见采集覆盖度）
```

> 上例中的「知到 0 条」由采集层的覆盖度合并进来；本模块的
> `build_freshness_report` 只对本次 `items` 中出现的平台出报告。

规则：

- 任何 `is_stale=True` 的平台必须在日报中明示「数据可能滞后」，不能静默省略。
- 单条事务卡片用 `freshness_label` 显示短标签；实时源不显示。
- 「该平台本期无条目」与「数据滞后」是两件事：前者是覆盖度缺口，后者是时效问题，
  本报告只对**有 item 的平台**计算滞后；零条目平台的采集覆盖度由采集层单独报告。

> 已知边界：`get_sync_state` 需要 `account_id`，而 item 只带归属人。报告用归属人推断水位；
> 推断不到时标 `unknown`，不会假装健康。

---

## 5. 目标解析与数据权限隔离（targeting.py）

### 5.1 基础目标

```
targets = owner_account_id
        ∪ audience_account_ids
        ∪ {account.id | account.role ∈ item.audience_roles}
```

保持稳定顺序：归属人 → 显式受众名单 → 角色匹配账号；重复 id 只保留一次。
`TargetDecision.reasons` 会写清每一路命中了几人。

### 5.2 敏感数据隔离

`data_class ∈ {SENSITIVE, RESTRICTED}` 时：

```
allowed = {owner_account_id}
        ∪ {account.id | account.role ∈ {HR, ADMIN}}
targets = targets ∩ allowed
```

- **不得按角色广播**：`audience_roles=[student]` 不会把学生加进目标。
- 显式 `audience_account_ids` 中不在 `accounts` 名单里、无法确认是 HR/管理员的 id 也会被过滤。
- 不会自动把所有 HR/管理员都拉进来；只有他们本来就在基础目标里（显式点名或角色命中）才保留。
- 理由示例：`数据分级 sensitive：仅保留归属人与 HR/管理员，拦截 3 个账号（acc_s1、acc_s2、acc_s3）`。
- 非敏感数据不受此限制，按角色广播正常生效。

### 5.3 抑制规则

| 条件 | `suppressed` | `suppress_reason` |
|---|---|---|
| `due_at < now` 且 `status != CANCELLED` | `True` | `已过期，不再推送` |
| `kind == NOTICE` 且 `audience_account_ids` 为空 | `True` | `公告未指定受众，改为群公告` |
| 其他 | `False` | `None` |

- 抑制时 `targets` 返回 `[]`，调用方不需要再判断「有目标但别推」。
- 已过期判断先于公告判断；`CANCELLED` 不按「过期」抑制（取消由上游状态处理）。
- 公告即使带了 `audience_roles`，只要没有显式账号 id，也按「未指定受众」抑制——
  这是规格的字面要求：群公告走群通道，不走个人推送。
- 逾期追踪类推送（每天提醒「你还有未完成」）由 digest 负责，不在本函数里生成。

### 5.4 决策示例

```
item: SENSITIVE, owner=acc_owner, audience_ids=[acc_hr, acc_admin],
      audience_roles=[student], accounts 里还有 acc_s1/acc_s2/acc_s3
→ targets = [acc_owner, acc_hr, acc_admin]
→ reasons = [
     "归属人：学生甲（acc_owner）",
     "受众名单命中 2 人",
     "角色匹配 4 人（受众角色：student）",
     "数据分级 sensitive：仅保留归属人与 HR/管理员，拦截 3 个账号（acc_s1、acc_s2、acc_s3）"
   ]
```

---

## 6. 可解释性要求

### 6.1 硬性规则

1. **所有决策都必须带 `reasons`**：
   - `PriorityScore.reasons` 恰好 6 条，与 6 个分量一一对应；
   - `GateDecision.reasons` 至少 1 条，`push` 也要说明为什么放行；
   - `TargetDecision.reasons` 即使被抑制也要说明抑制原因；
   - `PlatformFreshness.note` 必须用中文说清滞后与否。
2. **禁止黑箱分数**：理由里必须出现具体数值或时间，例如
   `整体置信度 0.62 低于阈值 0.75`、`截止时间 3 天后`、`数据滞后 5 天`、
   `拦截 3 个账号`。只写「分数较低」不合格。
3. **理由与分数同源**：`reasons` 由计算分量的同一个函数返回，不允许事后补写。
4. **原对象不可变**：`score_item` / `apply_priority` 不改传入的 item；
   写回只发生在显式调用 `apply_priority` 得到的副本上。
5. **审计可回溯**：`run_gate` 每条 item 写 `action="gate"` 审计，保存动作、置信度、
   阈值、全部理由、是否入队。审计表 append-only，UPDATE/DELETE 会被 SQLite ABORT。
6. **未知按中位并明说**：学分未知、发布者未知、无受众账号、批量源无时间戳，
   都按 0.50 / 0.40 等中位处理，并在理由里写「未知，按中位」。
   不允许把未知静默当成 0 或 1。

### 6.2 已知取舍与偏离

| 项 | 说明 |
|---|---|
| 相关度增加角色命中 | 规格写「owner==account 或 audience 含 account」。实现额外给 `audience_roles` 命中 0.70，避免「发给全班」的事务对所有人都算无关。 |
| 影响度学分 | `Item` 没有学分字段，统一按中位 0.50 折算；接入课程学分后应改为真实值。 |
| 发布者角色 | `Source` 没有发布者角色字段，用 `authoritative` 推断；未知按 0.50。 |
| 高风险类型 | 枚举没有 `GRADE`，使用 `EXAM` / `ADMIN` / `HOMEWORK_REVIEW`；成绩由独立权限域处理。 |
| 阻断不入队 | 按规格，`block` 只进审计，不写人工队列；没有原文片段的结论不具备复核价值。 |
| 时效分组 | 按 item 的 source 平台分组；跨平台 item 在多平台各计一次；零条目平台不在本报告里。 |
| 同步健康度 | `get_sync_state` 需要 account_id，只能从 item 归属人推断；推断不到标 `unknown`。 |
| 入队去重 | 先查 pending 再写，单进程内可靠；多进程并发需要上层锁或数据库唯一约束。 |

### 6.3 验收

```bash
cd /Users/wxc/campus-agent
PYTHONPATH=src python3 tests/test_decision.py
PYTHONPATH=src python3 tests/test_smoke.py
```

`tests/test_decision.py` 覆盖：优先级可解释、紧迫度单调、闸门四分支、
人工队列不重复、旧导出数据时效报告、时效标签、敏感数据权限隔离、抑制规则。
