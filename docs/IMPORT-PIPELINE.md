# 批量导出导入管线（IMPORT-PIPELINE）

> 适用范围：超星学习通、智慧树/知到、云班课（蓝墨）。
> 事实基线（见 `docs/PLATFORM-MATRIX.md`）：这三家**都没有对外读接口**，
> 唯一官方数据出口是**机构后台导出的 Excel/CSV**。
> 所以它们在本框架里不是「connector」，而是**批量供数源**：
> 导出文件 → 字段映射 → 口径归一 → 统一事务流。

代码位置：

| 文件 | 职责 |
|---|---|
| `src/campus_agent/imports/reader.py` | CSV / XLSX 读取，整文件 sha256 |
| `src/campus_agent/imports/mapping.py` | TOML 列映射、值归一化、口径归一、canonical 抽取器 |
| `src/campus_agent/imports/runner.py` | 批次幂等、RawEvent 组装、调用 ingest、写批次与审计 |
| `config/mappings/*.example.toml` | 三个平台的示例映射（版本化口径） |

---

## 1. 管线流程

```
机构后台导出（人工/半自动，只做管理员本来就有权限的导出动作）
        │  .xlsx / .csv
        ▼
原始文件区  ──  整文件 sha256 = 文件身份；文件路径写进每条事件的 raw_ref
        │
        ▼
reader.read_table
        │  编码探测（utf-8-sig → gbk → utf-8）、首行表头、空值统一为 None
        ▼
mapping.to_canonical_rows
        │  列名多候选 → strip / regex_replace / datetime / type
        │  progress 统一归一为 0–1；原值留 raw_metric；歧义标 progress_unit_assumed
        ▼
canonical 行（title / course / due_at / student / score / progress / raw_metric / period …）
        │
        ▼
runner：canonical 行 → RawEvent
        │  platform = 配置平台；event_type = kind；source_tier = EXPORT
        │  external_id = exp_{文件sha前8}_{行号}_{标题hash前8}  ← 同文件同行稳定
        │  evidence_type = export（落到 item_sources）
        ▼
ingest_events（复用现有摄取管道，不重写）
        │  ① 硬键幂等：(platform, external_id)
        │  ② 软键去重：(kind, 归一化标题, course_key, due ±24h)
        │  ③ 冲突检测：同事务不同来源 due 不一致 → CONFLICT，等人工裁决
        ▼
events / items / item_sources
        │
        ▼
import_runs（批次） + audit_log（action="import"，append-only）
```

### 幂等有三层，逐层兜底

1. **批次幂等**：批次键 = `(platform, source_label, file_sha256, period, mapping_version)`，
   已导入且 `row_count > 0` → 直接返回既有批次（`skipped_duplicates = rows_read`）。
   `period` 为空时退化为 `(platform, source_label, file_sha256)`；
   `mapping_version` 不同（新口径）不会被当成同一批次跳过。
   查询走 `Store.find_import_run(...)`，不再扫描审计日志。
2. **硬键幂等**：即使批次查询失效，`external_id` 由文件 sha + 行号 + 标题派生，
   同一文件重放会被 `events` 表的 `(platform, external_id)` 唯一键挡住。
3. **软键去重**：文件重新导出后 sha 变了、但内容行相同 → 由 ingest 的
   `(kind, 归一化标题, course_key, due ±24h)` 合并到同一 Item，只追加 Source。

> 注意：`progress` / `score` 等按学生粒度的数据保留在 `events.payload_json` 与
> `item_sources` 的溯源里；`Item` 仍是「班级级事务」（如一次作业）——
> 这是与钉钉待办同构的关键，不要把每个学生的成绩行拆成独立事务。

---

## 2. 三个平台的口径差异（**不可等同**）

