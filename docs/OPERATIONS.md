# 运行与恢复

在部署目录执行下文命令，并先设置 `export PYTHONPATH="$PWD/src"`。CLI 默认读取当前目录的 `config.json`。示例中的 `115` 是目的地名称，换成实际配置的 `destinations[].name` 即可。

## 传输与预算

| 配置 | 如何使用 |
| --- | --- |
| `general.bwlimit` / `tpslimit` | 默认上传限速 `2M`、每秒 `0.5` 个请求。`transfers` 固定为 1，`checkers` 默认 2。 |
| `max_transfer` / `max_duration` | 默认每次运行 `20G` / `4h`。一次运行选中的目的地共享总预算。每个目的地还可单独收紧字节和时长限额，或设置自己的 `bwlimit`、`timeout`、`contimeout`。 |
| `upload_order` / `batch_size` | 默认按相对路径排序，每批至多 100 个文件。`size_desc` 优先选择大文件。`max_file_size` 默认不限。 |
| `retries` / `low_level_retries` | rclone 整批重试固定为 1。底层重试默认 5，示例配成 1，由应用按未成功文件安排退避。 |
| `timeout` / `contimeout` | 分别为 I/O 空闲和建立连接的超时，默认 `5m` / `30s`。 |
| `log_keep` | 默认保留最近 30 次运行的日志。网页运行记录的可见范围还受此值约束。 |

大小后缀按 1024 进制解析。每次启动 `run` 都有新的预算。计划器只选择剩余额度放得下的完整文件，rclone 传输中也执行 HARD 截止。若一个文件大于每次预算，它会一直待传。摘要的 `bytes` 是 rclone `stats.bytes` 的保守计数，可能包括失败、重试和缓冲读量。衡量实际网络流量应查看网卡统计。

## 文件范围与删除

