# 在线任务导入与同步原结果 v1

此契约覆盖独立导入/同步八条写入口，复用原执行器、锁顺序、目录门禁、发布事务、
session/CSRF 与安装身份；不包含安装附带任务的七条后续操作。APP 原生接入和
实际配对尚需独立验证，后端通过不能算八条全量完成。

## 能力与查询

`GET /api/online-scripts/task-action-capabilities` 返回六字段 capabilities：
`version: 1`、`original_results: true`、下表八个 `actions`、`max_records: 4096`、
`max_record_bytes: 16384`、`automatic_expiry: false`。

`GET /api/online-scripts/task-action-requests/<request_id>` 返回 `ok` 和十字段
`receipt`。两个 GET 都拒绝查询参数、使用现有认证和安装检查、返回 no-store。
原结果只读 BASE_DIR 下独立签名记录，不取 writer 锁、不读旧导入/同步历史、
当前任务文件、源缓存、代理、调度器或刷新失败项；不下载、发布、确认、修复或
重载。不存在 404，签名/schema/文件身份无法验证 503，均不推断原操作是否发生。

## 写入契约

新请求为无查询参数的 JSON 对象，带正确 `X-FLS-Installation` 和既有认证/CSRF。
必须完整包含下表字段且没有额外字段；所有 ID 均为 32 位小写十六进制。
新协议 JSON 超过 16 KiB 在登记前拒绝；旧无标记 JSON 不套用这个新限制。
JSON 对象重复字段拒绝。task_indexes 为非空、无重复的正整数 ASCII 字符串列表；
enable_task 必须布尔值。proxy_id 为字符串，继续校验原代理白名单。

路径省略 `/api/online-scripts`；所有写入方法为 POST。

| action | 路径 | JSON 字段 |
| --- | --- | --- |
| import_tasks | /import-tasks/&lt;script&gt; | request_id, record_result: true, task_indexes, enable_task |
| import_confirm | /import-tasks-confirm/&lt;original&gt; | request_id, record_result: true |
| import_reload | /import-tasks-reload/&lt;original&gt; | request_id, record_result: true |
| import_archive | /import-tasks-archive/&lt;original&gt; | request_id, record_result: true, acknowledge: "archive" |
| task_link | /task-link/&lt;script&gt; | request_id, record_result: true, proxy_id |
| refresh_task_link | /refresh-task-link/&lt;refresh&gt;/task-link/&lt;script&gt; | request_id, record_result: true, task_link_request_id, proxy_id |
| task_link_confirm | /task-link-confirm/&lt;original&gt; | request_id, record_result: true |
| task_link_archive | /task-link-archive/&lt;original&gt; | request_id, record_result: true, acknowledge: "archive" |

import_tasks/task_link 的动作 ID 同时是原导入/同步 ID。confirm/reload/archive
使用不同于路径 original 的新动作 ID。refresh_task_link 的动作 ID 是手机新生成
的 ID，而 task_link_request_id 仍为既有刷新失败项的确定性 ID：
`sha256(refresh_id + "\0" + script_id)[:32]`。三种 ID 必须不同；原失败项的脚本、
代理和 task_link 绑定继续由既有执行器校验，不把随机动作 ID 传给旧执行器。

副作用前持久化 prepared；相同动作 ID/意图/关联只返回原回执，不再读取当前状态
或进入执行器，任何输入/关联变化返回 409。APP 已尝试 ID 只 GET，不重 POST。
旧协议不能复用已登记或损坏的动作 ID/刷新同步 ID 来导入或下载；保护同时位于
提交入口和原有原子 claim，覆盖“旧请求已进入、登记随后出现”的竞态。

普通初次导入/同步遇到已有旧请求时不重新执行（包括旧 failed），记录 unknown /
legacy_request_exists；旧成功 replay 不冒充本次效果。刷新失败项允许用户明确以
新动作 ID 继续同一个确定性同步 ID，但仍按旧执行器拒绝 active、unknown、已归档、
过期确认或绑定变化。先前动作回执不变，已成功的旧 replay 只记录本次未知。

## 十字段回执

`request_id`, `kind: "online_script_task"`, `action`, `state`, `status`,
`operation_request_id`, `refresh_request_id`, `publication`, `scheduler`, `code`。

