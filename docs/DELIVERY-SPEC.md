# 触达层规范（Delivery Spec）

> 触达层只做一件事：**把已经融合、已经可溯源的事务，变成人能一眼看完的卡片 / 简报。**
> 它不抽取、不推断、不补全。渲染器（`delivery/card.py`）拿到的每个字都必须来自
> `Item` 的结构化字段或 `Source` 的原文摘录；拿不到就降级，而不是编一个。

本文对应实现：

| 文件 | 职责 |
|---|---|
| `src/campus_agent/delivery/sender.py` | `DeliveryEnvelope` / `Action` / `Sender` 协议 / `NoopSender` / `LoggingSender` |
| `src/campus_agent/delivery/card.py` | 事务卡、公告卡、冲突卡、日报卡的 JSON 渲染 |
| `src/campus_agent/delivery/digest.py` | 早报 / 晚报 / 周报 + `to_markdown` |
| `tests/test_delivery.py` | 渲染、时效、冲突升级、简报、golden 快照 |
| `tests/golden/*.json` | 卡片 / 简报的逐字节快照 |

---

## 0. 唯一出口：DeliveryEnvelope

所有渠道（钉钉工作通知、群机器人、学习通站内通知、邮件）都只消费
`DeliveryEnvelope`。换通道不改渲染；改渲染不影响采集。

| 字段 | 类型 | 含义 | 来源 |
|---|---|---|---|
| `title` | `str` | 卡片标题 | `Item.title`（冲突卡加 `冲突 · ` 前缀） |
| `subtitle` | `str` | 副标题：类型 / 课程 / 来源数 | `Item.kind`、`Item.course_id`、`len(sources)` |
| `lines` | `list[str]` | 正文行，按展示顺序 | 渲染器按字段拼装（见 §1） |
| `actions` | `list[Action]` | 按钮。`Action(title, url)` | `Source.url`；无 URL 时 `url=""` |
| `tags` | `list[str]` | 标签：类型、时效档、平台、`需人工确认` | `Item.kind`、`Item.source_tier`、`Source.platform`、`Conflict.needs_human` |
| `card_type` | `str` | `transaction` / `notice` / `digest` / `conflict` | 渲染器判定 |
| `audience_account_ids` | `list[str]` | 目标账号 | `Item.audience_account_ids` |
| `meta` | `dict` | 机器可读元数据 + 卡片 JSON | `meta["card"]` 是钉钉互动卡片风格 dict |

`meta["card"]` 采用钉钉互动卡片 / 飞书卡片同形结构：

```json
{
  "config": {"wide_screen_mode": true, "enable_forward": false},
  "header": {"template": "blue", "title": {"tag": "plain_text", "content": "第3章作业"}},
  "elements": [
    {"tag": "markdown", "content": "**课程**：数据结构\n**截止**：03-12 18:00"},
    {"tag": "hr"},
    {"tag": "action", "actions": [
      {"tag": "button", "text": {"tag": "plain_text", "content": "查看原文 · 学习通"},
       "type": "primary", "url": "https://xxt.example/hw/3"}
    ]}
  ]
}
```

`meta` 通用键：

| 键 | 含义 |
|---|---|
| `item_id` / `kind` / `status` | 事务主键与枚举 |
| `source_count` / `sources[]` | 来源数与逐条来源（platform / external_id / url / has_excerpt） |
| `due_at` / `data_as_of` / `source_tier` | 截止、数据截止、时效档的 ISO 值 |
| `has_url` / `has_excerpt` | 是否可回跳 / 是否有原文摘录 |
| `card` | 卡片 JSON 本体 |
| `conflict_fields` / `needs_human` | 冲突卡专用 |

---

## 1. 三档卡片 + 冲突卡

### 1.1 事务卡（`card_type = "transaction"`）

适用：`assignment` / `exam` / `quiz` / `attendance` / `live` / `admin` / `homework_review`。

| 卡片字段 | 含义 | 来源 |
|---|---|---|
| 标题 | 事务名 | `Item.title` |
| 课程 | 课程名；缺省显示 `course_id`，再缺省「未标注课程」 | `Item.course_id`（或调用方传入 `course_name`） |
| 截止时间 | `MM-DD HH:MM`（跨年 `YYYY-MM-DD HH:MM`，Asia/Shanghai） | `Item.due_at` |
| 动作要求 | 一句话"要做什么" | `Item.summary_l1`（≤100 字）；缺失用 `Item.title` |
| 来源数量 | `N 条（平台1、平台2）` | `sources` |
| 摘要 | 可读摘要 + 时效标注 | `Item.summary_l1` + `Item.source_tier` / `Item.data_as_of` |
| 按钮 | 每个有 URL 的来源一个「查看原文 · 平台」；全无 URL 时「查看原文」+ 空 url | `Source.url` |
| 数据时效标签 | `tags` 含 `source_tier:export`；摘要末尾「数据截至 …」 | `Item.source_tier`、`Item.data_as_of` |

