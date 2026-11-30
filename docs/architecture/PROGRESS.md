# 架构治理进度

## 基线（0.4.7）

- 基线提交：`ef9070c`（已推送到 `origin/main`）。
- 工作树：独立 Git worktree，分支 `refactor/architecture-governance`。
- 基线测试：`PYTHONPATH=src python3 -m unittest discover -s tests -q`，257 项，243 通过，14 项真实 rclone 集成测试按环境跳过。
- 关键约束：Python 3.8+ 标准库、SQLite、rclone；生产 `max_transfer=2G` / `bwlimit=20M` 是用户显式设置，架构治理不得改变其语义。
- 初始架构地图见 [README.md](README.md)，任务池见 [TASKS.md](TASKS.md)。

## 批次日志

| 日期 | 批次 | 提交 | 结果 | 测试 |
| --- | --- | --- | --- | --- |
| 2026-11-30 | 基线地图与治理文档 | 87a769a | 建立模块/状态/偏离地图和任务池 | 基线 257 项：243 通过，14 跳过 |
| 2026-11-30 | 叶子基础模块：paths/limits/diagnostics + identity 解耦 | 5d1ca29 | 删除重复路径校验、错误分类和端点解析；统一 rclone 参数构造 | 261 项：247 通过，14 跳过 |
| 2026-11-30 | Manifest 查询边界：missing/status/retry rows | 9468ac4 | 删除 service 内状态统计 SQL 和重复缺失谓词；CLI 不再读取 batch 表 | 261 项：247 通过，14 跳过 |
| 2026-11-30 | 配置分节校验、DDL 与文件身份归位 | be8b56c | `validate_config` 拆分为四个有序校验器；schema/文件身份单一来源 | 261 项：247 通过，14 跳过 |
| 2026-11-30 | 统一重试摘要计算 | 734d624 | plan/status 共用 `RetryState.report`，删除两处重复状态映射 | 261 项：247 通过，14 跳过 |
| 2026-11-30 | Service 拆为工作流门面 | 92e6bd4 | service 773→约 75 行；新增 planning/adoption/transfer/verification/status/domain | 261 项：247 通过，14 跳过 |
| 2026-11-30 | 上传预算算术独立 | f76fe68 | `RunBudget` 纯对象承担全局/目的地字节与时长上限；新增 2 项边界测试 | 263 项：249 通过，14 跳过 |
| 2026-11-30 | 维护命令回到 service 层 | 47709e2 | CLI 不再直接执行 scan/retry-reset 的账本流程 | 263 项：249 通过，14 跳过 |
| 2026-11-30 | 架构/页面/发布契约与 UI 漂移修复 | 9926d17 | AST 依赖矩阵、静态资源/API/设置契约、发布 allowlist；保存后刷新有效配置、修正 ready 统计和刷新周期 | 279 项：265 通过，14 跳过 |
| 2026-11-30 | 运行产物与门禁细节收口 | 5a9c55f | run/log 名称、gate 指纹复用、guard status 查询归一 | 279 项：265 通过，14 跳过 |
| 2026-11-30 | CSS 单一 token 层与主题合并 | a4620e8 | 合并两套主题和重复媒体块；截图逐字节一致 | 280 项：266 通过，14 跳过 |
| 2026-11-30 | 状态色与焦点对比度 token | 10ce5bc | WCAG AA 小字号/焦点阈值；布局不变 | 281 项：267 通过，14 跳过 |
| 2026-11-30 | CI 契约作业、发布/验证文档一致性 | 9a9f973 | 独立 CI 契约作业；部署/验证/README 版本与架构入口更新 | 281 项：267 通过，14 跳过 |
| 2026-11-30 | 架构状态与无 SQL 检查收口 | e521b50 | service/web 无 SQL 断言；架构任务状态与验证记录准确化 | 282 项：268 通过，14 跳过 |
| 2026-11-30 | 页面状态读模型脱离 Service | f3add04 | `status.read_status(config, db, destinations)` 直接供 Dashboard 使用 | 282 项：268 通过，14 跳过 |
| 2026-11-30 | 独立复审修复：黑名单/采样/预算/DDL 契约 | f1f6e78 | 黑名单单一来源、采样回到 Manifest、RunBudget 使用 limits、DDL/SQL/文档契约收紧 | 284 项：270 通过，14 跳过 |
| 2026-11-30 | 复审回归：时钟、兼容签名、指纹入口 | 本提交 | status 使用注入 clock；plan observe 兼容；Rclone/配置默认值；指纹统一从 identity 导入 | 285 项：271 通过，14 跳过 |

| 2026-11-30 | 独立代码复审与收口 | 894cd64 | 初审无阻塞；复审确认 status 时钟、observe 兼容、RunBudget/limits、非有限 JSON、identity 导入和 DDL 契约 | 285 项：271 通过，14 跳过 |

| 2026-11-30 | 合并 `main` 并发布到 NAS | 496e6b3 | fast-forward 合并、origin/main 推送；NAS 新旧源码 hash 一致，web/doctor/status/plan 通过 | 285 项：271 通过，14 跳过 |

> 每个批次完成后更新本表，并记录测试命令、结果和独立复审结论。不要只记录“已重构”。
