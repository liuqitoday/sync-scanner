# 变更日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本。

## [Unreleased]

## [0.5.2] - 2026-12-03

### 新增

- 运行详情展示完整目的地计数：计划、计划字节、上传、失败、延后、剩余、待传、本地缺失、删除/删除失败/删除延后/删除跳过、重试文件/批次/等待/停止、超限/大文件等。
- 运行详情新增按源明细、错误明细、重试明细、扫描明细，以及顶部扫描/新增/变化/本地缺失/恢复/总上传/错误数汇总。
- 文件事件改为汇总最近最多 12 个批次日志（每个末尾 64 KiB、最多 80 条），同时显示上传成功、删除成功和错误事件；历史列表显示上传、失败、删除数量。

## [0.5.1] - 2026-12-03

### 新增

- 状态页新增“待删远端”和“已删除”列，顶部待传卡片显示待删远端数量；运行详情显示删除数量。
- 配置页的路径映射与“当前生效配置”只读显示每个目的地的 `missing_policy` 和 `confirm_delete`。修改策略仍需在 NAS 编辑 `config.json`。
- `status --json` 增加 `deletable` 字段。

## [0.5.0] - 2026-12-03

### 新增

- destination 级 `missing_policy=delete`：本地删除后同步删除该目的地的远端副本，其他目的地继续保留。115 可保持默认 `keep` 作为全量副本，阿里云盘和百度网盘可设为 `delete` 镜像本地删除。
- `confirm_delete=true` 和 `change_guard.enabled=true` 是启用删除的硬性前置条件；异常缺失、挂载错误和大规模删除在接触远端前被阻断。
- plan 新增 `deletable` 和 `DELETE` 样例路径；run 摘要新增 `deleted`、`delete_failed`、`delete_deferred`、`delete_skipped`；status/页面新增 `deleted` 统计。
- 删除使用 `rclone delete --files-from-raw --no-traverse`，只处理账本中有成功上传/接管证据且当前扫描确认缺失的文件，不递归枚举远端。失败文件保持 `missing` 并在下次 run 自动重试；同版本文件重新出现时重新上传。

### 变更

- 本地删除的默认行为保持不变（`keep`）；全局 `missing_policy=delete` 和 `archive` 继续拒绝，删除只能按 destination 显式开启。

### 工程

- 新增 `deletion` 工作流模块，由 `transfer` 在 run 中调用；`planning` 复用同一候选规则生成只读预览。更新架构依赖矩阵和模块地图。

## [0.4.8] - 2026-12-01

### 修复

- 目的地冷却期间的 `retry_waiting` 统计：只有已有失败记录的文件才计为等待重试，普通 pending 文件保持 `ready`。此前一个文件失败导致目的地进入 1 分钟冷却时，运行摘要会把整个待传队列都标成 `retry_waiting`（NAS 实测 24,999 个），与 `status` 的即时结果不一致。目的地 gate 仍通过 `retry_destination` 单独报告。
- 状态页面在目的地冷却到期时，即使账本未变化也会按 `next_retry_at` 刷新，避免页面继续显示旧的 waiting 状态。
- 修正按文件处理 HTTP 500 的测试使用系统时钟和字符串故障（导致本地测试随机器 uptime 偶发失败）；新增“目的地冷却不误标普通待传文件”的回归测试。

## [0.4.7] - 2026-11-30

### 新增

- 状态页面配置页增加“实际生效配置”：按目的地合并 `bwlimit`、`max_transfer`、`max_duration`、`timeout`、`contimeout`，醒目标出被目的地覆盖的项，避免只改全局值却没有生效。
- 页面支持编辑全局 `general.timeout`，并在路径映射中显示目的地级超时覆盖。

### 变更

- 页面配置字段明确标注“全局默认”及覆盖优先级，降低全局值和目的地值并存的误操作风险。

## [0.4.6] - 2026-11-27

### 新增

- 状态页面配置页展示 `general.blacklist`：只读列出精确路径和条数，并说明这些文件不会进入自动上传队列，避免黑名单文件在页面上“消失”。

## [0.4.5] - 2026-11-27

### 新增

