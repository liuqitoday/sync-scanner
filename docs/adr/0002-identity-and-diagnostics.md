# ADR-0002：身份与诊断从存储/重试层提取

- 状态：接受
- 日期：2026-11-30
- 关联：ADR-0001

## 背景

`db.py` 同时拥有 SQLite schema、连接和 rclone 端点解析/指纹；`retry.py` 为计算目的地重试身份而从 `db.py` 导入指纹。`rclone.py` 又从 `retry.py` 导入错误分类，导致传输适配器间接依赖重试和存储。端点字段列表在 `db.py`、`endpoint_migration.py` 和 `rclone.validate()` 中各自维护。

## 决策

- 新建 `identity.py`，唯一拥有 rclone.conf 的 non-secret 字段解析、mapping fingerprint、destination identity 和 legacy/current 算法。
- `db.Manifest` 只导入 `fingerprint`/`read_remotes` 使用；schema 与查询不再定义身份规则。
- 新建 `diagnostics.py`，唯一拥有 `classify_error()`；`rclone`、`retry`（不再需要）、`service`、`web_data` 从该模块导入。
- `retry.RetryState` 只依赖 `identity.destination_identity_for_config`，不再导入 `db`。
- 所有调用方迁移后删除 `db._endpoint_definitions`、`db.fingerprint` 的实现和 `retry.classify_error`。

## 兼容性

指纹 identity 字典、JSON 排序、字段集合和 legacy 分支逐字保留；测试中的 exact hash 与 endpoint migration 的审批/成功证据不变。`db.py` 仍可导出 `fingerprint` 名称供现有脚本导入，但实现与权威定义只在 `identity.py`。

## 验证

- `test_manifest.py::test_fingerprint_legacy_and_supplied_endpoints_preserve_the_original_algorithms`
- `test_endpoint_migration.py` 全部迁移测试
- 全量 unittest：261 项（244 通过，14 跳过）。
