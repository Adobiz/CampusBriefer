# 钉钉连接器接入说明

> 代码：`src/campus_agent/connectors/dingtalk.py`
> 配置：`config/dingtalk.example.toml`
> 测试：`tests/test_dingtalk.py`（`httpx.MockTransport`，无真实网络）
> 调研基线：`docs/PLATFORM-MATRIX.md` §1

本文把「已确认」「已查官方文档但不在任务清单」「仍需租户实测」三类信息分开写，
避免把推测当事实。带 ⚠️ 的条目是下一轮人工核对入口。

---

## 1. 接口清单

| 接口 | 路径 | 新旧版 | 用途 | 官方文档 URL | 是否在任务清单内确认 |
|---|---|---|---|---|---|
| 获取企业内部应用 token | `POST /v1.0/oauth2/accessToken` | 新版 | 换 accessToken，请求头携带 | https://open.dingtalk.com/document/orgapp/obtain-the-access_token-of-an-internal-app | ✅ 是 |
| 发送工作通知 | `POST /topapi/message/corpconversation/asyncsend_v2` | 旧版 | 给指定 userid 发应用通知 | https://open.dingtalk.com/document/orgapp/asynchronous-sending-of-enterprise-session-messages | ✅ 是 |
| 自定义机器人 Webhook | `POST {webhook_url}`（通常 `https://oapi.dingtalk.com/robot/send?access_token=...`） | 旧版 | 群消息，支持加签 | https://open.dingtalk.com/document/orgapp/custom-robots-send-group-messages | ✅ 是 |
| 机器人发群聊消息（接口方式） | `POST /robot/send` | 旧版 | body 含 `robotCode`、`openConversationId` | https://open.dingtalk.com/document/orgapp/the-robot-sends-a-group-message | ✅ 路径/字段按任务清单；⚠️ 官方当前「机器人发送群聊消息」页面展示的是新版路径，与旧版 `/robot/send` 不同，见 §2 |
| 创建钉钉待办 | `POST /v1.0/todo/users/{unionId}/tasks?operatorId=...` | 新版 | 创建第三方待办 | https://open.dingtalk.com/document/orgapp/add-dingtalk-to-do-task | ✅ 路径族；body 字段见 §2 |
| 查询企业下用户待办 | `POST /v1.0/todo/users/{unionId}/org/tasks/query` | 新版 | 拉取未完成待办 | https://open.dingtalk.com/document/orgapp/query-the-to-do-list-of-enterprise-users | ➖ 任务清单外，已查官方文档 |
| 获取审批实例 ID 列表 | `POST /topapi/processinstance/listids` | 旧版 | 按 processCode + 时间窗拉审批 | https://open.dingtalk.com/document/orgapp/operation-to-retrieve-a-list-of | ➖ 任务清单外，已查官方文档 |
| 获取单个审批实例详情 | `POST /topapi/processinstance/get` | 旧版 | 拉审批详情 | https://open.dingtalk.com/document/orgapp/obtains-the-details-of-a-single-approval-instance | ➖ 任务清单外，已查官方文档 |
| 查询日程列表 | `GET /v1.0/calendar/users/{userId}/calendars/{calendarId}/events` | 新版 | 拉时间窗内日程 | https://open.dingtalk.com/document/orgapp/query-an-event-list | ➖ 任务清单外，已查官方文档 |
| 获取公告 ID 列表 | `POST /topapi/blackboard/listids` | 旧版 | 按时间窗/分类拉公告 ID | https://open.dingtalk.com/document/orgapp/obtains-the-id-list-of-announcements-that-are-not-deleted | ➖ 任务清单外，已查官方文档 |
| 获取公告详情 | `POST /topapi/blackboard/get` | 旧版 | 拉公告正文 | https://open.dingtalk.com/document/orgapp/obtains-the-details-of-a-bulletin-that-is-not-deleted | ➖ 任务清单外，已查官方文档 |
| Stream 事件订阅 | WebSocket（SDK 接入） | 新版 | 实时事件，无需公网 IP | https://open.dingtalk.com/document/orgapp/stream | ✅ 是（方式） |

### 代码中的常量