### 1.2 公告卡（`card_type = "notice"`）

适用：`kind == notice`，或 `kind == other` 且无截止时间。

| 卡片字段 | 含义 | 来源 |
|---|---|---|
| 标题 | 公告标题 | `Item.title` |
| 摘要 | 摘要 + 时效标注 / 降级提示 | `Item.summary_l1` + `Source.excerpt` |
| 来源数量 | `N 条（平台…）` | `sources` |
| 原文按钮 | 同上，至少一个按钮 | `Source.url` |

公告卡不展示截止时间；公告本身若有截止语义，应由抽取层升级成
`admin` 等事务类型，而不是在渲染层猜。

### 1.3 冲突卡（`card_type = "conflict"`）

触发条件：`Item.status == ItemStatus.CONFLICT` **或** `Item.conflicts` 非空。
一旦触发，**禁止**输出普通事务卡（硬规则，`render_card` 里冲突判断在最前）。

| 卡片字段 | 含义 | 来源 |
|---|---|---|
| 冲突字段 | 例如 `due_at` | `Conflict.field` |
| 各来源的值 | `平台（platform）：值`，时间做本地化显示 | `ConflictValue.value` / `.platform` |
| 建议 | 例如「取最早 → 学习通（03-25 23:59）」 | `Conflict.resolution` + `ConflictValue` 解析 |
| 人工确认标注 | **「此条需人工确认」** | `Conflict.needs_human` / `Item.requires_confirmation` |
| 入队提示 | 「已进入人工队列（review_tasks，state=pending）」 | 固定文案，配套 `Store.add_review_task` |
| 按钮 | 各来源原文链接（去重） | `Source.url` |

冲突卡 `tags` 固定含 `conflict`、`需人工确认`，`meta["needs_human"]` 为 `true`。

### 1.4 日报 / 周报卡（`card_type = "digest"`）

由 `render_digest_card(title, groups, ...)` 渲染，`groups` 为
`[{"title": "今日待办", "lines": [...]}]`。

| 卡片字段 | 含义 | 来源 |
|---|---|---|
| 分组标题 | `【今日待办】` 等，空分组直接跳过 | `digest.py` 分组结果 |
| 行 | 时间 + 标题 +（课程）；逾期行带 `[已逾期]` | `Item.due_at` / `title` / `course_id` |
| 数据截止时间 | 页脚「数据截至 …」 | 构建时刻 `now` + export 来源平台 |
| 按钮 | 每个展示事务最多一个原文按钮，去重后 ≤ 8 个 | `Source.url` |

早报分组：今日待办 / 24 小时内截止 / 今日课表（无数据则跳过）/ 逾期未完成 /
需人工确认（冲突，若有）。

晚报分组：明日待办 / 即将到期（48 小时内，与明日去重）/ 逾期未完成 / 需人工确认。

周报分组：本周重点（`priority_score` 前 N，默认 5）/ 逾期追踪 / 各来源覆盖度。

---

## 2. 必须出现 / 必须不出现

### 2.1 卡片里**必须出现**

1. **来源数量**：`N 条（平台…）`，N 为实际 `sources` 条数。
2. **可回跳按钮**：至少一个 `Action`；有 URL 就指向源平台，无 URL 时按钮
   文案「查看原文」且 `url=""`。
3. **截止时间**（事务卡与待办行）：本地时区、统一格式。
4. **时效标注**（export 档）：摘要末尾「数据截至 MM-DD HH:MM」。
5. **冲突显式信息**（冲突卡）：字段名、每个来源的值与平台、建议、人工确认提示。
6. **数据截止说明**（简报）：`数据截至 MM-DD HH:MM`，存在 export 来源时追加
   `，{平台} 侧数据可能滞后`。

### 2.2 卡片里**必须不出现**

1. **置信度 / field_confidence**：`Item.confidence` 不进卡片。置信度是路由依据
   （决定是否进人工队列），不是给人看的结论强度。
2. **模型推理过程 / 提示词 / 中间解释**：卡片只放结论字段与原文摘录。
3. **无溯源的自由文本**：没有 `Source.excerpt` 时摘要必须降级为
   「摘要不可用，仅原文」；没有 URL 时不得编造链接。
4. **未脱敏的成绩 / 身份数据**：`DataClass.SENSITIVE/RESTRICTED` 默认不进群卡片。
5. **来源平台的私有字段名 / 原始 JSON**：只展示统一模型字段。

---

## 3. 提醒节奏

以 `due_at` 为锚，按下列节奏推送（同一事务同一档只推一次）：

| 时点 | 触发条件 | 卡片 |
|---|---|---|
| T-72h | 距截止 72h ± 30min，状态 `open` | 事务卡（提醒） |
| T-24h | 距截止 24h ± 15min，状态 `open` | 事务卡（提醒） |
| T-2h | 距截止 2h ± 10min，状态 `open` | 事务卡（加急） |
| 逾期 | `due_at < now` 且状态 `open` | 事务卡（`tags` 加 `已逾期`），**每天最多一次**，建议固定早报时点 |

