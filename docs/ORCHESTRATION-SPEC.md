# 编排层规格（Orchestration Spec）

> 前四层（采集 → 规范化 → 语义 → 决策）都已定义。这一层把它们**接成一条每天自动跑的流水线**，并回答：进程怎么起、定时器怎么排、配置放哪、故障怎么隔离、出问题人怎么看。

## 0. 一句话

> **一个进程，多条定时流水线，一个统一事务库，一次推送出口。**
> 任何一条流水线失败都不能阻塞其他条；任何一条源没数据，日报必须说清楚缺哪一路。

---

## 1. 进程与流水线

单进程（asyncio），内含若干条独立流水线，各自独立 try/except：

| 流水线 | 触发 | 做什么 | 失败影响 |
|---|---|---|---|
| `pull_realtime` | 每 5 分钟 | 钉钉 Stream 断线重连 + 定时增量拉取 | 只影响钉钉侧事务 |
| `import_batch` | 每日 03:10 + 手动 | 扫描"导出完成"目录 → 导入 → 记录 ImportRun | 只影响批量供数侧 |
| `extract_pending` | 事件入队后 5 秒 | 对新事件跑抽取（LLM） → 写 Item + evidence | 新事务延迟出现 |
| `decide_push` | 每 15 分钟 | 评分 → 闸门 → 目标解析 → 推送 | 推送延迟 |
| `digest_morning` | 每日 07:30 | 早报 | 该次早报不发 |
| `digest_evening` | 每日 20:30 | 晚报 | 该次晚报不发 |
| `digest_weekly` | 每周一 08:00 | 周报 + 各源覆盖度 | 该次周报不发 |
| `reconcile` | 每日 04:00 | 全量对账、过期标记、源健康度 | 对账推迟 |

**关键约束**：流水线的失败只写审计与健康度，**不抛出到主循环**。一条源挂了，另外三条照跑。

### 事件驱动 vs 定时

- **事件驱动**：`extract_pending`、`decide_push` 由新事件触发（队列驱动），保证时效。
- **定时**：`pull_realtime`、`import_batch`、三个 `digest`、`reconcile` 由定时器触发。
- 定时器用 `APScheduler` 的 `AsyncIOScheduler`；若不想引依赖，用 `asyncio` 的定时循环实现同样语义。

---

## 2. 队列与背压

```
[Connector.pull] ──► [event_queue] ──► [extract] ──► [items]
                                                        │
[import_batch] ────────────────────────────────────────┘
                                                        │
                            [decide_push] ◄──────────────┘
                                 │
                          [push_queue] ──► [DingTalkClient]
```

- `event_queue` 有界（如 5000），满了 **丢弃最旧的并计数**，不阻塞采集。
- `push_queue` 有界（如 500），满了**丢弃并计数**，并在下一份日报里明示"本次推送因限流丢弃 N 条"。
- 每级队列都有 `dropped` 计数，写进 `SyncState` 与日报的覆盖度部分。**静默丢弃是本系统最不能接受的失败模式。**

---

## 3. 配置

单一入口：`config/app.toml`（示例放 `config/app.example.toml`）。

```toml
[app]
timezone = "Asia/Shanghai"
db_path = "data/campus.db"
object_dir = "data/objects"
tz = "Asia/Shanghai"

[llm]
provider = "anthropic"          # 或 openai / 本地 ollama
model = "claude-sonnet-4-5"
base_url = ""
api_key_env = "CAMPUS_LLM_API_KEY"   # **只从环境变量读 key，不写进文件**
timeout_seconds = 60
max_concurrency = 4

[dingtalk]
app_key = ""
app_secret = ""                 # 建议改为从环境变量读
robot_secret = ""
robot_code = ""
agent_id = ""
webhook_url = ""

[imports]
watch_dirs = ["data/inbox"]
mapping_dir = "config/mappings"
enabled_platforms = ["xxt", "zhidao", "ybk"]

[schedule]
pull_realtime = "*/5 * * * *"
import_batch = "10 3 * * *"
digest_morning = "30 7 * * *"
digest_evening = "30 20 * * *"
digest_weekly = "0 8 * * 1"
reconcile = "0 4 * * *"

[gate]
confidence_threshold = 0.75
stale_after_hours_export = 48
stale_after_hours_realtime = 0.5

[reminders]
before_due_hours = [72, 24, 2]        # 截止前提醒档位
overdue_daily = true                   # 逾期后每天一次
max_overdue_reminders = 5             # 超过后转「未完成追踪」——全项目唯一取值来源
```