- 路径：`ENDPOINT_TOKEN`、`ENDPOINT_WORK_NOTIFICATION`、`ENDPOINT_ROBOT_SEND`、
  `ENDPOINT_TODO_CREATE`、`ENDPOINT_TODO_QUERY`、`ENDPOINT_APPROVAL_LIST`、
  `ENDPOINT_APPROVAL_GET`、`ENDPOINT_CALENDAR_EVENTS`、
  `ENDPOINT_ANNOUNCEMENT_LIST`、`ENDPOINT_ANNOUNCEMENT_GET`
- 字段：`FIELD_*`（响应/请求键名）
- 错误码：`RETRYABLE_CODES`、`TOKEN_INVALID_CODES`

---

## 2. 待核实字段清单

> 这里列出「代码里用了、但不在任务给定确定项清单内」的字段。前两列是下一轮人工
> 核对的直接入口；本轮已尽量对照官方文档，但仍需在真实租户上验证。

### 2.1 token

| 字段 | 代码/位置 | 官方文档 | 状态 |
|---|---|---|---|
| `appKey` / `appSecret` | `_fetch_token()` 首选 body | https://open.dingtalk.com/document/orgapp/obtain-the-access_token-of-an-internal-app | ✅ 任务清单确认；官方新版写作 Client ID/Secret，代码失败后自动尝试 `clientId`/`clientSecret` |
| `accessToken` / `expireIn` | `FIELD_ACCESS_TOKEN` / `FIELD_EXPIRE_IN` | 同上 | ✅ 官方示例；代码另兼容 `access_token`/`expiresIn` |
| `x-acs-dingtalk-access-token` | `_headers()` | 同上 | ✅ 任务清单确认 |

### 2.2 待办

| 字段 | 代码/位置 | 官方文档 | 状态 |
|---|---|---|---|
| `{unionId}` 路径参数、`operatorId` query | `create_todo()` / `_pull_todos()` | https://open.dingtalk.com/document/orgapp/add-dingtalk-to-do-task | ✅ 官方文档确认（企业内应用传 unionId） |
| `sourceId`、`subject`、`creatorId`、`executorIds`、`detailUrl.appUrl` / `detailUrl.pcUrl` | `create_todo()` body | 同上 | ✅ 官方文档确认；任务清单确认「必须带 detailUrl」「sourceId 唯一」，代码强制校验 |
| `priority`、`notifyConfigs.dingNotify` | 未写入代码（只透传业务层未来需要时再加） | 同上 | ➖ 未用；需要时补 |
| `POST /v1.0/todo/users/{unionId}/org/tasks/query` | `ENDPOINT_TODO_QUERY` | https://open.dingtalk.com/document/orgapp/query-the-to-do-list-of-enterprise-users | ⚠️ 任务清单只说 `/v1.0/todo/...`，此具体路径为官方文档补充，需租户实测 |
| `isDone`、`nextToken`（请求） | `_pull_todos()` | 同上 | ⚠️ 同上 |
| `todoCards`、`taskId`、`subject`、`dueTime`、`createdTime`、`modifiedTime`、`sourceId`、`detailUrl`（响应） | `FIELD_TODO_*` | 同上 | ⚠️ 同上 |
| 待办查询只返回「detailUrl 非空」的企业待办；已完成最多回溯 180 天 | 文档约束 | 同上 | ⚠️ 影响首次全量范围，需业务确认 |

### 2.3 审批

| 字段 | 代码/位置 | 官方文档 | 状态 |
|---|---|---|---|
| `process_code`、`start_time`、`end_time`、`size`、`cursor` | `_pull_approvals()` | https://open.dingtalk.com/document/orgapp/operation-to-retrieve-a-list-of | ⚠️ 已查官方文档；时间范围硬限制：start 距现在 ≤120 天（传 end 时 ≤365 天） |
| 响应 `result.list`、`result.next_cursor` | `FIELD_APPROVAL_*` | 同上 | ⚠️ 同上 |
| `process_instance_id` | `_pull_approvals()` get body | https://open.dingtalk.com/document/orgapp/obtains-the-details-of-a-single-approval-instance | ⚠️ 同上 |
| 响应 `process_instance.title` / `create_time` / `status` / `form_component_values` | payload 原样保留 | 同上 | ⚠️ 表单字段随模板变化，代码不映射，全部留在 payload |
| 旧版审批接口「暂不支持新增申请」 | 权限 | 同 listids 页面 | ⚠️ 新应用可能拿不到权限，需信息中心确认（见 §3） |

### 2.4 日程