| | 超星学习通 | 智慧树 / 知到 | 云班课（蓝墨） |
|---|---|---|---|
| 官方数据出口 | 教师端「统计」一键导出（学生综合成绩/分项成绩、学习进度与任务点、学情统计、签到表…） | 「学习进度 / 学生学习报表」导出、教学数据报告、成绩导出 | 后台「任务中心」异步导出（质量基础数据/出勤等） |
| 示例列 | `课程名称`、`作业名称`、`截止时间`、`学号`、`任务点完成率`、`成绩` | `课程名称`、`学生姓名`、`学号`、`已观看视频数`、`章节测验完成数`、`总视频数`、`总章节测验数`、`学习时长(分钟)` | `班课名称`、`教师姓名`、`学号`、`出勤状态`、`出勤次数`、`签到时间` |
| 指标定义 | **任务点完成率** = 已完成任务点数 / 任务点总数（任务点粒度，可能受反刍比影响） | **学习进度** = (看完视频数 + 做完章节测验数) / (总视频数 + 总章节测验数) | **出勤口径** = 出勤状态 + 出勤次数（不是学习进度） |
| `progress_semantics` | `task_point_rate` | `watched_video_plus_chapter_quiz_ratio` | 不适用（无 progress） |
| 归一结果 | 0–1 比例，原值 → `raw_metric` | 0–1 比例，分子/分母 → `progress_numerator/denominator`、`raw_metric` | 不产出 progress；保留 `status` / `attendance_count` |
| 计算方式 | 单列百分比转换 | `[computed.watched_plus_quiz]` 分子分母各自求和 | 直通字段 |

**必须写死的结论：**

- 超星的「任务点完成率」与智慧树的「视频数 + 章测试比例」**不是同一个指标**：
  分子分母定义不同、统计对象不同（任务点 vs 视频/测验）、刷新时点不同。
- 云班课的「出勤次数」更不是进度，不能混进任何「学习进度」排序或预警阈值。
- 因此：**跨平台 progress 不可直接比较、不可合并排名、不可共用阈值**。
  下游若要做「学习进度预警」，必须按 `progress_semantics` 分桶，并显式标注口径；
  比较只能发生在**同一 `progress_semantics` 内**。
- 同一学生跨平台的「学习进度」如需合并展示，只能并列展示并注明来源与口径，
  不得求平均。

`config/mappings/zhidao_progress.example.toml` 的注释里也重复了这条约束，
防止有人复制配置时把两个口径混用。

---

## 3. 映射配置字段说明

配置文件是 TOML，`mapping_version` 是**口径版本号**，必须随口径变化而递增。

### 3.1 顶层字段

| 字段 | 必填 | 说明 |
|---|---|---|
| `platform` | 是 | `xxt` / `zhidao` / `ybk` / `dingtalk` / `manual`（`Platform` 枚举） |
| `source_label` | 建议 | 批次来源标签，参与批次幂等键；例如「超星教师端 统计-作业导出」 |
| `kind` | 是 | 事务类型：`assignment` / `attendance` / `progress` / `notice` / `exam` / `quiz`；同时作为 `RawEvent.event_type` |
| `period_field` | 否 | 从哪一列取学期/周期（如 `学期`），作为 `period` 维度与批次幂等键的一部分 |
| `progress_semantics` | 否 | 口径标识（如 `task_point_rate`），写进批次 notes 与事件 payload，供回溯 |
| `mapping_version` | 建议 | 口径版本，如 `xxt-homework-v1`；缺省时用配置内容 sha256 前 12 位派生 |
| `title_template` | 否 | 标题模板，用原始列名占位：`"{课程名称} · {学生姓名}"`。用于保证「一个学生 × 一门课」不被软键合并 |
| `period_start` / `period_end` | 否 | 批次起止日期（`YYYY-MM-DD`）；也可在 `period` 值里写 `2026-09-01~2026-12-31` 自动解析 |

### 3.2 `[columns]`：canonical 字段 → 候选列名列表

```toml
[columns]
title    = ["作业名称", "作业标题", "title"]
course   = ["课程名称", "课程"]
due_at   = ["截止时间", "截止日期", "due"]
student  = ["学号", "学生学号"]
score    = ["成绩", "分数"]
progress = ["任务点完成率", "学习进度"]
raw_metric = ["任务点完成率"]
```

- 按列表顺序取**第一个非空**候选；列不存在不报错，但会产生「候选列都不存在」告警。
- 除内置字段外，可以自由增加字段（如 `status`、`signed_at`、`attendance_count`、
  `study_minutes`），它们会原样进入 canonical 行与事件 payload，便于溯源。