**密钥原则**：配置文件里只放**非秘密**项；秘密走环境变量或系统钥匙串。加载时打印一次"哪些秘密缺失"（只报 key 名，不报值）。

---

## 4. 目录布局（单机内网）

```
campus-agent/
├── config/
│   ├── app.toml
│   └── mappings/            # 三个平台的列映射 + 口径版本
├── data/
│   ├── campus.db            # SQLite 事务库
│   ├── inbox/               # 平台导出文件落地区（导入后归档到 archive/）
│   ├── archive/             # 按平台+日期归档原始导出文件
│   └── objects/             # 原文快照、附件、截图
├── logs/
│   ├── app.log
│   └── audit.log            # 与库内 AuditLog 双写
└── var/
    └── state.json           # 运行时水位（与 SyncState 双写）
```

**原始文件必须保留**：`data/archive/` 里的导出文件是唯一的原始证据来源，
出事时要能按当时文件复现口径。保留期按数据级别设（导出文件通常 180 天）。

---

## 5. 目录监听（半自动导出）

`import_batch` 不去点平台的按钮，它等文件出现：

1. 人工（或半自动导出脚本）在机构后台导出，把文件放进 `data/inbox/`。
2. `import_batch` 扫描 `inbox/`，按文件名解析平台与周期（如 `xxt_2026秋_作业导出_20260901.xlsx`）。
3. 导入 → 记录 ImportRun → 文件移入 `data/archive/{platform}/{date}/`。
4. 文件名解析不出平台时 → 跳过并写审计 + 日报明示"发现无法归属的文件 N 个"。

**平台归属靠文件名约定 + 一个 `manifest.toml` 兜底**：

```toml
# config/mappings/manifest.toml
[[files]]
pattern = "xxt_*.xlsx"
platform = "xxt"
mapping = "xxt_homework.toml"
period_from_filename = true
```

---

## 6. 推送策略

| 场景 | 出口 | 限制 |
|---|---|---|
| 单条事务提醒 | 钉钉工作通知（个人） | 同一员工一天只收一条"内容相同"的消息 → **相同内容必须聚合**，不能重复推 |
| 课程级公告 | 钉钉群机器人 | 每机器人 ≤20 条/分钟 |
| 早报/晚报/周报 | 钉钉单聊 + 可选群 | — |
| 钉钉覆盖不到的用户 | 学习通站内通知（超星"发送通知"） | 需超星企业账号；按 uid 列表定向投递 |

**提醒节奏**：截止前 72h / 24h / 2h 各一次；逾期每天一次；超过 N 次转"未完成追踪"，不再逐条刷屏。

**唯一取值来源**：`config/app.toml` 的 `[reminders].max_overdue_reminders`（当前默认 **5**）。
`DELIVERY-SPEC.md` 与 `UX-SPEC.md` 都引用这一个值，不允许各写各的默认数。

**幂等**：同一条 item 在同一提醒档位只推一次（用 `meta` 里的 `reminder_slot` + item_id 做去重键）。

---

## 7. 故障隔离与降级

| 故障 | 表现 | 处理 |
|---|---|---|
| 钉钉 token 失效 | 401 | 强制刷新一次；再失败则该流水线降级，等下个周期 |
| 钉钉限流 | 90002 / 90019 | 指数退避 + 计数；连续超限则本轮跳过，日报显示"钉钉推送受限" |
| 消息服务暂停 | 20001 | 停止推送，保留待推队列，日报明示 |
| 某平台解析失败 | 抽取校验不过 | 记失败率；≥20% 降级、≥50% 熔断该源，日报显示"该源数据暂缺" |
| LLM 不可用 | 抽取超时/报错 | 降级为规则抽取（标题+原文），标 `summary_source = rule` |
| 导入文件损坏 | openpyxl 抛错 | 该批次失败，不影响其他批次；记录 ImportRun 失败原因 |
| 数据库锁 | sqlite busy | 单连接 + WAL + 短事务；重试 3 次 |