约束：

- 同一事务同一档位重复触发由 `(item_id, 档位)` 幂等键去重；服务重启不补发。
- **逾期提醒最多 N 次（默认 N=5）**，之后停止推送，事务转入「未完成追踪」：
  只在周报的「逾期追踪」里出现，直到 `done` / `cancelled` / 人工关闭。
- `status == conflict` 的事务**不进入任何自动提醒节奏**，只进冲突卡 + 人工队列；
  人工裁决后重新计算提醒窗口。
- 深夜静默：23:00–07:00 不推非加急提醒，顺延到次日 08:00；T-2h 与逾期不受静默限制。
- 每份日报/晚报本身即"每日一次"的兜底触达，未单独提醒的事务必须在简报里出现。

---

## 4. 时效标注与覆盖度

### 4.1 时效档

| `source_tier` | 含义 | 摘要标注 |
|---|---|---|
| `realtime` | 钉钉等实时接口 | 不加 |
| `export` | 教学平台批量导出（T+1 或更慢） | 末尾加 `，数据截至 {data_as_of}` |
| `manual` | 人工录入 | 不加，按录入时间视为实时 |

`data_as_of` 缺失时用 `Item.last_updated_at` 兜底；仍无值则「数据截至 未知」。
时间格式统一 `MM-DD HH:MM`，跨年带年份，固定 `Asia/Shanghai`。

### 4.2 日报里的"各来源覆盖度"

周报固定包含「各来源覆盖度」分组，每个平台一行：

```
学习通：3 条，数据截至 03-09 06:00，是否滞后：是
云班课：1 条，数据截至 03-10 06:00，是否滞后：否
```

- **条目数**：该平台至少有一条 `Source` 的事务数（不是 source 条数）。
- **数据截至**：该平台来源 `fetched_at` 的最大值；export 档优先用
  `Item.data_as_of`。
- **是否滞后**：`now - 数据截至 > 24h` 判「是」，否则「否」；无数据判「未知」。
- 页脚再给一句汇总：`数据截至 {now}，{平台} 侧数据可能滞后`，提醒读者
  这不是实时全量视图。

---

## 5. 触达配额（官方调研结论）

钉钉侧硬限制，排期与去重必须遵守：

| 通道 | 限制 | 工程含义 |
|---|---|---|
| 工作通知（单次） | **≤ 5000 人** | 超过 5000 人按组织/角色分片，分片之间错峰 ≥ 1 分钟 |
| 工作通知（同内容） | **一天一条** | 同一 `content_hash` 每天只发一次；更新内容视为新内容 |
| 自定义机器人 | **20 条/分钟** | 发送器令牌桶限速 20/min；超限重试要退避 |

落地要求：

- 发送前按 `audience_account_ids` 去重、按账号合并，避免一个人收到多份同内容。
- 批量发送必须分片，分片记录在 `audit(detail)` 里，便于对账。
- 触达量、失败量、限流次数进入监控；连续失败升级到人工。
- 配额是**上限**不是目标：优先合并成日报/周报，减少碎片推送。

---

## 6. 第二通道：学习通站内通知

钉钉覆盖不到时，启用学习通（超星）「发送通知」接口兜底。

启用条件（满足任一）：

1. 目标学生在钉钉组织外 / 未绑定钉钉账号 / 钉钉消息被管理员关闭。
2. 钉钉当日同内容配额已用尽，但事务仍需当日触达。
3. 钉钉接口故障或限流持续超过阈值（如 5 分钟）。
4. 事务的 `Source.platform == xxt`，且原文只在学习通可见（回跳链路更短）。

约束：

- **只做兜底**：同一事务同一时点优先钉钉；站内通知不重复轰炸。
- 内容复用同一个 `DeliveryEnvelope`，链接指向源平台原文；不得为了适配接口
  改写摘要或省略溯源按钮。
- 站内通知是"通知"，不是"群发"：按课程/班级收件人范围发送，禁止跨课程群发。
- 发送结果写 `store.audit(action="push", detail={"channel": "xxt_notice", ...})`，
  与钉钉发送共用同一套幂等键。
- 成绩、身份等 `SENSITIVE/RESTRICTED` 数据不走站内通知，除非单独审批。

---

## 7. 验收

```bash
cd /Users/wxc/campus-agent
PYTHONPATH=src python3 tests/test_delivery.py
PYTHONPATH=src python3 tests/test_smoke.py
```

`tests/test_delivery.py` 覆盖：事务卡字段与按钮、export/realtime 时效差异、
冲突升级、无摘录降级、L1 截断、早/晚/周报分组、Markdown、golden 逐字节快照、
发送器审计。golden 文件首次运行生成，之后严格比对；修改渲染必须显式更新
`tests/golden/*.json` 并在评审里说明原因。