- `title` 可由 `title_template` 覆盖；模板缺列时该段留空。

### 3.3 `[column_rules.<field>]`：值归一化规则

| 键 | 取值 | 说明 |
|---|---|---|
| `strip` | `true` | 去首尾空白（含全角空格） |
| `regex_replace` | `[["\\s+", " "], …]` | 依次执行 `re.sub`；用于压缩空白、去单位等 |
| `format` | `"datetime"` | 按时间解析；产出带偏移的 ISO 8601 |
| `timezone` | `"Asia/Shanghai"` | `format=datetime` 时使用；tzdata 缺失时固定 +08:00 兜底 |
| `formats` | `["%Y-%m-%d %H:%M", …]` | 多格式依次尝试；全部失败则置 `None` 并告警，不抛异常 |
| `type` | `"float"` / `"int"` / `"str"` | 数值/字符串强制转换；失败置 `None` 并告警 |
| `unit` | `"percent"` / `"ratio"` / `"auto"` | 进度单位声明 |
| `to_ratio` | `true` | 保留键；`progress` 无论如何都会归一为 0–1 |
| `computed` | `"watched_plus_quiz"` | 引用 `[computed.<name>]` 计算式 |

**进度单位歧义**（`unit` + 取值启发式）：

| 原始值 | `unit` | 结果 | `progress_unit_assumed` |
|---|---|---|---|
| `"85.5%"` | 任意 | `0.855` | `false`（`%` 显式） |
| `85.5` | `percent` | `0.855` | `false` |
| `0.855` | `percent` | `0.855`（不二次放大） | `true` |
| `85.5` | `auto` / 未配置 | `0.855` | `true` |
| `0.855` | `auto` / 未配置 | `0.855` | `true` |

标记会进入 canonical 行、事件 payload，并汇总写入 `import_runs.notes`
（`progress_unit_assumed_rows=N`）与审计 detail。

### 3.4 `[computed.<name>]`：口径计算式

```toml
[column_rules.progress]
computed = "watched_plus_quiz"

[computed.watched_plus_quiz]
numerator   = ["已观看视频数", "章节测验完成数"]
denominator = ["总视频数", "总章节测验数"]
```

- `numerator` / `denominator` 各自是**若干列求和**（也允许每项写候选列名列表）。
- 结果 = 分子和 / 分母和，裁剪到 0–1；分母为 0 时置 `None` 并告警。
- `raw_metric` 自动写成 `"14/20"` 形式，分子分母另存 `progress_numerator/denominator`。

---

## 4. 批次与口径版本如何保证可回溯

一次导入会留下**四组互相印证的锚点**：

| 锚点 | 落地位置 | 作用 |
|---|---|---|
| `file_sha256` | `import_runs.file_sha256`（专列）、`mapping_json`、审计 detail、每条事件 payload | 文件级身份；批次幂等键；证明「这批数据来自哪个文件」 |
| `mapping_version` | `import_runs.mapping_version`（专列）、`mapping_json`、notes、审计 detail | 口径版本；批次幂等键；证明「用哪套口径解释的」 |
| `config_sha256` | `import_runs.mapping_json.config_sha256` | 配置内容指纹；同版本号下防止配置被偷改 |
| `period` | `import_runs.period`（专列）、`mapping_json`、notes、审计 detail、事件 payload | 学期/周期维度；批次幂等键；避免跨学期串数据 |
| `row_count` / `imported_count` | `import_runs` 专列 | 读入行数 / 实际落到 Item 的行数（新建 + 合并，不含重复跳过） |
| `import_run_id` | `import_runs.id`、`audit_log.target_id`、`ImportResult.import_run_id` | 批次主键；任一事件都能经审计回到批次 |

补充：

- **配置快照**：`mapping_json` 里保存了完整的 `columns` / `column_rules` / `computed`
  与 `config_sha256`。即使原 TOML 后来被改，旧批次的解释规则仍可复现。
- **事件级溯源**：每条事件有 `raw_ref = <文件路径>#row=N`、`raw_hash`、
  `payload.file_sha256`、`payload.row_number`；`item_sources` 里
  `evidence_type=export`。