**熔断后的对外表达**：日报里必须出现"XX 平台数据自 <时间> 起暂缺"，而不是安静地少推几条。

---

## 8. 健康度与可观测

每个平台一条 `SyncState`：`cursor`、`last_pull_at`、`last_reconcile_at`、`parse_failure_rate`、`health`（ok/degraded/broken）。

- `health` 由失败率推导：<20% ok，20%–50% degraded，≥50% broken。
- 每日早报包含一段"数据健康"：每个平台 状态 / 条目数 / 数据截至时间 / 滞后标记 / 丢弃计数。
- 日志用结构化 JSON 行（`timestamp level component platform account_id event item_id msg`），便于 grep 与告警。

---

## 9. 部署

### 9.1 容器

```yaml
# docker-compose.yml（要点）
services:
  campus-agent:
    build: .
    restart: unless-stopped
    env_file: [.env]          # 只放密钥
    volumes:
      - ./config:/app/config:ro     # 配置只读挂载
      - ./data:/app/data             # 数据与原始文件
      - ./logs:/app/logs
    network_mode: bridge       # 需出站访问钉钉；不需要入站
```

**出站依赖**：钉钉 Stream（长连接）与 LLM API。内网无需 NAT 映射与公网 IP。

### 9.2 不用容器时

systemd unit：

```ini
[Unit]
Description=Campus Agent
After=network-online.target

[Service]
Type=simple
User=campus
WorkingDirectory=/opt/campus-agent
EnvironmentFile=/etc/campus-agent.env
ExecStart=/opt/campus-agent/.venv/bin/python -m campus_agent
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

### 9.3 权限

- 进程用户 `campus`，只对 `data/` 有写权限，`config/` 只读。
- `data/` 属主与 umask 0077（成绩与身份数据不可被同机其他用户读取）。
- 密钥文件 `0600`。

---

## 10. CLI 入口

```
python -m campus_agent run                  # 启动全部流水线（常驻）
python -m campus_agent pull --platform dingtalk
python -m campus_agent import --file data/inbox/xxx.xlsx --mapping config/mappings/xxt_homework.toml
python -m campus_agent digest --kind morning
python -m campus_agent review list          # 人工确认队列
python -m campus_agent review approve <item_id>
python -m campus_agent query "我这周还有哪些没交"   # RAG 问答
python -m campus_agent health               # 各源健康度与覆盖度
python -m campus_agent audit --limit 50
```

**`review` 与 `query` 是给人的出口**，不是给 Agent 的。这两个命令必须能在一台没有 UI 的服务器上用。

---

## 11. M0 接线清单（钉钉闭环）

最小可跑通版本只需要：

- [x] `Store`（SQLite，已实现）
- [x] `ingest_events`（幂等 + 去重 + 冲突，已实现）
- [x] `RuleExtractor`（无 LLM 也能跑，已实现）
- [ ] `DingTalkClient` + `DingTalkConnector`（并行 lane 实现中）
- [ ] `render_card` + `Sender`（并行 lane 实现中）
- [ ] `run_gate` + `resolve_targets`（并行 lane 实现中）
- [ ] `python -m campus_agent run --only pull_realtime,decide_push,digest_morning`
- [ ] 端到端验收：一条真实钉钉待办 → 卡片推回钉钉手机端，点按钮跳回钉钉原文

**验收标准只有一条**：手机上收到卡片，点按钮能跳回原始事务页面，且卡片上的截止时间与钉钉里一致。

其余能力（LLM 抽取、导入管线、三源融合、问答）都不在 M0 的关键路径上。
先让闭环转起来，再加智能。
