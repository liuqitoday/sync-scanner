# 可执行契约

源代码和契约测试是行为的权威来源。本页只保留测试无法替产品做出的少数
决策，并标出每条可执行规则的负责代码与测试。只有表达产品取舍时才在这
里写行为句子；实现细节应放进代码和测试。

## 仍需人工决定的事项

- 日常运行使用本地账本，不递归枚举远端目录树；`adopt` 和显式核对操作会读取远端状态。
- 账本采用保守记录。远端操作只有在收到成功证据并且上传后的本地 stat 匹配时才记为成功；远端已完成而本地提交前发生崩溃时可能需要重试。
- 本地删除默认保留远端数据。远端删除必须按目标显式启用，并通过确认和变更保护门槛。
- 变更保护比较元数据和阈值，无法提供内容历史，也无法发现大小和 mtime 都相同的损坏。
- 部署目标是 Python 3.8+ 标准库代码、SQLite 和固定版本的 rclone 集成。新增运行时依赖需要产品决策和打包测试。
- 发布压缩包不得包含凭据、私有部署记录、数据库、日志或其他运行时状态。

## 机器负责的规则

| 规则 | 负责代码 | 契约测试 |
| --- | --- | --- |
| 配置默认值和校验 | `src/sync_scanner/config.py` | `tests/test_config_scanner.py` |
| 路径安全和文件系统扫描 | `paths.py`、`scanner.py` | `tests/test_foundations.py`、`tests/test_config_scanner.py` |
| 账本结构、迁移和成功证据 | `schema.py`、`db.py` | `tests/test_manifest.py`、`tests/test_endpoint_migration.py` |
| 分层、导入方向、SQL 和 DDL 归属 | 包内模块 | `tests/test_architecture.py` |
| 计划、接管、传输、删除、重试和保护流程 | workflow 模块 | `tests/test_workflows.py`、`tests/test_deletion.py`、`tests/test_retry.py`、`tests/test_rotation_guard.py` |
| CLI 命令和退出码 | `cli.py` | `tests/test_cli.py` |
| HTTP 行为和可编辑配置面 | `web.py`、`web_data.py` | `tests/test_web.py`、`tests/test_web_contracts.py` |
| 静态资源和可访问性 token | `web_static/` | `tests/test_web_contracts.py` |
| 发布内容和仓库卫生 | `scripts/build-release.py` | `tests/test_release_contract.py`、`tests/test_repo_contracts.py` |

## 必跑检查

改动行为前运行标准库测试套件：

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -q
python3 -m compileall -q src tests scripts
sh -n scripts/*.sh
python3 scripts/build-release.py --output "$TMPDIR/sync-scanner-dist"
```

如果某条规则无法由上表的负责代码检查，先添加针对性的测试或 lint，再
增加说明文字。使用 `python3 scripts/context_audit.py` 重新生成声明库存，
使用 `evals/context_ablation/` 运行盲化上下文实验。
