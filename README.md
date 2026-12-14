# sync-scanner

用 `rclone` 把 NAS 上新增或改过的文件备份到一个或多个 WebDAV 网盘。SQLite 账本分开记录每个目的地已备份的文件。即使几个网盘的进度不同，日常运行也只需扫描本地文件的大小和修改时间，无需遍历远端目录树。

[![CI](https://github.com/liuqitoday/sync-scanner/actions/workflows/ci.yml/badge.svg)](https://github.com/liuqitoday/sync-scanner/actions/workflows/ci.yml)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-blue.svg)](pyproject.toml)
[![MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Incremental NAS backups to WebDAV with rclone and a shared SQLite ledger that tracks each destination independently.

[快速开始](#快速开始) · [群晖部署](docs/DEPLOYMENT.md) · [控制台指南](docs/WEB.md) · [运行与恢复](docs/OPERATIONS.md)

![备份总览示例，顶部显示抽查异常和文件路径，下方逐个网盘列出账本状态、最近备份和最近抽查](docs/images/overview.png)

*图中使用本地示例数据。115 的账本显示没有待传文件，随后抽查发现 1 项差异。点击「查看校验记录」可排查受影响的文件。*

## 快速开始

在 Linux（含群晖 DSM）或 macOS 上准备 Python 3.8+、SQLite 3.24+ 和 rclone。Python 端只用标准库。以下命令假设 `rclone` 在 `PATH` 中，项目集成测试使用 [rclone v1.76.0](https://github.com/rclone/rclone/releases/tag/v1.76.0)。

### 1. 连接一个 WebDAV 目的地

先选一个小目录试跑。若要接手 Cloud Sync 的现有备份，先暂停向同一远端目录写入的任务。

```sh
git clone https://github.com/liuqitoday/sync-scanner.git
cd sync-scanner
export PYTHONPATH="$PWD/src"
umask 077
cp config.example.json config.json
rclone config --config "$PWD/rclone.conf"
chmod 600 rclone.conf
```

在 `rclone config` 中新建 `webdav` 类型的 remote，再按实际路径编辑 `config.json`。[完整配置示例](config.example.json)

| 配置 | 首次运行要填什么 |
| --- | --- |
| `general` | 本例可将 `db`、`log_dir`、`lock` 分别设为 `state.db`、`logs`、`run.lock`，将 `rclone` 设为 `rclone`，`rclone_config` 设为 `rclone.conf`。本地相对路径以配置文件所在目录为准，账本、日志和凭据放在备份源之外。 |
| `sources` | `root` 填实际要备份的本地目录。给每个源取一个 `name`，供目的地映射引用。 |
| `destinations` | 先保留要试跑的目的地。`name` 是下文 `--dest` 使用的名称，`remote` 对应 rclone 的连接名。每条 `maps` 用 `source` 和 `remote_base` 指定一个源及其远端目录。 |
| `rotation` | 示例已启用每日轮换。将 `start_date` 设为第一个目的地的起始日期，核对 `utc_offset` 和目的地顺序。 |

### 2. 接管已有文件，预览差异

下面用示例目的地名 `115`。首次接管时，每条映射都需要至少一个本地与远端**相对路径和大小相同**的文件来验证路径。对于空网盘，先把一个已知文件按原相对路径复制到对应目录。也可用已有的群晖 Cloud Sync 索引接管。[接管与迁移](docs/DEPLOYMENT.md#4-接管和预演)

```sh
python3 -m sync_scanner doctor
python3 -m sync_scanner init
python3 -m sync_scanner adopt --dest 115 --mode remote
python3 -m sync_scanner plan --dest 115 --limit 20
```

`doctor` 检查本机环境。`adopt` 读取远端清单，将匹配项写进本地账本。`plan` 根据当前源目录和账本列出待传文件，预演期间远端保持只读。已接管且未变化的文件会跳过。

### 3. 小批上传并校验

核对 `plan` 中的目的地、文件数和路径后，再执行实际备份。下面给本次运行 256 MiB 和 15 分钟的预算，随后抽查远端，并下载最多 3 个样本比对 SHA-256。

```sh
python3 -m sync_scanner run --dest 115 --max-transfer 256M --max-duration 15m
python3 -m sync_scanner verify --dest 115 --sample 100 --download 3
```

为其余目的地分别完成接管和预演后，在 DSM「控制面板 → 任务计划」建一个每日任务，运行部署目录中的 `scripts/run-daily.sh`。启用轮换时，省略 `--dest` 即可按日选择网盘。[DSM 调度与退出码](docs/DEPLOYMENT.md#6-启用一个-dsm-每日任务)

## 备份控制台

从项目根目录运行 `./scripts/run-web.sh`，在同一台机器打开 `http://127.0.0.1:8787`。首次登录的口令保存在 `config.json.web-token`。在 NAS 上运行时，可通过 SSH 隧道或可信局域网访问。页面用于看状态和调整配置，每日备份由 DSM 任务启动。[访问与只读模式](docs/WEB.md#启动与登录)

<details>
<summary>查看目的地列表示例</summary>

每个网盘单独统计。图中 115 最近一次备份已完成，随后抽查发现 1 项差异。aliyun 还有 4 个文件待传。点网盘名称可查看重试原因、路径映射、限额和恢复核对步骤。

![目的地列表，网盘名称下方显示已保存的删除策略，右侧列出已备份、待传和重试数量](docs/images/destinations.png)

</details>

### 目的地级删除策略

**本地删除文件后，默认保留远端副本。** 打开 **设置 → 删除策略** 可以对比所有网盘。要调整某一个，点击它旁边的「修改」。从「目的地」列表点网盘名称进入详情，也可以修改。

![设置中的删除策略页，两个示例目的地分别使用保留远端和镜像删除](docs/images/deletion-policy.png)

开启「镜像删除」需要已启用异常变更保护。先查看候选数量和路径样例，再输入目的地名称确认。保存后，下次备份才会处理该目的地有成功记录、且复核时本地仍缺失的文件。候选可能包含启用策略前就已缺失的文件。[删除范围与预览](docs/WEB.md#目的地删除策略)

## 故障排查与边界

| 遇到的情况 | 从哪里查起 |
| --- | --- |
| 网页数量和本地目录对不上 | `status` 和网页读取最近的账本。用 `plan --dest 115 --limit 20` 重新扫描本地、预览该网盘的差异。 |
| 备份暂停，退出码 `5` | 用 `plan --json` 核对异常修改或缺失的路径，确认数据正常后再批准。[暂停与恢复](docs/OPERATIONS.md#异常变更暂停与恢复) |
| 本次达到预算，退出码 `8` | 剩余文件留到下次运行。若同一个大文件一直待传，检查单次预算是否放得下整个文件。[传输与预算](docs/OPERATIONS.md#传输与预算) |
| 要找回删除或覆盖的文件 | 从保留副本的目的地下载到新目录，再核对哈希。恢复旧版本内容需要另有快照或版本备份。[账本备份与恢复演练](docs/OPERATIONS.md#账本备份与恢复演练) |

日常扫描比较大小和修改时间，两者都没变的内容损坏可能漏过。若有其他程序改动了远端，使用 `verify` 抽查已备份的文件。[运行与故障排查手册](docs/OPERATIONS.md)

[变更日志](CHANGELOG.md) · [验证记录](docs/VALIDATION.md) · [参与开发](https://github.com/liuqitoday/sync-scanner/blob/main/CONTRIBUTING.md) · [安全问题反馈](SECURITY.md) · [MIT 许可](LICENSE)