| 字段 | 代码/位置 | 官方文档 | 状态 |
|---|---|---|---|
| `{userId}` 实际要求 **unionId** | `_pull_schedules()` | https://open.dingtalk.com/document/orgapp/query-an-event-list | ⚠️ 文档写「目标用户的 unionId」，字段名叫 userId；需租户实测 |
| `calendarId=primary` | `DingTalkConfig.calendar_id` | 同上 | ✅ 官方文档确认主日历固定 `primary` |
| `timeMin`、`timeMax`、`maxResults` | `_pull_schedules()` query | 同上 | ⚠️ `timeMin`/`timeMax` 最大差值一年；`maxResults` 最大 100 |
| 响应 `events[].id`、`summary`、`start.dateTime`、`start.date`、`end.dateTime` | `FIELD_EVENT_*` | 同上 | ⚠️ 已查官方文档 |
| 循环日程：未来实例不返回；用 `recurrenceId`/`seriesMasterId` 判断 | 未做展开 | 同上 | ⚠️ 当前只按平台返回的实例入 RawEvent，不自行展开循环 |

### 2.5 公告

| 字段 | 代码/位置 | 官方文档 | 状态 |
|---|---|---|---|
| `query_request.operation_userid` | `_pull_announcements()` | https://open.dingtalk.com/document/orgapp/obtains-the-id-list-of-announcements-that-are-not-deleted | ⚠️ 必须是公告管理员 |
| `query_request.page` / `page_size` / `start_time` / `end_time` / `category_id` | 同上 | 同上 | ⚠️ `page_size` 1–30；时间窗 ≤180 天；不传默认近一个月 |
| 响应 `result`（ID 数组） | `FIELD_ANNOUNCEMENT_RESULT` | 同上 | ⚠️ 已查官方文档 |
| `blackboard_id`、`operation_userid` | get body | https://open.dingtalk.com/document/orgapp/obtains-the-details-of-a-bulletin-that-is-not-deleted | ⚠️ 已查官方文档 |
| 响应 `result.id` / `title` / `content` / `author` / `gmt_create` / `gmt_modified` | payload 原样保留 | 同上 | ⚠️ 已查官方文档 |

### 2.6 工作通知

| 字段 | 代码/位置 | 官方文档 | 状态 |
|---|---|---|---|
| `agent_id`、`userid_list`、`to_all_user`、`msg` | `send_work_notification()` | https://open.dingtalk.com/document/orgapp/asynchronous-sending-of-enterprise-session-messages | ⚠️ 已查官方文档；`userid_list` 页面字段说明写最大 100，但总量限制写 5000 人/次，需确认分批策略 |
| 响应 `errcode` / `errmsg` / `task_id` | 旧版信封 | 同上 | ✅ 旧版信封通用约定 |
| 同内容一天一条、每人每天 500 条（企业内应用） | 文档约束 | 同上 | ⚠️ 上层推送需要做内容去重，连接器不做 |

### 2.7 群机器人

| 字段 | 代码/位置 | 官方文档 | 状态 |
|---|---|---|---|
| Webhook `timestamp`（毫秒）、`sign` | `send_robot_webhook()` / `_sign_webhook()` | https://open.dingtalk.com/document/dingstart/customize-robot-security-settings | ✅ 任务清单确认算法；官方安全设置页确认 timestamp 毫秒、误差 ≤1 小时 |
| `msgtype`、`text.content`、`at` | `payload` 透传 | https://open.dingtalk.com/document/orgapp/custom-robots-send-group-messages | ✅ payload 为 `dict[str, Any]`，不硬编码消息类型 |
| `robotCode`、`openConversationId` | `send_robot_to_conversation()` | https://open.dingtalk.com/document/orgapp/the-robot-sends-a-group-message | ⚠️ 任务清单确认这两个字段；官方当前「机器人发送群聊消息」页面展示的是新版路径，与本项目使用的旧版 `/robot/send` 不同。代码按任务要求走旧版；如实测 404/参数错，只需改 `ENDPOINT_ROBOT_SEND` 与字段映射，不要在其他地方散落路径 |
| 自定义机器人仅群聊、不支持文件/图片、@ 只对群成员有效 | 文档约束 | 同上 | ✅ 已知限制 |

### 2.8 错误码与重试

