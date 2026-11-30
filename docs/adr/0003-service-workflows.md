# ADR-0003：Service 拆为用例工作流与窄门面

- 状态：接受
- 日期：2026-11-30
- 关联：ADR-0001

## 背景

`service.Service` 曾在一个 773 行文件中同时实现 plan、parity、adopt、run、verify、status、recovery 和批次写入。任何一个预算、重试或页面计数变更都需要在同一个大文件中定位，且测试通过私有 `_begin_batch` 访问内部实现。服务还直接持有大量跨表 SQL，职责边界不清晰。

## 决策

- 保留 `Service` 作为稳定的命令门面，公开方法仍为 `plan`、`parity`、`adopt`、`run`、`verify`、`status`、`recover`、`approve_changes`、`missing_count`。
- 将只读计划放在 `planning.py`，接管/映射校验放在 `adoption.py`，上传/恢复/批次放在 `transfer.py`，抽样校验放在 `verification.py`，状态读模型放在 `status.py`。`domain.py` 只放无副作用的共享谓词。
- 工作流模块接收 `Service` 门面作为唯一上下文（config、db、transport、artifacts、retry、change_guard 均在其上），不导入 `Service`，避免循环依赖。Service 是刻意保留的 facade；若未来工作流需要独立复用，再把上下文收窄为显式依赖。
- 删除测试对私有 `Service._begin_batch` 的依赖；测试改用 `transfer.begin_batch`，公开门面不再保留转发方法。

## 后果

- `service.py` 从 773 行降到约 75 行；修改单个命令的局部性显著提高。
- CLI、Dashboard 和现有 `Service(...)` 测试构造方式不变。
- `transfer.run` 仍是高风险执行核心；下一批再用纯 `RunBudget` 与批次选择辅助缩小它，不把重构和重试语义改动混在一起。

## 验证

- 全量 unittest：261 项，247 通过，14 项真实 rclone 集成测试按环境跳过。
- `test_cli`、`test_workflows`、`test_retry`、`test_rotation_guard`、`test_web`、`test_cloudsync` 全部通过。