- **审计不可改**：`audit_log` 由 SQLite 触发器保证 append-only，
  批次记录不会被静默篡改。
- **口径升级规则**：口径变了 → **新建 `mapping_version`**（新文件或改版本号），
  旧批次与旧 Item 保留原样；禁止原地改已发布版本的语义。
- **批次去重规则**：键是
  `(platform, source_label, file_sha256, period, mapping_version)`；同一文件、
  同一口径重复导入直接复用既有批次，不产生新 Item。
- **period 为空**：批次键退化为 `(platform, source_label, file_sha256)`，
  notes 会写明「period 为空：批次按 … 文件哈希(file_sha256) 判定」。
- **新口径重导**：同一文件在 `mapping_version` 变化后会形成新批次，notes 写明
  「同一文件在新口径下重新导入（旧 mapping_version=…）」。注意：行级
  `external_id` 仍由文件 sha 派生，所以已存在的原始事件会被硬键幂等跳过
  （新批次 `imported_count` 可能为 0）；如需真正重算历史行，需另做事件回填，
  不能靠改口径重导。

---

## 5. 半自动导出操作规范

本管线**只读取导出文件**，不登录任何平台、不驱动浏览器、不持有平台凭据。

### 5.1 允许

- 自动化「机构管理员/教师本来就有权限做的导出动作」的**产物处理**：
  读取导出文件、字段映射、口径归一、入库。
- 对导出动作本身做**提醒/排期**（如学期末提醒教务导出），由人执行导出。
- 学校已签约的「数据联动 / 定时文件投递」产物，同样走本管线。

### 5.2 禁止（红线）

- ❌ 抓取学生个人页面、教师个人页面或任何需要登录后才能看的页面。
- ❌ 逆向平台接口、复刻私有令牌（如学习通的 `enc` 动态令牌）、模拟登录。
- ❌ 绕过验证码、风控或反爬机制。
- ❌ 使用学生个人账号批量拉取数据。
- ❌ 把导出文件（含学号、成绩、出勤）转发到未授权位置。

> 依据：超星页面反爬/动态令牌路径属逆向，平台处罚为清除学习进度、通报教务处；
> 智慧树对模拟登录/异常访问同样处罚；云班课无开放凭据体系。
> 风险由学校承担，**不进入框架设计**。

### 5.3 每批次必须登记

通过 `ImportRunner.run(..., exporter="张三（教务处）")` 记录导出人；
导入时间由 `import_runs.fetched_at` 自动记录。批次 notes 至少包含：

- `mapping_version`
- `file`（文件名）、`file_sha256`（前 16 位展示）
- `rows` / `created` / `updated` / `duplicates`
- `period`、`progress_semantics`
- `progress_unit_assumed_rows`（如有）
- `exporter`（如提供）
- `warnings`

审计 detail 同步记录 `file_sha256`、`period`、`row_count`、`imported_count`、
`mapping_version`、`exporter`。

### 5.4 调用示例

```python
import asyncio
from campus_agent.imports import ImportRunner
from campus_agent.store import Store

with Store("data/campus.db") as store:
    result = asyncio.run(
        ImportRunner().run(
            store,
            "config/mappings/xxt_homework.example.toml",
            "inbox/2026秋-超星作业导出.xlsx",
            exporter="张三（教务处）",
        )
    )
    print(result.as_dict())
```

---

## 6. 常见故障

### 6.1 列名变了

**改映射配置，不改代码。**

1. 看 `ImportResult.warnings` 里的「以下字段的候选列在文件里都不存在」；
2. 在 `[columns]` 对应字段的候选列表里补上新列名（保留旧名，兼容历史文件）；
3. 先 `dry_run=True` 跑一遍，确认 `rows_read` 与抽样字段正确；
4. 若只是列名变化、口径未变，**可以不升 `mapping_version`**；
   但要记录变更原因（审计/提交信息）。

### 6.2 口径变了

**新建 `mapping_version`，旧批次保留。**

