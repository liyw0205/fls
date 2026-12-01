# 在线脚本源管理原操作结果 v1

本契约只覆盖源管理五条操作。`record_result: true` 为可选的新协议；原有
Web/API 执行器、目录门禁、源/缓存/刷新身份锁与 revision 检查继续复用。
APP 接入、真实 HTTP 重建点击和最终配对仍须独立验证，不因后端支持计为完成。

## 能力和查询

- `GET /api/online-scripts/source-action-capabilities` 返回 `ok` 和 `capabilities`。
  能力严格六字段：`version: 1`、`original_results: true`、
  `actions: ["source_save", "refresh", "refresh_retry", "refresh_confirm", "refresh_recover"]`、
  `max_records: 4096`、`max_record_bytes: 16384`、`automatic_expiry: false`。
- `GET /api/online-scripts/source-action-requests/<request_id>` 返回 `ok` 和 `receipt`。
  两个 GET 都拒绝查询参数，使用原认证、安装身份检查和 `Cache-Control: no-store`。
  不存在返回 404，签名、文件或 schema 无法验证返回 503；都不推断操作是否发生。
- 原结果 GET 只读 `.online_source_requests/<request_id>.json`，不取回执 writer 锁，
  不读当前源、刷新历史、日志、代理配置或当前执行状态，不抓取、不发布、不修复。
  通用目录读门禁与管理员认证仍适用。

## 写请求

新协议必须为 JSON 对象、无查询参数，带正确的 `X-FLS-Installation`，并满足
既有 session/CSRF。请求 ID 为 32 位小写十六进制，以下字段必须完整且不得额外添加。

| 操作 | 路由 | JSON 字段 |
| --- | --- | --- |
| `source_save` | `PUT /api/online-scripts/source` | `request_id`, `record_result: true`, `json_text`, `cache_revision` |
| `refresh` | `POST /api/online-scripts/refresh` | `request_id`, `record_result: true`, `proxy_id` |
| `refresh_retry` | `POST /api/online-scripts/refresh-retry/<original>` | `request_id`, `record_result: true`, `proxy_id` |
| `refresh_confirm` | `POST /api/online-scripts/refresh-confirm/<original>` | `request_id`, `record_result: true` |
| `refresh_recover` | `POST /api/online-scripts/refresh-recover/<original>` | `request_id`, `record_result: true` |

`refresh` 的 request ID 同时是当前刷新查询 ID；retry 使用新的 request ID 并关联
父请求，confirm/recover 也使用不同于原刷新的独立动作 ID。不使用旧 retry 别名
`retry_request_id`。源保存保留 8 MiB 请求、4 MiB 缓存/规范化结果限制；其他新
请求限制 16 KiB。重复 JSON 字段拒绝。

副作用前先持久化 prepared。相同 ID/动作/父 ID/输入只返回原回执，不再进入
当前源或刷新 helper；输入或关联不同返回 409。旧 API/Web 刷新和重试也拒绝复用
已有独立回执的 ID。APP 已经尝试的 ID 只能 GET；禁止通过重复 PUT/POST 恢复。

旧 Web 刷新/重试遇到已登记或损坏回执时保留原 ID，显示原结果待查询；
不可读返回原 503，不显示未启动，也不提供重新同步表单，不覆盖损坏记录。

## 八字段回执

`request_id`, `kind: "online_script_source"`, `action`, `state`, `status`,
`refresh_request_id`, `original_request_id`, `code`，不得依赖额外字段。

| action | refresh_request_id | original_request_id |
| --- | --- | --- |
| source_save | null | null |
| refresh | 本次 request_id | null |
| refresh_retry | 本次 request_id | 原刷新 ID，必须与本次不同 |
| refresh_confirm / refresh_recover | 原刷新 ID，必须与本次不同 | 同一原刷新 ID |

| state | status | code | 适用动作 |
| --- | --- | --- | --- |
| unknown | unknown | interrupted | 所有，prepared 后未确认终态 |
| recorded | saved | source_saved | source_save |
| recorded | accepted | refresh_accepted | refresh |
| recorded | accepted | retry_accepted | refresh_retry |
| recorded | confirmed | published / not_published | refresh_confirm |
| recorded | repaired | receipt_recovered | refresh_recover |
| recorded | rejected | invalid_request / not_found / conflict | 所有，仅确认尚未尝试副作用的拒绝 |
| recorded | unknown | operation_unavailable / legacy_request_exists | 所有，完成结果未确认或存在旧请求 |

源保存只有实际写入及锁内后续读取均成功才记录 saved。刷新/重试只记录提交受理，
不随线程完成推进成发布成功；旧刷新 replay 不冒充本次新受理。确认冻结当时
fingerprint 检查所得的 published/not_published；不证明当前缓存之后仍相同。
repaired 只证明本次修复 helper 成功，不证明原刷新发布或任务源同步成功。
401/存储失败/当前状态等都不能替代该原结果。已终结回执永久冻结，不自动过期。

## 存储与边界

独立目录位于 BASE_DIR，沿用 `receipt_io` 原子发布、fsync、文件身份检查、私有
权限、HMAC 签名和进程 lease。writer 锁只包登记/终态，不跨越缓存/刷新锁。
输入仅持久化带域隔离的 HMAC，不保存 JSON、revision、代理、路径、日志或凭据。
回执只保存固定动作和关联 ID，最多 4096 条，每条 16 KiB，满时拒绝新操作，
不自动淘汰未知记录。坏回执不覆盖，终态写失败保留 prepared/unknown。

APP 手机索引仍只能存 panel/installation/kind/id/time 五字段。恢复先验证安装
身份，再只查原 ID；只有用户明确打开当前刷新或源编辑页才读取可变状态。
旧端没有能力时限制这五类新写操作，不能回退成没有记录的提交。

## 验证范围

`test_online_source_action_receipts.py` 覆盖签名/schema、冻结、容量、重复/冲突、
线程和进程登记、GET 不取 writer 锁、缺失/损坏及链接拒绝。
`test_native_online_source_receipts.py` 覆盖真实缓存保存、并发 HTTP 唯一写、两类
确认和真实回执修复、受控 HTTP 下载的真实刷新线程、五类派发前写失败及效果后
终态失败、清历史/改缓存后查询和旧协议禁止重放、认证/CSRF/安装身份。
新两文件纳入 Native backup regression 的 Linux/Windows original action receipts。
本机与实际平台结果须绑定提交和工作流记录；不替代 APP 配对或全量发布验收。
