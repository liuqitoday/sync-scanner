# 架构治理地图

状态：基线 `0.4.7`，治理进行中。本文是模块边界、依赖方向、状态所有权和架构偏离的权威地图；变更架构时先更新本文，再改代码。

## 目标

这是一个每日运行一次的本地账本备份工具。架构不追求通用框架，追求：

- 每个业务概念只有一个权威实现和一个权威数据源。
- 模块通过稳定、窄接口暴露能力，内部实现可替换。
- 修改一个业务概念时只改一个逻辑位置。
- 删除被替代的实现，不保留无调用方的兼容层。
- 关键规则由测试或静态检查强制执行。

## 运行时分层

依赖只允许向下，禁止反向导入：

```text
                    cli / __main__
                         |
                      service                 （用例编排）
          /       /       |       \       \
   planning  adoption   transfer  verification  maintenance
          \       \       |       /       /
             domain services
        config / db / rclone / retry / change_guard / rotation / scanner
                         |
              errors / paths / limits / identity / diagnostics

web -> web_data -> status（只读读模型）-> db / change_guard / retry
```

`errors`、`paths`、`limits`、`identity`、`diagnostics` 是叶子模块，不得导入同包其他模块。`service` 只能作为编排层，不得成为第二套存储或传输实现。`transfer` 在 run 中调用 `deletion`；删除不暴露独立 CLI 命令，也不改变 `service` 门面。

## 模块职责与状态所有权

| 模块 | 权威职责 | 状态所有权 | 当前备注 |
| --- | --- | --- | --- |
| `errors.py` | 异常类型与退出码 | 无 | 稳定 |
| `config.py` | 默认值、JSON 解码、结构校验、路径规范化 | 无（不可变输入） | 配置的唯一权威 |
| `scanner.py` | 目录描述符锚定的本地元数据扫描、路径安全打开 | 无 | 文件系统边界 |
| `schema.py` | 持久表 DDL 与表注册表 | schema 字符串 | `db` 负责连接/迁移；adoption 只允许临时 inventory DDL |
| `fsutil.py` | 文件身份等小型文件系统谓词 | 无 | 仅无状态 helper |
| `domain.py` | 无副作用共享谓词 | 无 | selected_sources / unchanged |
| `db.py` | SQLite schema、Manifest 连接、账本查询与事务 | 全部账本表 | service/web 无直接 SQL；adoption/transfer 事务 SQL 为 A-14 |
| `paths.py` | 相对路径/远端路径安全谓词 | 无 | 配置、扫描、传输共用 |
| `limits.py` | 目的地覆盖键与实际生效值 | 无 | 页面与 rclone 共用 |
| `identity.py` | rclone 端点解析、映射指纹 | 无 | 从 `db.py`/`retry.py` 提取 |
| `diagnostics.py` | rclone 错误分类 | 无 | 从 `retry.py` 提取 |
| `rclone.py` | rclone 子进程参数、日志/JSON 解析、单次 copy/list/stat/download | 子进程 | 传输边界；不拥有重试状态 |
| `cloudsync.py` | 只读复制/解析 Cloud Sync 私有索引 | 临时私有副本 | 不写源索引 |
| `runtime.py` | 运行锁、原子写入、运行目录/活动摘要 | 锁文件与运行目录 | 进程生命周期 |
| `endpoint_migration.py` | 旧端点指纹一次性迁移工具 | 账本迁移事务 | 冻结；不新增功能 |
| `preflight.py` | 本地部署预检 | 无 | 不访问远端 |
| `retry.py` | 持久重试策略、退避计算、目的地冷却 | `retry_file` / `retry_destination` 经 db 访问 | 重试状态唯一权威 |
| `change_guard.py` | 异常变更基准、暂停、批准令牌 | `guard_*` 经 db 访问 | 保护状态唯一权威 |
| `rotation.py` | 日历轮换选择与日界 | 无 | 只读配置 |
| `service.py` | 命令级用例门面：plan/parity/adopt/run/verify/status | 无（组装依赖） | 约 70 行；实现委托给工作流模块，工作流只接收该门面 |
| `planning.py` | 只读 plan 与重试摘要 | 无 | 见 `service.plan` |
| `deletion.py` | `missing_policy=delete` 目的地的受控远端删除 | `upload.status=deleted` 经 db 访问 | 只处理有成功证据且当前扫描确认缺失的文件；不枚举远端 |
| `maintenance.py` | 扫描、批准、重试重置等维护用例 | 无 | 从 CLI 移出 |
| `run_budget.py` | 全局/目的地字节与时长预算 | 无 | 纯对象，无 I/O |
| `adoption.py` | parity、remote/assume/cloud-sync 接管 | 临时 inventory 表 | 接管事务集中 |
| `transfer.py` | recover、批次写入、run 执行 | 工作流临时状态 | 高风险核心；预算算术已移至 `run_budget.py` |
| `verification.py` | 抽样远程校验与下载哈希 | 临时下载文件 | 不含远端写入 |
| `status.py` | 只读状态投影 | 无 | CLI 与页面共用 |
| `web_data.py` | 页面只读快照、缓存、配置查看/保存 | 进程内缓存 | 只读；使用 `status.read_status`，不导入 Service |
| `web.py` | 单进程 HTTP、认证、会话、路由、安全头 | 会话表 | 不拥有业务状态 |
| `cli.py` | 参数解析、命令分发、锁与生命周期、退出码 | 进程 | 组合根；不得包含业务算法 |