- `sources[].include` 和 `exclude` 接受 glob。无 `/` 的规则匹配任意层级名称，带 `/` 的规则匹配相对路径，`**` 可跨目录，结尾的 `/` 表示目录。默认剪枝 `@eaDir`、`#recycle`、`@tmp`、`@synoconfd` 和 `.stfolder`。普通文件支持中文、空格、引号和零字节。符号链接会跳过，含回车或换行的名称会报错。
- 临时跳过一个文件，可在「设置 → 文件规则」维护 `general.blacklist`。这里按各源中的**完整相对文件路径**匹配，同时排除上传和镜像删除。变更这份名单会保留接管记录，修改源目录或 `include` / `exclude` 后则需重新核对映射并接管。
- 默认 `keep` 在本地文件消失时保留远端副本。目的地显式设置 `missing_policy=delete`、`confirm_delete=true` 并启用异常变更保护后，`run` 先处理上传，再复核待删路径。历史上已缺失且有成功记录的文件也可能被删除。接管时发现的 `remote_only` 文件及空目录会保留。同一远端目录应只交给一个写入程序，删除按账本路径执行。[配置与预演示例](DEPLOYMENT.md#启用目的地级镜像删除)
- 在启用镜像删除的目的地运行 `plan --dest 115 --limit 20`，查看 `deletable` 数量和 `DELETE` 路径样例。删除占用时长预算，上传字节上限不会限制删除数量。切回「保留远端」只影响后续运行。

## 每日轮换与接管

启用 `rotation` 后，按 `utc_offset` 的固定 UTC 时差计算今天的日期。`start_date` 这天选第一个目的地，之后按相隔天数依次轮换。当天重试仍选同一网盘，漏跑的日期直接跳过。默认顺序来自 `destinations`，也可在 `rotation.destinations` 明确列出全部目的地。默认 `plan`、`run` 及 `run --dry-run` 采用轮换，`--dest NAME` 可指定目标。`adopt`、`parity`、`verify` 默认检查全部目的地。旧配置省略 `rotation`、`change_guard` 或 `retry` 时，对应功能默认关闭。[配置示例](../config.example.json)

| 接管方式 | 何时使用 |
| --- | --- |
| `adopt --mode remote` | 对已有远端目录列清单，用相对路径和大小匹配。`matched` 登记为已备份，`local_only` 和 `size_mismatch` 留待上传，`remote_only` 只记录。重新接管会按新清单更新该目的地。 |
| `adopt --mode cloud-sync` | 群晖仍保有对应任务的索引时，可按路径、大小和本地修改时间接管，再向远端抽样验证映射。多个目的地显式指定会话时用 `--dest NAME` 限定所属网盘。[Cloud Sync 会话示例](DEPLOYMENT.md#4-接管和预演) |
| `adopt --mode assume` | 仅在已有独立证据确认远端完整时使用。映射抽样必须全部通过，其余本地文件会一并记为已备份。 |

## 异常变更暂停与恢复

首次成功接管为对应源建立可信的文件大小和修改时间基准。示例配置在任一源的「修改数 + 消失数」大于 1000，或至少 20 个且超过基准文件数的 10% 时暂停整个备份。纯新增文件不计入。启用保护后，指定单个目的地仍会检查所有源。

实际 `run` 遇到异常会保存暂停状态并返回 `5`。先检查挂载、源目录权限和变更样本。扫描不完整时先恢复可读性。确认是预期的批量修改，或已恢复受影响文件后，在 NAS 上执行预演。

```sh
python3 -m sync_scanner plan --json
```

人工核对 `change_guard` 后，把**这次预演**的 `approval_token` 传给 `approve-changes`，再预演一次。令牌绑定当前扫描与基准，只要数据有变就需要重新核对。批准会更新保护基准，后续上传仍由 `run` 执行。

```sh
python3 -m sync_scanner approve-changes --token '从本次预演复制的令牌'
python3 -m sync_scanner plan --limit 20
```

## 故障排查

| 现象 | 处理 |
| --- | --- |
| `parity` 或 `adopt` 失败 | 核对 WebDAV URL、账号、源相对路径和 `remote_base`。URL 已含 `/dav` 时不要在映射中重复。首次接管需有可验证的共同文件。仅升级旧账号指纹时使用迁移工具保留已确认记录。[指纹迁移](DEPLOYMENT.md#041-账号身份升级) |
| 重试等待或停止 | `status --json` 和「运行记录」会显示目的地及原因。认证、访问权限、容量问题可能停止整个目的地，限流或临时故障会延后重试。修复故障后可用 `retry-reset --dest 115`，再 `plan`。重试状态跨重启保留。[退避与重试](DEPLOYMENT.md#网盘故障后的恢复) |
| `plan` 提示 WAL 尚未 checkpoint | 确认写入任务已结束，运行 `scan` 让 SQLite 完成恢复，再执行 `plan`。保留 `.db-wal` 与 `.db-shm`。锁被占用时等原任务结束。 |
| 源目录丢失或设备变化 | 先确认挂载和权限。真正迁移源后，通过显式接管重新绑定。网络挂载意外退回同设备空目录时，仍需在系统层确认挂载。 |
| 网盘上有文件被外部修改或删除 | `verify --dest 115 --sample 100 --download 3` 抽查已成功的文件，下载样本与本地比较 SHA-256。它报告差异，修复需人工核对。 |
| 上传时进程中断 | 下次运行从账本继续。远端已收到而本地尚未记录成功的文件可能重传。 |

## 账本备份与恢复演练

### 保存一致的账本

SQLite 账本使用 WAL。备份运行中的账本要使用 SQLite backup API，单独复制 `.db` 可能漏掉已提交的数据。下面在部署目录创建一个独立的备份目录，适用于文件名为 `state.db` 的部署。按实际 `general.db` 调整路径，并另行妥善保管 `config.json`、`rclone.conf` 和备份副本。

```sh
cd /volume1/backup/sync-scanner
umask 077
python3 - <<'PY'
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

folder = Path(tempfile.mkdtemp(prefix="ledger-backup-", dir="."))
with closing(sqlite3.connect("file:state.db?mode=ro", uri=True)) as source:
    with closing(sqlite3.connect(str(folder / "state.db"))) as target:
        source.backup(target)
print(folder / "state.db")
PY
```

恢复账本前暂停写入任务，保留原 `.db` 及配套的 WAL/SHM 供排查。在独立路径打开一致备份并核对配置、`status` 和 `plan`。若账本已丢失，可换用新的账本路径，依次 `init`、`adopt --mode remote`、`plan`，核对结果后恢复调度。

### 从网盘恢复一个文件

下面按仓库示例映射，把一个已知文件下载到**新目录**。换成实际的 remote、远端路径和本地源文件。在 NAS 上比较两个 SHA-256，再打开文件检查。每个目的地分别做一次即可验证各自的恢复路径。

```sh
restore_dir=$(mktemp -d /volume1/backup/restore-test.XXXXXX)
rclone copyto --config ./rclone.conf \
  'openlist:/115_open/disk/Synology/DSM/alice/Photos/known-photo.jpg' \
  "$restore_dir/known-photo.jpg"
sha256sum '/volume1/homes/alice/Photos/known-photo.jpg' "$restore_dir/known-photo.jpg"
```