| 码 | 含义 | 代码处理 | 文档 |
|---|---|---|---|
| `90002` | 全局限流 | `retryable=True`，指数退避 | https://open.dingtalk.com/document/orgapp/server-api-error-codes-1 |
| `90019` | 应用维度限流 | `retryable=True` | 同上 |
| `20001` | 消息服务暂停 | `retryable=True` | 同上 |
| `40001` / `40014` | token 失效 | 强制刷新一次后重试 | 同上 |
| HTTP 429 / 5xx | 限流/服务端错误 | `retryable=True` | — |
| 权限/参数类 | 403、业务参数错 | `retryable=False`，不重试 | 同上 |

> ⚠️ 官方错误码页会随版本变化；上表只固定任务清单明确给出的码，其余错误默认
> 不重试，避免把参数错误当限流打爆接口。

---

## 3. 权限点申请建议

入口：钉钉开发者后台 → 应用详情 →「权限管理」/「接口权限」
（https://open-dev.dingtalk.com/ ）。以下按官方文档中的权限名称申请，具体 scope
编码以后台搜索到的为准。

| 能力 | 建议申请的权限 | 官方依据 |
|---|---|---|
| 待办（创建） | 待办应用中待办**写**权限；API Explorer `todo_1.0#CreateTodoTask` | https://open.dingtalk.com/document/orgapp/add-dingtalk-to-do-task |
| 待办（查询） | 待办应用中待办**读**权限；API Explorer `todo_1.0#QueryOrgTodoTasks` | https://open.dingtalk.com/document/orgapp/query-the-to-do-list-of-enterprise-users |
| 审批 | 审批实例读权限（旧版 listids/get）；⚠️ 页面标注「暂不支持新增申请」 | https://open.dingtalk.com/document/orgapp/operation-to-retrieve-a-list-of |
| 日程 | 日历应用中日程**读**权限；API Explorer `calendar_1.0#ListEvents` | https://open.dingtalk.com/document/orgapp/query-an-event-list |
| 通讯录 | 成员信息读权限（把 userid 换成 unionId、查执行人）；部门信息读权限（按部门取人时） | https://open.dingtalk.com/document/orgapp/query-user-details |
| 工作通知 | 企业内应用默认带消息通知权限，无需单独申请 | https://open.dingtalk.com/document/orgapp/asynchronous-sending-of-enterprise-session-messages |
| 公告 | 读取钉钉公告微应用数据的权限；操作人须为公告管理员 | https://open.dingtalk.com/document/orgapp/obtains-the-id-list-of-announcements-that-are-not-deleted |
| 事件订阅 | 事件订阅权限 + Stream 连接；测试应用与生产应用分开 | https://open.dingtalk.com/document/orgapp/stream |

**建议申请顺序**：待办读写 → 通讯录成员读 → 日程读 → 公告读 → 审批读（最后，
因为旧版审批权限可能批不下来）。工作通知默认就有，可先验证触达闭环。

---

## 4. 内网部署说明

1. **Stream 模式不需要公网 IP、域名、端口、证书、防火墙白名单**（官方「五零」）。
   应用只主动向钉钉建立 WebSocket 长连接。
2. **必须能出站访问钉钉**：至少放通 `api.dingtalk.com`、`oapi.dingtalk.com`
   的 443，以及 Stream 的 WebSocket 地址。完全气隙隔离不可行。
3. 一个应用默认最多 50 条 Stream 连接；不要为每个进程无脑开一条，建议单实例
   连接 + 内部转发，或按官方并发上限规划。
4. **测试实例会抢生产消息**：Stream 是「谁连上谁收」，同一个应用多个实例会负载
   分担而不是广播。测试环境务必使用**独立应用/独立 corp**，否则生产事件会被测试
   进程吃掉。
5. **时钟必须同步**：机器人加签 timestamp 与钉钉服务器误差不得超过 1 小时。
   容器里挂 NTP/chrony，不要依赖宿主机漂移。
6. **token 缓存是进程内的**：多进程部署时每个进程各自缓存，仍会成倍打
   gettoken；高并发建议把 `AccessTokenCache` 换成共享缓存（Redis），或保证单
   进程内 single-flight（当前实现已用 `asyncio.Lock`）。
7. **代理**：`httpx` 默认读取 `HTTP(S)_PROXY`；如走正向代理，需把
   `api.dingtalk.com` / `oapi.dingtalk.com` 加入代理白名单。
8. **密钥管理**：`config/dingtalk.toml` 不要进版本库；用环境变量/密钥管理注入。
   日志与异常已做脱敏，但不要在业务层把 `config` 整个 `repr` 出去。