## 权威数据与规则

- 配置默认值和校验：`config.DEFAULT_*` 与 `validate_config()`。
- 目的地覆盖键及实际生效值：`limits.py`；`config` 只负责校验，`rclone` 只消费解析后的值。
- 源相对路径安全规则：`paths.py`；扫描、传输、配置黑名单不得各写一份。
- SQLite 表结构：`db.py`；其他模块不得创建表或执行 DDL（Cloud Sync 私有副本除外）。
- 来源/目的地映射指纹：`identity.py`；`Manifest` 只存储，不定义算法。
- 上传成功证据：`upload` 表；只有确认 `Copied` 且上传后本地元数据未变才写 `ok`。
- 变化检测基准：`guard_baseline` / `guard_file`；普通 `scan` 不能更新基准。
- 重试状态：`retry_file` / `retry_destination`；成功、预算截止、本地变化分别有明确清除/保留规则。
- 页面配置可编辑字段：当前由后端 `web_data.EDITABLE` 与前端 `fields` 双清单维持，`test_web_contracts` 强制一致；服务端 schema 为 A-08/P-01。

## 当前架构偏离（基线）

| ID | 偏离 | 影响 | 处理 |
| --- | --- | --- | --- |
| A-01 | `rclone.py` 与 `web_data.py` 各自计算目的地有效值 | 页面与真实传输可能漂移 | 已处理：`limits.py` |
| A-02 | `scanner.py`、`rclone.py`、`service.py` 各有一份相对路径校验 | 规则易漂移 | 已处理：`paths.py` |
| A-03 | `db.py` 既定义 schema，又定义端点解析和指纹；`retry.py` 从 db 导入指纹 | 存储与身份耦合 | 已处理：`identity.py` / `schema.py` |
| A-04 | `rclone.py` 从 `retry.py` 导入错误分类 | 传输依赖重试策略 | 已处理：`diagnostics.py` |
| A-05 | `service.py` 773 行，plan/adopt/run/verify/status 混在一起 | 改动局部性差 | 已拆为 workflow 模块（ADR-0003） |
| A-06 | `web_data.py` 重复配置解码、有效值和部分 SQL/状态逻辑 | 页面与 CLI 漂移 | 已处理：`decode_config`、`limits`、Manifest 查询；adoption/transfer 事务 SQL 另列 A-14 |
| A-07 | `style.css` 存在两套主题层（旧样式 + Archive 覆盖） | 设计系统不唯一 | 已处理（ADR-0004/0005） |
| A-08 | `app.js` 字段清单与后端 `EDITABLE` 平行维护 | 配置项漂移 | 待产品确认 P-01；当前有契约测试守门 |

## 治理循环

1. 扫描：读取模块、调用方、测试和文档，更新本文件。
2. 分析：记录真实调用方、依赖方向、状态所有权和删除测试结果。
3. 选择：优先选择总复杂度最低、可独立验证的方案；产品/破坏性决策进入待确认。
4. 基线：先跑现有测试，必要时补行为测试。
5. 迁移：完成一批调用方迁移，删除旧实现，不保留新旧并存。
6. 复审：独立 review + 测试 + 架构检查。
7. 防回归：把规则写成测试或 CI 检查。
8. 记录：更新 [进度](PROGRESS.md)、[任务池](TASKS.md) 和 ADR。

相关文档：[任务池](TASKS.md)、[治理进度](PROGRESS.md)、[ADR](../adr/)。
