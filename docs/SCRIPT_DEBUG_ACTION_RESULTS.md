# 原生调试的独立原操作结果

develop `20261201.14` 为既有调试启动和停止增加可选结果记录。旧 Web/API 继续使用
原响应和监管执行器；本契约不替代当前作业、日志或进程树状态。

## 接口与输入

所有接口沿用面板认证、native session/CSRF、安装身份校验和存储维护门禁。新写入
须带当前 `X-FLS-Installation`；原请求 ID 和调试 ID 都为 32 位小写十六进制字符串。
新协议拒绝额外字段、重复 JSON 字段、查询参数和大于 16 KiB 的 JSON 请求。

- `GET /api/scripts/debug-action-capabilities` 返回 `ok` 和 `capabilities`。后者严格为
  `version: 1`、`original_results: true`、`actions: ["start", "stop"]`、
  `max_records: 4096`、`max_record_bytes: 16384`、`automatic_expiry: false`。
- `POST /api/scripts/debug-runs` 的新协议 JSON 严格包含 `path`、`request_id`、
  `record_result: true`。调试 ID 与该启动 request ID 相同。
- `POST /api/scripts/debug-runs/<debug_id>/stop` 的新协议 JSON 严格包含
  `request_id`、`record_result: true`。这是独立停止动作 ID，须与调试 ID 不同。
- `GET /api/scripts/debug-action-requests/<request_id>` 返回 `ok: true` 和
  `receipt`。只读取独立结果，不读当前历史、脚本文件、日志或进程，不取得结果写锁，
  不修复或补写记录。成功及失败响应均为 `Cache-Control: no-store`。

新 POST 的可解析业务响应增加 `receipt`；重复 POST 只返回原回执，不保证带旧
`run` 字段。APP 恢复时只使用 GET，不通过重复 POST 查询结果。相同 ID 不同意图
返回 `409 debug_request_conflict`。已有新协议启动记录时，无标记的旧 POST 也不能
绕过记录再次启动。只在旧历史出现的启动不能事后补成新协议的成功证据。

## 七字段回执

公开回执严格包含以下字段，不含路径、命令、日志、输入内容、凭据或签名：

```json
{
  "request_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "kind": "script_debug",
  "action": "start",
  "state": "recorded",
  "status": "accepted",
  "debug_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "code": "start_accepted"
}
```

| action | state | status | code | 含义 |
| --- | --- | --- | --- | --- |
| start/stop | unknown | unknown | interrupted | 已登记，尚无持久终态；不得重放 |
| start | recorded | accepted | start_accepted | 已受理启动，不证明脚本成功 |
| stop | recorded | accepted | stop_requested | 已保存本次停止意图，不证明进程树退出 |
| stop | recorded | unchanged | already_terminal | 作业已结束，本次没有新停止意图 |
| stop | recorded | unchanged | stop_already_requested | 已有其他停止意图，本次没有新增 |
| start/stop | recorded | rejected | invalid_request/not_found/busy/unsupported | 原动作被拒绝 |
| start/stop | recorded | unknown | interrupted/operation_unavailable/legacy_request_exists | 原动作效果不能确认 |

`recorded` 仅表示该有限结果已持久化，不等于操作成功。停止旧的非 managed 作业
不支持新协议，返回拒绝结果；原旧协议行为保持可用。停止派发后运行记录消失时，
返回未知原结果，不据记录消失推断进程退出。

## 存储和失败边界

独立记录位于 `BASE_DIR/.script_debug_requests/<request_id>.json`，锁文件为
`BASE_DIR/.script_debug_requests.lock`。使用现有 receipt I/O、跨进程 lease、
私有权限、HMAC 意图摘要/签名、父目录身份检查及原子发布。意图只保存摘要。
无自动过期，容量满拒绝新登记。持久终态冻结，不随历史裁剪、删除脚本、后续停止
或同路径新调试改变。登记失败时不派发；副作用后的终态发布失败保留 prepared
未知结果，不能显示为“未执行”。

原结果缺失返回 `404 debug_receipt_missing`；坏签名、错误身份/权限或不可读取返回
`503 debug_receipt_unavailable`；容量满返回 `503 debug_receipts_full`；锁忙返回
`503 debug_receipts_busy`。读取失败不修复原文件，不扫描历史推断结果。认证失败或
安装身份变化不等于服务端缺能力。

## 验证范围

`tests/test_script_debug_action_receipts.py` 和
`tests/test_native_script_debug_receipts.py` 覆盖只读查询、缺失/损坏、权限与链接、
容量、原子发布失败、线程/进程重复登记、真实受控脚本、停止意图先于退出、终态
写失败、历史删除及停止期间记录消失；既有调试 API/worker/recovery 回归继续运行。
两文件纳入 Linux/Windows Native 工作流；本机不支持的硬链接场景由 CI 执行。

本批仅后端契约，APP 五字段索引、派发门禁、原生原结果和真实 HTTP 重建配对尚未
接入。全量在线脚本域、主题验收及正式发布条件继续开放。
