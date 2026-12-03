# campus-agent · 校园事务聚合 Agent 框架

把钉钉、学习通、知到/智慧树、云班课四路学校信息，收敛成一套可溯源、可去重、可推送的统一事务流。

## 现状

| 目录 | 内容 | 状态 |
|---|---|---|
| `docs/ARCHITECTURE.md` | 架构设计 v0.2（分层、决策、路线、风险） | 定稿待评审 |
| `docs/PLATFORM-MATRIX.md` | 四平台官方接入能力矩阵 + 待人工确认清单 | 调研完成 |
| `docs/EXTRACTION-SPEC.md` | 抽取层契约（JSON Schema、溯源校验、置信规则、提示词） | 定稿待评审 |
| `schema/canonical.schema.yaml` | 统一数据模型（12 个实体） | 定稿 |
| `src/campus_agent/models.py` | 运行时代数据模型（pydantic） | 定稿 |
| `src/campus_agent/connectors/base.py` | 采集层统一契约 | 定稿 |
| `src/campus_agent/store.py` `ingest.py` `extract.py` | 存储、摄取、去重合并、规则抽取 | 实现中 |
| `tests/test_smoke.py` | 幂等 / 去重 / 冲突 / 溯源 / 过期 冒烟测试 | 实现中 |

## 架构一句话

```
钉钉（实时，Stream + API）───┐
超星（导出文件，T+1）─────────┼→ 规范化 → 语义抽取 → 去重合并 → 钉钉卡片推送
智慧树（导出文件，T+1）───────┤                                ↘ 学习通站内通知兜底
云班课（导出文件，学期级）─────┘
```

详见 `docs/ARCHITECTURE.md`。

## 本地运行

```bash
cd /Users/wxc/campus-agent
PYTHONPATH=src python3 tests/test_smoke.py     # 冒烟测试
PYTHONPATH=src python3 -c "import campus_agent.ingest"   # 导入自检
```

## 硬约束（设计时不可违反）

1. 数据不出校网，钉钉用 Stream 长连接（不需要公网 IP，但必须能出站）。
2. 不抓取教学平台的学生个人页面，不逆向接口，不绕过验证码。
3. 每条推送必须带结构化字段 + 可回跳原文；不推无溯源的自由文本结论。
4. 低置信与高风险事项进人工队列，不自动推送。
5. 成绩与身份数据默认不采集、不进检索索引，开启需单独审批。

## 下一步

1. 确认三件事：部署位置、平台授权范围、试点人群（见 `docs/ARCHITECTURE.md` §12）。
2. 按 `docs/PLATFORM-MATRIX.md` §6 的 P0 清单去问平台方与学校信息中心，要书面答复。
3. M0：钉钉待办/审批/日程 → 抽取 → 卡片推送，跑通闭环。