- 复制一份配置（或递增版本号），例如 `xxt-homework-v1` → `xxt-homework-v2`；
- 旧 `import_runs` 里的 `mapping_json` 已保存旧规则，历史数据仍可解释；
- 不要修改旧版本配置文件后再用它重跑历史文件——那会让旧批次失去可复现性；
- 下游对比时按 `progress_semantics` + `mapping_version` 分桶。

### 6.3 重复导入

- 同一文件：批次幂等直接短路，`skipped_duplicates == rows_read`；
- 不同文件但内容相同：`external_id` 不同，但软键去重会合并，Item 数不增；
- 若看到 `items_updated` 增加而 `items_created=0`，是正常的合并；
- 若 `conflicts_detected > 0`，说明同事务不同来源的 `due_at` 不一致，
  Item 被标 `CONFLICT`，需人工裁决（管线本身不裁决时间）。

### 6.4 中文乱码

`reader` 依次尝试 `utf-8-sig` → `gbk` → `utf-8`。仍失败时：

- 用 Excel/LibreOffice 另存为「CSV UTF-8」或 `.xlsx` 再导入；
- 不要用 `utf-16` 或带格式的「Excel 97-2003」`.xls`（当前不支持 `.xls`）。

### 6.5 时间解析失败

`due_at` 会是 `None`，原文保留在 `due_at_raw` 与事件 payload 里，并产生告警。
在 `[column_rules.due_at].formats` 里补上实际格式即可；解析失败**不会中断整批**。

### 6.6 进度单位歧义

看 warnings 里的 `progress_unit_assumed`。若某平台导出混合了 `85.5` 与 `0.855`：

- 在 `[column_rules.progress].unit` 明确写 `percent` 或 `ratio`；
- 若同一列确实混用，保留启发式并在下游按 `progress_unit_assumed` 过滤/复核；
- 批次 notes 会记录 `progress_unit_assumed_rows=N`，便于回溯。

### 6.7 批次查不到

当前 `Store` 没有读取 `import_runs` 的公开方法，管线用 `audit_log`
（`action="import"`）作为批次台账。若审计被清空（正常情况下 append-only 不会），
仍可靠 `external_id` 硬键幂等避免重复 Item，但会重复登记一个批次。
建议补充 `Store.find_import_run(...)`（见下节）。

---

## 7. 已知边界 / 需要补的 Store 能力

1. **`import_runs` 表缺列**：现有 schema 只有
   `id / platform / source_label / period_start / period_end / fetched_at /
   row_count / mapping_json / notes`，没有 `file_sha256`、`mapping_version`、
   `imported_count` 独立列。当前把这三项打包进 `mapping_json` 与 `notes`，
   语义完整但查询不便。
2. **缺少只读查询方法**：批次幂等目前通过 `Store.list_audit()` 扫描
   `action="import"` 的审计实现（公开 API）。建议新增：

   ```python
   def find_import_run(
       self,
       platform: Platform | str,
       source_label: str | None = None,
       *,
       file_sha256: str | None = None,
       period: str | None = None,
   ) -> dict[str, Any] | None: ...

   def list_import_runs(
       self, platform: Platform | str | None = None, limit: int = 100
   ) -> list[dict[str, Any]]: ...
   ```

   以及迁移：`ALTER TABLE import_runs ADD COLUMN file_sha256 TEXT;`
   `ADD COLUMN mapping_version TEXT;` `ADD COLUMN imported_count INTEGER DEFAULT 0;`
3. **原始文件不落快照**：`raw_ref` 指向原文件路径，管线不复制文件字节。
   生产环境建议配一个独立的「原始文件区」（对象存储/只读目录）并保留
   `file_sha256` 索引，避免源文件被覆盖后无法回溯。
4. **`.xls` 不支持**：只接受 `.csv` / `.tsv` / `.txt` / `.xlsx` / `.xlsm`。
5. **`.csv` 的数字仍是字符串**：数值类型转换交给 `[column_rules].type`；
   `.xlsx` 的数值保持 `int/float/datetime` 原类型。

---

## 8. 验证

```bash
cd /Users/wxc/campus-agent
PYTHONPATH=src python3 tests/test_imports.py   # 10 项，exit 0
PYTHONPATH=src python3 tests/test_smoke.py     # 既有冒烟测试，不得回归
```