operation_request_id 为本次进入旧执行器的原导入/同步 ID；初次普通导入/同步等于
request_id，后续动作等于路径 original，刷新失败项等于确定性 task_link_request_id。
只有 refresh_task_link 带 refresh_request_id，其他均 null。不保存脚本 ID/任务
正文/命令/路径/代理/凭据；提交意图仅存域隔离 HMAC。

prepared 映射 `state: unknown`，其余原终态为 `state: recorded`；recorded 表示
原结果已冻结，不表示操作成功。以下结果均捕获实际执行器的当时检查点，不从随后
读取的可变记录推导：

| action | status | publication | scheduler | code |
| --- | --- | --- | --- | --- |
| import_tasks | imported | published | applied | tasks_imported |
| import_tasks | unchanged | unchanged | not_attempted | tasks_already_present |
| import_tasks / import_reload | scheduler_pending | published | failed | scheduler_reload_failed |
| import_reload（旧记录无发布证据） | scheduler_pending | unknown | failed | scheduler_reload_failed |
| import_confirm | confirmed | published / not_published | not_attempted | published / not_published |
| import_reload | applied | published | applied | scheduler_applied |
| import_reload（旧记录无发布证据） | applied | unknown | applied | scheduler_applied |
| import_archive | archived | unknown | not_attempted | request_archived |
| task_link / refresh_task_link | synchronized | merged | not_applicable | tasks_synchronized |
| task_link / refresh_task_link | unchanged | unchanged | not_applicable | task_source_already_present |
| task_link / refresh_task_link | failed | not_merged | not_applicable | task_source_unavailable |
| task_link_confirm | confirmed | merged / not_merged | not_applicable | merged / not_merged |
| task_link_archive | archived | unknown | not_applicable | request_archived |
| 所有 | rejected | not_attempted | not_attempted | invalid_request / not_found / conflict |
| 所有 prepared | unknown | unknown | unknown | interrupted |
| 所有终态 | unknown | unknown | unknown | operation_unavailable / legacy_request_exists |

任务文件发布不等于调度器应用。import_tasks 全部已存在时没有本次新增/重载。
旧导入记录没有发布证据时，重载仍兼容执行，但 publication 保持 unknown；
scheduler 为 failed 表示调用抛错，不表示没有部分调度变更。
任务源合并只更新源缓存，不导入面板任务、不应用调度器。确认仅证明该次指纹核对，
不保证以后任务/缓存仍相同；已有 merged 确认直接 replay 时不假称新核对。
归档不撤销数据，也不修复调度器；已有 archived replay 不假称本次新归档。

实际导入/合并/重载或指纹核对已完成，但旧可变回执写入失败时，新独立回执可保留
实际检查点；兼容响应可能仍 503，APP 应以严格原回执展示，并另设明确当前查询。
发布方法抛错、无法确认是否完成时保持 unknown，不能用当前文件恰好相同补成成功。
新独立终态保存失败只保留 prepared/unknown，后续原 GET 不修复、不重执行。

## 存储与验证

沿用 receipt_io 原子替换、fsync、私有文件/目录、HMAC、路径对象检查和进程 lease。
writer 锁仅包登记和终态，不跨越旧发布/缓存/调度器锁。最多 4096 个动作及 4096
个刷新同步保护标记，条目字节上限 16 KiB；不自动过期，不覆盖损坏记录。
刷新保护标记先于动作回执写入；中断留下的标记仍保护旧同步 ID，但不是原结果。

手机仍只存 panel/installation/kind/id/time 五字段，kind 为 online_script_task，
id 为动作 request_id，不把确定性同步 ID 当作本次原结果 ID。恢复先验证安装身份，
只 GET 原动作。旧端确认缺能力时限制本组新写，不能降级为无记录的旧提交。

test_online_task_action_receipts 覆盖严格 schema/签名、不可变终态、关联/意图冲突、
容量/写盘失败、线程和进程唯一登记、只读 GET、损坏/链接拒绝及保护标记。
test_native_online_task_receipts 覆盖八入口、实际本地 HTTP 任务源、真实任务/缓存
发布、导入/调度分离、确认和归档、写盘失败、未知发布、只读查询、明确刷新新尝试、
旧成功不冒充新效果、Cookie/CSRF/安装身份及旧大 JSON。两文件纳入 Linux/Windows
Native 工作流，APP 配对、全量 M6/M7 和用户手测仍是独立门槛。
