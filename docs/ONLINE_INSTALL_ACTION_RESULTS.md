# 在线脚本安装原操作结果 v1 实施契约

develop 已接入安装七条执行器、原结果 API 与检查点回归。本机定向验证及
Linux/Windows 工作流结果须逐项记录；APP 原生接入及配对验收单独进行。

## 接口与身份

`GET /api/online-scripts/install-action-capabilities` 返回严格六字段能力：
version=1、original_results=true、actions 为下表七种动作、max_records=4096、
max_record_bytes=16384、automatic_expiry=false。

`GET /api/online-scripts/install-action-requests/<request_id>` 只读独立签名回执。
两个 GET 均沿用认证和 installation 检查、拒绝查询参数、返回 no-store；不存在
404，签名/schema/文件身份无法确认 503。GET 不取得 writer 锁、不读取或整理
当前安装/历史/日志/缓存/任务文件，不下载、停止、确认、修复或重载。

写请求均为 POST，无查询参数的 JSON 对象，带正确 X-FLS-Installation 和既有
session/CSRF；重复 JSON 字段、额外/缺失字段或超过 16 KiB 在登记前拒绝。
所有动作 ID、路径安装 ID 及子安装 ID 均为 32 位小写十六进制。

| action | 路径（省略 /api/online-scripts） | 完整 JSON 字段 |
| --- | --- | --- |
| install | /install/&lt;script&gt; | request_id, record_result: true, proxy_id, import_task, enable_task, force, task_indexes |
| install_stop | /install-stop/&lt;install&gt; | request_id, record_result: true |
| install_retry | /install-retry/&lt;install&gt; | request_id, record_result: true, proxy_id, force |
| install_start_retry | /install-start-retry/&lt;install&gt; | request_id, record_result: true |
| install_task_confirm | /install-task-confirm/&lt;install&gt; | request_id, record_result: true |
| install_task_retry | /install-task-retry/&lt;install&gt; | request_id, record_result: true |
| install_reload | /install-reload/&lt;install&gt; | request_id, record_result: true |

proxy_id 为最多 200 字符的字符串，并继续由原执行器检查代理白名单。四个 flag
必须为 JSON 布尔值。task_indexes 为去重的正整数 ASCII 字符串数组，最多 4096
项；import_task=false 时必须为空且 enable_task=false，否则必须非空。不使用
select_mode=all，APP 应提交用户确认的确切选择。覆盖确认以新动作 ID、原选择和
force=true 提交；不修改或重放先前被拒绝的动作。

初次 install 的 request_id 同时是 install_id；其他动作 request_id 必须与路径
install_id 不同。install_retry 的 child_install_id 由服务端创建且与两者不同，
不能把子安装 ID 当手机动作 ID。start_retry 仍沿路径原安装启动，不创建子安装。
七条复用既有执行器、目录/进程租约、认领、任务/发布锁、原安装选项和产物校验。

副作用前先保存 prepared。相同动作 ID、意图、路径和选择只返回原回执，不再
认领或读取业务现场；冲突返回 409。APP 已尝试动作只 GET。旧初次安装不能复用
已有独立动作 ID 恢复启动；明确 start_retry 使用新的动作 ID。签名输入只存域
隔离 HMAC，不保存脚本/代理/路径/命令/任务/日志/凭据。

## 十一字段回执

request_id、kind="online_script_install"、action、state、status、install_id、
child_install_id、stop、publication、scheduler、code，严格固定十一字段。
prepared 映射 state=unknown；完成冻结为 recorded，不表示安装成功。
child_install_id 仅 retry 的受理/既有关联结果可为非空；其他结果为 null。

| action | status | stop | publication | scheduler | code |
| --- | --- | --- | --- | --- | --- |
| install | accepted | not_applicable | unknown | unknown | install_accepted |
| install_retry | accepted | not_applicable | unknown | unknown | retry_accepted |
| install_retry（旧关联） | unchanged | not_applicable | unknown | unknown | retry_already_exists |
| install_start_retry | accepted | not_applicable | unknown | unknown | start_retry_accepted |
| install_stop | requested | persisted | not_applicable | not_applicable | stop_requested |
| install_stop（已有停止请求） | unchanged | already_requested | not_applicable | not_applicable | stop_already_requested |
| install_task_confirm | confirmed | not_applicable | published / not_published | not_attempted | published / not_published |
| install_task_retry | imported | not_applicable | published | applied | tasks_imported |
| install_task_retry | unchanged | not_applicable | unchanged | not_attempted | tasks_already_present |
| install_task_retry | scheduler_pending | not_applicable | published | failed | scheduler_reload_failed |
| install_task_retry（写后中断） | unknown | not_applicable | published | unknown | operation_unavailable |
| install_reload | applied | not_applicable | published / unknown | applied | scheduler_applied |
| install_reload | scheduler_pending | not_applicable | published / unknown | failed | scheduler_reload_failed |
| 所有 | rejected | not_attempted | not_attempted | not_attempted | invalid_request / not_found / conflict / overwrite_confirmation_required |
| 所有 prepared | unknown | unknown | unknown | unknown | interrupted |
| 所有终态 | unknown | unknown | unknown | unknown | operation_unavailable / legacy_request_exists |

受理只在启动 helper 真实接受工作时采集，不能根据旧 replay 或后来的当前状态
推断。停止持久化在发信号前采集，不代表进程树退出；信号/日志后来失败仍保留
停止已保存检查点及 HTTP 错误。重复停止快捷分支不宣称新增持久化。

任务重试在实际文件写入及实际调度调用处采集，before_publish 不是已写入证据。
无新增不重载；写/重载后日志失败保留实际检查点。确认只冻结当时指纹核对结果，
旧确认 replay 不冒称新核对。调度重载旧安装缺发布证据时 publication=unknown；
早于调用的失败不算执行失败，调用抛错可能有部分变更。

独立终态保存失败保留 prepared/unknown，不在 GET 中修复。当前状态和下载进度
只在用户明确打开当前安装后经已有 API 读取，不能回填原动作。独立存储沿用
receipt_io、私有文件/目录、HMAC、原子替换/fsync 和进程 lease，最多 4096 条、
每条 16 KiB，不自动过期、不覆盖坏回执；writer 锁只包登记/冻结。

手机五字段索引 kind=online_script_install，id 为动作 ID。严格能力缺失零 POST，
不降级无记录写。后端 Linux/Windows 和三实际打包、APP 严格解析/生命周期/
真实 HTTP 重建点击/截图/APK 都须通过；全量 M6/M7 和用户手测保持独立。