- `general.blacklist`：按精确的源相对路径跳过单个文件；plan/run/status 和重试摘要统一过滤，不改变 source 指纹，不会触发重新 parity/adopt。
- destination 级 `timeout` / `contimeout`：慢速 WebDAV 目的地可以单独放宽超时，不会拖慢其他目的地。

### 修复

- HTTP 500 和响应头超时按文件级故障处理：同一批中其他文件成功时，不再因为一个大的 OpenList/115 文件在提交阶段失败而把整个目的地标记为失败；只有整批没有任何成功文件时才升级为目的地故障。
- 部署配置恢复 `timeout=5m`；115 可单独设置 `10m`，避免 300–400MB 文件在 OpenList 转存阶段被 2m 误判超时。

## [0.4.4] - 2026-11-26

### 新增

- `general.upload_order`：默认 `path` 保持原有按相对路径排序；设为 `size_desc` 时按文件大小降序、路径升序稳定分页，优先处理大文件，避免少量大文件被大量小文件长期压在队尾。

## [0.4.3] - 2026-11-24

### 修复

- 状态页面的账本统计在十万级文件的账本上超时，一直显示“账本统计暂不可读：interrupted”。`status` 的已备份/待传/失败计数改为在 SQLite 中聚合，只对待传文件逐行计算重试状态；同一份 45 万条上传记录的账本上实测 5.05 秒降到 2.33 秒（Synology DS920+），低于页面 5 秒的查询预算。CLI `status` / `verify` 同样受益。

## [0.4.2] - 2026-11-24

### 新增

- `scripts/migrate-endpoint-fingerprint.py` 与 `sync_scanner.endpoint_migration`：把旧版指纹一次性迁移到当前算法，默认严格只读预演；`--apply` 必须提供**升级前保存的 rclone.conf** 作为端点身份证明。
- 迁移在单事务内改写 `source_dest`/`upload`/`batch`/`retry_file`/`retry_destination` 的指纹，逐表校验其余字段与行数不变，写入前用 SQLite backup API 生成私有一致备份。

### 变更

- `sync_config` 在任何 DML 之前检查全部映射：映射仍是旧版指纹时，普通写命令先拒绝并提示迁移，保留原审批与上传记录；只有 `adopt --mode remote` 可以重绑所选目的地。

## [0.4.1] - 2026-11-24

### 修复

- 账号切换后仍复用旧成功记录；同 URL 换 WebDAV `user` 时映射身份失效（`user` 纳入指纹，密码不纳入）。
- 重新接管时忽略远端已缺失或尺寸变化的文件。
- 重试后扫描失败仍报告成功。
- 日志写入失败的收尾：保留上传计数并完成账本，锁正确释放。
- 校验 Cloud Sync 索引与会话作用域；减少接管与重试统计的内存占用；修复 WAL 崩溃后的状态缓存失效。
- 页面慢请求的处理上限，避免保存期间丢失修改。

## [0.4.0] - 2026-11-23

### 新增

- 可选状态页面（`web`）：每日轮换、各目的地统计、当前传输阶段与速率、最近 50 次运行记录，以及常用配置的编辑。仅用 Python 标准库和原生页面，零外部依赖，不扫描源目录、不查询网盘。

## [0.3.0] - 2026-11-23

### 新增

- 持久指数退避、失败次数上限、目的地冷却、显式 `retry-reset`。
- 本地部署预检 `doctor`：Python 能力、SQLite 版本、rclone 可执行性、凭据权限、源目录可读。
- schema 3：`retry_file` / `retry_destination`。

## [0.2.0]

### 新增

- 每日目的地轮换：按固定起始日期与时区每天只运行一个目的地，同日重试和重启不改变选择。
- 异常变更保护：原有文件修改/消失超过阈值时在上传前暂停，跨天、跨目的地持久保持，需人工 `approve-changes` 解除。
- schema 2：`guard_baseline` / `guard_file` / `guard_hold`。

## [0.1.0]

### 新增

- 首版：本地 SQLite 账本、`init` / `scan` / `plan` / `run` / `verify`。
- 只读接管：`adopt --mode remote|assume|cloud-sync`，不重传云端已有文件。
- rclone `copy --files-from-raw --no-traverse --ignore-times`，全局流量与时长预算（HARD 截止），串行目的地，系统文件锁。