9. **日志脱敏**：旧版 API 把 token 放在 URL query 里，`httpx`/`httpcore` 的
   请求日志会带上完整 URL。模块 import 时已给这两个 logger 安装过滤器，命中
   `access_token=`、`x-acs-dingtalk-access-token`、`sign=` 的记录会被替换为
   `[dingtalk request redacted]`。如果你们有统一的日志采集器，仍建议在采集侧
   再加一层 `access_token` / `sign` 脱敏规则。

---

## 5. 限流与配额速查

| 项 | 限制 | 来源/备注 |
|---|---|---|
| 工作通知单次接收人 | 企业内应用最多 **5000 人/次**；`userid_list` 字段说明写最大 100，需按实际分批 | 官方「发送工作通知」 |
| 工作通知同内容 | 同一员工**一天只能收一条内容相同**的消息 | 官方「发送工作通知」 |
| 工作通知频率 | 每分钟最多 5000 人接收；企业内应用每人每天最多 500 条 | 官方「发送工作通知」 |
| 自定义群机器人 | **20 条/分钟**；超限限流 10 分钟 | 官方「自定义机器人」 |
| 应用维度 | **40 次/秒/接口** | 官方「调用频率限制」 |
| IP 维度 | 20 秒 10000 次；超限封 5 分钟且可能返回 HTML | 官方「调用频率限制」 |
| 全局限流 | 返回 `90002` | 任务清单 + 官方错误码 |
| 应用维度限流 | 返回 `90019` | 任务清单 |
| 消息服务暂停 | 返回 `20001` | 任务清单 |
| 审批实例列表 | `size` 最多 20；start 距现在 ≤120 天；起始+结束 ≤120 天 | 官方 listids |
| 公告 ID 列表 | `page_size` 1–30；时间窗 ≤180 天；默认近一个月 | 官方 listids |
| 待办查询 | 已完成待办最多回溯 180 天；`executorIds` 官方上限 1000（任务建议 ≤100） | 官方待办文档 |
| Stream | 单应用默认 ≤50 连接 | 官方 Stream 文档 |

**重试策略**：仅 `retryable=True` 重试；指数退避 + 抖动，默认 3 次。token 失效
（40001/40014）只强制刷新一次，不占用普通重试次数。权限/参数错误不重试。

---

## 6. 最小使用示例

```python
import asyncio
from campus_agent.connectors.dingtalk import DingTalkConfig, DingTalkClient, DingTalkConnector

async def main():
    cfg = DingTalkConfig.from_toml("config/dingtalk.toml")
    async with DingTalkClient(cfg) as client:
        await client.send_work_notification(
            ["manager123"],
            {"msgtype": "text", "text": {"content": "今晚 23:59 前提交实验报告"}},
        )
        await client.send_robot_webhook(
            "https://oapi.dingtalk.com/robot/send?access_token=xxx",
            {"msgtype": "text", "text": {"content": "群通知"}},
        )
        await client.create_todo(
            title="提交实验报告",
            detail_url="https://campus.example/items/itm_1",
            executor_ids=["unionId1"],
            source_id="itm_1",
        )
        events = await DingTalkConnector(cfg, client=client).pull(since=None)
        print(len(events), "raw events")

asyncio.run(main())
```

注意：`create_todo` 缺 `detailUrl` 会直接 `ValueError`，这是官方对第三方待办的硬
要求，也是本项目「不推无溯源结论」的落点。

---

## 7. 仍需人工确认的 Top 问题

1. ⚠️ `/robot/send`（任务清单）与官方当前「机器人发送群聊消息」页面展示的新版
   路径是否等价；若不等价，以真实租户实测为准，只改 `ENDPOINT_ROBOT_SEND` 一处。
2. ⚠️ 日程 `users/{userId}` 实际是否必须 unionId；通讯录权限能否拿到。
3. ⚠️ 旧版审批接口是否还能给新应用开权限；若不能，M0 的审批拉取需要换新版
   流程中心接口或走事件订阅。
4. ⚠️ 公告操作人必须是公告管理员；学校是否允许给应用一个公告管理员账号。
5. ⚠️ 工作通知 `userid_list` 单次 100 与单次 5000 人的口径；上层是否分批。
6. ⚠️ 待办 `sourceId` 唯一性由业务侧保证；重跑/补偿时如何生成新 sourceId。
