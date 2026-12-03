# 抽取层契约（Extractor Spec）

> 这是语义层最核心的一份规范。它决定了 Agent 结论**可不可信**，也就是这套框架能不能被教务和 HR 接受。

## 0. 一句话原则

> **Agent 只能"摘抄 + 结构化"，不能"创作"。**
> 每个字段都必须能指回原文的一个字符区间；指不回去的字段一律丢弃，而不是猜一个。

---

## 1. 输入

Extractor 拿到的不是一个原始 JSON，而是一份**已规范化的条目**：

```json
{
  "platform": "xxt",
  "evidence_type": "export",
  "external_id": "hw_20260901_00123",
  "title": "第3章 数据结构 作业",
  "body": "请在 2026年9月5日 23:59 前提交实验报告 PDF，命名格式为 学号_姓名_实验三.pdf，提交到课程作业入口。",
  "published_at": "2026-09-01T08:00:00+08:00",
  "url": "https://.../hw/00123",
  "snapshot_ref": "objects/2026/09/01/xxt_hw_00123.html",
  "raw_hash": "sha256:...",
  "course_hint": "数据结构"
}
```

关键：**`body` 是清洗过的纯文本原文，不是平台原始 JSON。**
平台私有字段不进提示词，否则换平台就要重写整套提示词。

---

## 2. 输出（严格 JSON Schema）

```json
{
  "kind": "assignment",
  "title": "第3章 数据结构 实验报告",
  "summary_l1": "提交实验三报告 PDF，截止 9月5日 23:59，命名 学号_姓名_实验三.pdf",
  "summary_l2": "本作业要求提交第3章实验报告，需为 PDF 格式，文件命名规则为 学号_姓名_实验三.pdf，提交入口为课程作业处，截止时间为 2026年9月5日 23:59。逾期将无法补交，请提前完成。",
  "due_at": "2026-09-05T23:59:00+08:00",
  "due_expr_raw": "2026年9月5日 23:59 前",
  "due_anchor_at": "2026-09-01T08:00:00+08:00",
  "start_at": null,
  "course": "数据结构",
  "action_required": "提交实验报告 PDF",
  "materials": ["实验报告 PDF"],
  "constraints": ["命名格式 学号_姓名_实验三.pdf"],
  "confidence": 0.93,
  "field_confidence": {
    "due_at": 0.97,
    "title": 0.95,
    "materials": 0.81,
    "constraints": 0.72
  },
  "evidence": [
    {
      "field": "due_at",
      "span": "36:52",
      "excerpt": "2026年9月5日 23:59 前"
    },
    {
      "field": "action_required",
      "span": "5:16",
      "excerpt": "请在 2026年9月5日 23:59 前提交实验报告 PDF"
    }
  ]
}
```

字段说明：

| 字段 | 必填 | 规则 |
|---|---|---|
| `kind` | 是 | assignment / exam / quiz / attendance / live / notice / admin / homework_review / other |
| `title` | 是 | 任务名，不含截止时间等修饰 |
| `summary_l1` | 是 | **≤100 字**，卡片用。必须含"要做什么 + 什么时候做完" |
| `summary_l2` | 是 | 全文摘要，查询归档用。可含材料、提交方式、注意事项 |
| `due_at` | 否 | ISO 8601，必须带 `+08:00` 偏移 |
| `due_expr_raw` | 否 | 原文时间表述，原样保留 |
| `due_anchor_at` | 否 | 相对时间所锚定的发布时刻；`due_at` 由相对表述推出时**必填** |
| `course` | 否 | 课程名，用于归并 |
| `action_required` | 否 | "要做什么"，动词开头 |
| `materials` | 否 | 需要提交/准备的材料清单 |
| `constraints` | 否 | 格式、命名、页数、范围等硬性要求 |
| `confidence` | 是 | 0–1，整体置信度 |
| `field_confidence` | 是 | 逐字段置信度 |
| `evidence` | 是 | 每个关键字段的字符区间 + 片段 |

---

