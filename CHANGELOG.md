# 变更日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本。

## [Unreleased]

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