## 3. 校验规则（模型不可信，必须机器校验）

### 3.1 溯源校验（硬失败）

对每条 `evidence`：
1. `span` 形如 `"start:end"`，解析为整数区间。
2. `body[start:end]` 必须**等于** `excerpt`（去首尾空白后比较）。
3. 不等 → 该字段的抽取作废，置信度置 0。

**没有任何例外。** 这是整套系统可信度的地基：一条没有可回读证据的字段，
不允许出现在推送给用户的卡片里。

### 3.2 时间校验

| 情况 | 处理 |
|---|---|
| 原文是绝对时间 | 直接解析，`due_anchor_at` 不必填 |
| 原文是相对时间（"本周五"、"下周一"、"3 天内"） | 必须同时给出 `due_expr_raw` 与 `due_anchor_at`；解析基于 `due_anchor_at` |
| 原文时间早于发布时刻 | 大概率是"上学期"或笔误 → 置信度 × 0.5，标 `requires_confirmation` |
| 原文时间晚于发布时刻 180 天 | 置信度 × 0.5，标 `requires_confirmation` |
| 同一字段多来源不一致 | 不在 Extractor 里解决，交给 Merger 记冲突 |

### 3.3 置信度规则

- 字段在原文中**逐字出现** → 0.95–1.0
- 字段需要一次简单推理（换算单位、跨句拼接）→ 0.8–0.95
- 字段需要跨段推断或常识补全 → 0.5–0.8，**且必须 `requires_confirmation`**
- 字段在原文中找不到 → 不输出该字段

整体 `confidence` = 所有字段置信度的加权几何平均（缺失字段不计入）。
整体 < 0.75 → 进人工确认队列，**不自动推送**。

---

## 4. 提示词骨架

```
你是校园事务抽取器。把一条通知/任务原文抽取为结构化字段。

硬性规则：
1. 只使用原文出现的信息。不确定就不输出该字段。
2. 每个抽取出的字段，必须给出它在 body 中的字符区间 span，格式 "start:end"，
   且 body[start:end] 必须与 excerpt 完全一致。
3. 时间统一转 Asia/Shanghai 带 +08:00 偏移。相对时间必须同时给出 due_expr_raw
   与 due_anchor_at（发布时刻）。
4. summary_l1 不超过 100 字，必须包含"要做什么"和"什么时候完成"。
5. summary_l2 保留原文的要求细节：材料、格式、提交方式、注意事项。
6. 不要推断原文没有的课程名、老师名、分值。

原文 body:
{body}

JSON Schema:
{schema}
```

---

## 5. 失败处理

| 失败类型 | 处理 |
|---|---|
| JSON 不合法 | 修一次，重试一次；仍失败 → 丢弃该条并记失败率 |
| 溯源校验不通过 | 字段作废；关键字段作废 → 整条降级为"仅原文推送"，让用户自己看 |
| 全部字段作废 | 不推送，转人工队列 |
| 抽取耗时超限 | 降级为规则抽取（标题 + 原文），标记 `summary_source = rule` |

**失败率是熔断信号**：某平台连续失败率 ≥ 20% 降级、≥ 50% 熔断该平台，
日报明示"该平台数据暂缺"。静默漏数比报错更危险。

---

## 6. 与其他组件的接口

```
Router      ──分类──>  Extractor  ──Item(含 evidence)──>  Summarizer
                                                          │
                            Merger  <──sources[]────────────┘
                              │
                        ConflictResolver
                              │
                      ConfidenceGate ──> ReviewTask（人工队列）
                              │
                     FreshnessStamp（打 source_tier + data_as_of）
                              │
                        Dispatcher ──> 钉钉卡片
```

- **Extractor 不做跨条目比较**（不知道别的平台说了什么）。
- **Extractor 不做去重**（不判断"这条和另一条是不是同一件事"）。
- **Extractor 不判断该不该推给某人**（受众判定在语义层之后）。
- 这三条边界让 Extractor 可以按平台微调、按版本替换，并单独评测。
