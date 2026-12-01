# sync-scanner

[![CI](https://github.com/liuqitoday/sync-scanner/actions/workflows/ci.yml/badge.svg)](https://github.com/liuqitoday/sync-scanner/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-blue.svg)](pyproject.toml)

**English summary** — sync-scanner is a small, dependency-free Python tool that keeps a local SQLite ledger of "what has already been uploaded" and drives `rclone` to push new or changed files from a NAS to one or more WebDAV destinations. It exists because Cloud Sync–style clients re-verify the whole remote tree every time the daemon starts, which takes hours at ~150k files. sync-scanner never enumerates the remote tree during a normal run: it scans local metadata, diffs against the ledger, and uploads only the files that are new or changed. Existing cloud data is adopted read-only from the Cloud Sync index (`adopt --mode cloud-sync`) or from a remote listing (`--mode remote`) without re-uploading anything. It also supports daily destination rotation, a change-guard that pauses uploads when a large fraction of files suddenly change, persistent exponential backoff, and an optional local status page. Requirements: Python 3.8+ (stdlib only), SQLite 3.24+, rclone. Docs and CLI output are in Chinese; see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) to get started.

sync-scanner 用本地 SQLite 账本记录已经上传的文件，调用 rclone 把 NAS 的新增和变化文件上传到 WebDAV。它是每天执行一次的 Python 批处理工具。日常运行仅扫描本地元数据；文件没有变化时不启动 rclone，也不查询远端。

现有云端文件通过只读 `adopt` 接管。每个目的地各自记账，支持同一目录备份到三个或更多 WebDAV 目的地；某个目的地已备份，不会使其他目的地跳过待传文件。本地删除只记为 missing，远端文件保留。源目录只读，Syncthing 和 Cloud Sync 的配置不由本工具管理。

0.2.0 新增每日目的地轮换和异常变更暂停：按固定日期循环每天只运行一个目的地；大量原有文件被修改或消失时，在上传前暂停，并跨天、跨目的地保持暂停，直到人工核对后解除。只保存文件元数据基准，不保存文件内容快照或历史版本。

0.3.0 增加持久指数退避、失败次数上限、目的地冷却、显式重试重置和本地部署预检。准备上线请先阅读 [NAS 部署步骤](docs/DEPLOYMENT.md)。

0.4.0 增加可选的轻量网页：查看每日轮换、各目的地统计、当前传输、最近运行记录，并编辑常用配置。使用 Python 标准库和原生页面，不需要额外运行环境；不扫描源目录或查询网盘，上传时也可以查看进度。部署目录运行 `./scripts/run-web.sh`，局域网访问加 `--host 0.0.0.0`；首次访问使用 `config.json.web-token` 中自动生成的口令。完整说明见 [状态页面](docs/WEB.md)。

0.4.1 修复账号切换后误用旧成功记录、重新接管时忽略远端缺失文件、重试后扫描失败仍显示成功，以及日志写入失败的收尾问题；同时校验 Cloud Sync 索引与会话作用域、减少接管与重试统计内存、修复 WAL 崩溃后的状态缓存，限制页面慢请求并避免保存期间丢失修改。

0.4.2 补齐上述账号指纹变化的升级流程：**账号、端点和映射未变时，迁移旧指纹并保留已有备份证据**。普通写命令遇到尚未迁移的旧指纹会先明确拒绝，保留原审批和上传记录；迁移工具默认严格只读，实际写入前核对升级前的 rclone.conf，并生成私有一致备份。已迁移的 0.4.1 账本使用相同指纹与 schema 3。具体步骤见 [升级说明](docs/DEPLOYMENT.md#041-账号身份升级)。

0.4.3 修复状态页面在十万级文件账本上统计超时、始终显示“账本统计暂不可读”的问题：`status` 的计数改为在 SQLite 中聚合，只对待传文件逐行计算重试状态（实测 5.05 秒降到 2.33 秒）。

0.4.4 增加 `general.upload_order`：默认 `path` 保持原有路径顺序；设为 `size_desc` 时优先上传最大的文件，适合大量小文件与少量大文件同时积压的首次迁移。

0.4.5 增加精确路径黑名单和目的地级 `timeout` / `contimeout`；0.4.6 在页面只读展示黑名单；0.4.7 增加“实际生效配置”面板并允许编辑全局 `timeout`。这三个版本的详细变更见 [CHANGELOG.md](CHANGELOG.md)。

0.4.8 修正目的地冷却期间的 `retry_waiting` 统计：普通 pending 文件不再被误计为等待重试，目的地 gate 仍由 `retry_destination` 单独报告；页面在冷却到期时也会按 `next_retry_at` 刷新。

架构治理的模块地图、任务池、进度记录和 ADR 见 [docs/architecture](docs/architecture/README.md)；这里的依赖方向、状态所有权和防回归检查与运行时行为同样重要。

详细需求见 [REQUIREMENTS.md](REQUIREMENTS.md)，实现取舍和验收清单见 [docs/DESIGN.md](docs/DESIGN.md)，本地测试及性能结果见 [docs/VALIDATION.md](docs/VALIDATION.md)。本仓库提供代码和本地测试；NAS 重启、OpenList / 阿里云真实传输、带宽实测及恢复演练需要在部署环境完成，不能由本地测试代替。

## 环境与安装

- Python **3.8+**，仅使用标准库；配置格式为 JSON。解释器构建需支持 `scandir(fd)`、`open/stat(dir_fd)` 和不跟随符号链接的目录打开，`doctor` 会检查；缺少这些接口时明确拒绝扫描。
- SQLite **3.24+**（Python 自带 `sqlite3`），索引使用 WAL。
- Linux / DSM 或 macOS，使用系统文件锁；生产环境建议在 NAS 本机运行。
- rclone 建议固定 **v1.76.0**。升级后重新执行集成测试，再进行小目录验证。

NAS 已确认的 Python 是 `/usr/bin/python3` 3.8.15；DS920+ 对应 rclone `linux-amd64`。从 [rclone 下载站](https://downloads.rclone.org/v1.76.0/) 下载该版本压缩包并核对发布的 SHA-256。部署目录建议为 `/volume1/backup/sync-scanner`：

```sh
mkdir -p /volume1/backup/sync-scanner/bin
# 将本仓库的 src、scripts、config.example.json 复制到上述部署目录。
# 解压并校验 rclone 后：
cp rclone-v1.76.0-linux-amd64/rclone /volume1/backup/sync-scanner/bin/rclone
chmod 700 /volume1/backup/sync-scanner/bin/rclone
chmod 700 /volume1/backup/sync-scanner/scripts/run-daily.sh
cd /volume1/backup/sync-scanner
cp config.example.json config.json
chmod 600 config.json
export PYTHONPATH=/volume1/backup/sync-scanner/src
/usr/bin/python3 -m sync_scanner --help
```

无需 `pip install`。手动执行可使用 `PYTHONPATH=./src python3 -m sync_scanner`；调度脚本自动设置项目的 `src` 路径。

## 配置

编辑 `config.json`。相对本地路径以配置文件所在目录为基准；生产配置建议全部使用绝对路径。示例中的 `db`、`log_dir`、`lock` 和 `rclone_config` 放在备份源外，不能让账本或日志成为待上传数据。

| 配置 | 默认值 / 含义 |
| --- | --- |
| `general.db` / `log_dir` / `lock` | SQLite 账本、运行日志、进程锁路径 |
| `general.rclone` / `rclone_config` | rclone 可执行文件与独立凭据文件 |
| `bwlimit` | `2M`，rclone 聚合上传速率；支持 `500K`、`2M` 等固定速率 |
| `transfers` / `checkers` | `1` / `2`；v1 要求单文件上传并发 |
| `tpslimit` | `0.5`，请求节流；burst 固定为 1 |
| `max_transfer` | `20G`，一次 run 的全局上传预算，本次选中的目的地共同消耗 |
| `max_duration` | `4h`，一次 run 的全局时长上限 |
| `retries` / `low_level_retries` | 默认 `1` / `5`；高层固定 1。启用应用层 retry 时建议低层设 1，示例已如此配置 |
| `timeout` / `contimeout` | `5m` / `30s` |
| `batch_size` | `100`，每批待传清单的文件数上限 |
| `upload_order` | `path`，按相对路径排序；设为 `size_desc` 时优先上传最大的文件，适合大量小文件与少量大文件同时积压的场景 |
| `blacklist` | `[]`，精确的源相对文件路径列表；这些文件不进入 plan/run/status 的待传统计，也不改变 source 指纹，后续需人工上传 |
| `max_file_size` | `null`，默认不限；可显式设为 `10G` 等 |
| `log_keep` | `30`，保留的运行日志数量配置 |
| `stale_lock_seconds` | `21600`，辅助识别残留锁；不允许强抢仍被占用的系统锁 |
| `missing_policy` | `keep`，保留远端文件 |

大小后缀按 1024 进制解析；预算和时长必须大于 0。destination 可设置自己的 `bwlimit`、`max_transfer`、`max_duration`、`timeout`、`contimeout`。目的地预算是全局预算之外的额外上限，不会扩大本次 run 的总额度。`20G` 是单次运行预算，手动重复执行会重新取得额度；它不是跨运行累计的每日配额。给慢速 WebDAV 端点单独放大 `timeout` 不会拖慢其他目的地。

上传使用 `--cutoff-mode HARD`，planner 先选取完整文件大小不超过剩余额度的清单；文件恰好等于额度时可以上传。不适合剩余额度的文件留待后续运行，rclone 仍会在传输过程中执行字节与时长截止，限制重试等额外消耗。

预算按 rclone 的 `stats.bytes` 保守记账，包含它报告的失败和重试读量；这不是精确的网络发送量。v1.76.0 实测：HARD 设置 `--max-transfer 1B` 时，HTTP 接收端实际只收到 1 字节，日志却记为 32,768 字节，因为 rclone 先统计缓冲读取量、随后裁剪可发送的数据。因此摘要的 `bytes` 可能高于实际上传量，并使本次运行提前停止；它也不覆盖协议头与 TCP 重传等网卡层开销。没有可靠计数时，程序保守扣除该批已授予的额度。

source 支持 `include` 和 `exclude` glob 数组。默认剪枝 `@eaDir`、`#recycle`、`@tmp`、`@synoconfd`、`.stfolder`。不默认排除 `.git`、`node_modules` 或其他用户数据；需要时显式加入。无 `/` 的规则按任意层级的名称匹配，带 `/` 的规则按相对路径匹配，`**` 可跨目录，尾部 `/` 表示目录。`include` 为空时包含全部符合条件的普通文件。符号链接不跟随。`general.blacklist` 是独立于 source 指纹的精确文件黑名单，适合临时跳过已知会让远端失败的大文件；不要把它和 source.exclude 混用（后者会改变指纹并触发重新接管）。

未知配置项会报错。v1 不实现 `hash_on_mtime_change=true`、`missing_policy=archive/delete`、通知命令钩子、并行目的地或任意 rclone 参数注入；这些选项不能静默启用。

## 每日轮换目的地

在配置顶层添加以下两个配置块。仓库的 `config.example.json` 已启用它们；**旧配置未添加这些块时，仍默认运行全部目的地，且不启用异常阈值检查**。

```json
"rotation": {
  "enabled": true,
  "start_date": "2026-11-23",
  "utc_offset": "+08:00"
},
"change_guard": {
  "enabled": true,
  "max_affected_files": 1000,
  "max_affected_ratio": 0.10,
  "min_affected_files": 20
}
```

轮换默认使用 `destinations` 数组中的顺序。例如配置 A、B、C 三个目的地，以 2026-11-23 为起始日：

| 日期（UTC+08:00） | 当天目的地 |
| --- | --- |
| 2026-11-23 | A |
| 2026-11-24 | B |
| 2026-11-25 | C |
| 2026-11-26 | A |

程序按“距起始日的天数取模”选择目的地；同一天重试、进程重启、跨月都不会改变当天的选择。漏跑某一天不会补跑，也不会移动轮换顺序；当天目的地失败时不会改传另一个目的地。每个目的地轮到自己时，按自己的成功记录补传尚未备份的新增和变化文件。

`utc_offset` 是固定 UTC 时差，默认 `+08:00`，不依赖运行机器的时区，也不自动切换夏令时。启用轮换必须指定 `start_date`；日期早于起始日时，默认 plan/run 返回配置错误，仍可提前初始化和接管。日常运行后应保持起始日期、顺序和目的地集合稳定；修改它们会重新计算当天选择。

如需固定顺序，可额外设置 `rotation.destinations` 为目的地名称数组，必须恰好包含全部目的地且不重复。只对默认 `run`、`plan` 和 `run --dry-run` 应用轮换；`parity`、`adopt`、`verify`、`status` 等维护命令仍默认处理全部目的地。`--dest NAME` 可显式选择其他目的地，但仍受异常保护约束。输出中的 `rotation` 会显示日期、计划目的地和实际选择。

`config.example.json` 里给了两个目的地的写法，可以按同样结构在 `destinations` 中补充第三个（或更多）：使用已有 remote，或在 `rclone.conf` 中配置新的 remote；默认轮换会自动包含它，不需要为每个目的地创建单独的账本。每个服务的 WebDAV URL 和远端路径要按实际配置填写。

## 异常变更暂停与恢复

异常保护按 source 比较当前扫描与一份独立的可信元数据基准。首次成功 adopt 建立基准；之后仅在本次选中目的地完整运行成功时更新相关源的基准，或通过 `approve-changes` 显式接受当前状态。普通 scan、只读 plan、失败或预算中止的 run 不会更新基准；重新 adopt 不会替换已有基准。

“受影响文件数”是基准中 **size/mtime 已改变的文件数 + 当前已消失的文件数**，比例以基准的文件总数为分母。任一 source 满足下列任一条件就阻止整次上传：

- 受影响文件数 **大于 1000**（`max_affected_files`）。
- 受影响文件数 **至少 20**（`min_affected_files`），且比例 **大于 10%**（`max_affected_ratio`）。

两个上限相互独立，计数和比例恰好等于上限时不触发。纯新增文件不计入受影响数量，例如一次导入很多照片；把原有文件批量改成 `.locked` 等新名称会产生大量原路径消失，因此仍会被检测。阈值应结合目录规模和正常编辑习惯调整。

启用保护后，即使使用 `--dest`，也会扫描全部配置源；其他源的异常同样会阻止当天上传。缺少匹配当前源路径或筛选规则的可信基准、扫描不完整或原有路径不可安全读取，也会阻止上传。扫描不完整时不提供批准令牌，需要先恢复源目录的可读性。

`run` 检测到异常时在任何远端调用前停止，持久保存暂停状态，返回 **退出码 5 / `status: "paused"`**。后续重试、换日轮换、文件恢复原状、提高阈值或关闭检查开关，都不会自动解除已有暂停。`plan` / `run --dry-run` 只报告是否会暂停，不写入暂停状态；`scan` 报告异常并更新普通观测记录，但不建立新的持久暂停，也不解除已有暂停。`status --json` 的 `change_guard.latched` 表示是否已有持久暂停。

暂停后先检查报告中的每个源的数量、原因和路径样本；样本最多展示每个源 20 个受影响路径。确认是正常批量编辑，或已经恢复异常文件后，再执行：

```sh
# 1. 重新扫描，查看 change_guard 和 approval_token；此时退出 5 属于预期。
/usr/bin/python3 -m sync_scanner -c config.json plan --json

# 2. 人工核对后，复制本次输出的 approval_token。
/usr/bin/python3 -m sync_scanner -c config.json approve-changes --token '<approval_token>'

# 3. 再次预演，符合预期后上传当天目的地。
/usr/bin/python3 -m sync_scanner -c config.json plan --limit 30
/usr/bin/python3 -m sync_scanner -c config.json run
```

批准时会重新扫描；令牌绑定源配置、保护规则、文件元数据、原有基准和暂停状态。任一变化都会使旧令牌失效，需要重新 plan 和核对。`approve-changes` 只更新元数据基准并解除暂停，不上传、不访问远端、不改变任一目的地的备份记录，也不能绕过 parity/adopt 门禁。不要把这个命令自动接在退出码 5 后面执行。

从旧版本升级时，首次写入命令会把 schema 1/2 账本迁移到 schema 3，保留已有各目的地上传记录和已有保护基准。只读 plan 不迁移账本。旧账本首次启用保护会因缺少基准而暂停预演；确认当前本地文件正常后，按上述 plan → approve-changes 流程建立基准即可，无需重新接管全部远端。全新安装通常在首次 adopt 时建立基准；如果在 adopt 前已执行 run 并锁定暂停，仍需显式批准解除。

该功能检测的是元数据异常，不能识别所有勒索或损坏。低于阈值的零散修改，以及大小和 mtime 都保持原值的内容损坏，可能不会被发现；轮换也不提供历史内容恢复。本次没有实现快照、历史版本或远端自动删除。

## rclone 凭据与路径

通过 rclone 的交互配置创建凭据文件：

```sh
/volume1/backup/sync-scanner/bin/rclone config \
  --config /volume1/backup/sync-scanner/rclone.conf
chmod 600 /volume1/backup/sync-scanner/rclone.conf
```

结构示例仅用于核对，不含真实密码：

```ini
[openlist]
type = webdav
url = http://192.0.2.10:5244/dav
vendor = other
user = <用户名>

[aliyun]
type = webdav
url = http://192.0.2.10:8083
vendor = other
user = <用户名>
```

`rclone.conf` 必须为权限 600，不提交到仓库，不把密码放到 `config.json`。运行用户需要读取源目录和凭据，并写入账本、锁和日志目录。

下表的路径只是示例，实际值取决于你的网盘在 WebDAV 服务里的挂载位置：

| source | `remote_base`（示例 A） | `remote_base`（示例 B） |
| --- | --- | --- |
| `/volume1/homes` | `/115_open/disk/Synology/DSM` | `/Backup/DSM` |
| `/volume1/sharephoto` | `/115_open/disk/Synology/DSM_SharePhoto` | `/Backup/DSM_SharePhoto` |

完整路径为 `<remote>:<remote_base>/<rel_path>`。例如 `alice/a.jpg` 对应 `openlist:/115_open/disk/Synology/DSM/alice/a.jpg`。示例 A 里的 URL 已包含 `/dav`，**remote_base 不得再包含 `/dav` 前缀**。修改 root、remote、WebDAV URL / user 或 remote_base 后，原来的初始化与校验成果不能复用，需要重新执行接管流程；同一账号只修改密码不改变映射身份。

**同一个 WebDAV 服务可以挂载多个网盘。** 多个 destination 使用不同 `name`，其 `remote` 均可填写同一个 `openlist`，由各自 `maps[].remote_base` 指向不同网盘挂载路径。完整示例见 [部署文档的 OpenList 配置](docs/DEPLOYMENT.md#同一个-openlist-挂载多个网盘)。

成功状态按文件和目的地分别保存，映射指纹包含 remote、WebDAV URL / user 和 remote_base；重试、冷却、人工重置也按目的地隔离，不以 IP 或账号合并。改动某个 remote_base 会使该映射的旧接管审批失效。程序拒绝同一 remote 下不同目的地的路径相同或相互包含；不同 remote 别名是否实际指向同一存储，仍需核对配置与挂载关系。

## 首次接管

先用已由 Cloud Sync 上传的小目录灰度，给灰度配置使用独立账本和锁。小目录的 remote_base 应指向原远端布局中对应的子目录。确认 Cloud Sync 在接管和验证期间不再写入相同路径；保留现有任务用于人工回退。

以下命令在部署目录执行，且已设置 `PYTHONPATH`：

```sh
# 1. 创建账本和运行目录，不上传。
/usr/bin/python3 -m sync_scanner -c config.json init

# 2. 本地部署预检，不连接远端。
/usr/bin/python3 -m sync_scanner -c config.json doctor

# 3. 只读列举远端文件树，按路径与大小建立账本。
# adopt 检查当前映射的 parity 凭据；没有有效凭据时从实际共有文件抽样校验。
# 它永远不执行上传。
/usr/bin/python3 -m sync_scanner -c config.json adopt --mode remote

# 4. 检查实际待传文件和字节数。
/usr/bin/python3 -m sync_scanner -c config.json plan --limit 30
/usr/bin/python3 -m sync_scanner -c config.json plan --json

# 5. 仅在待传结果符合预期后实际执行。
/usr/bin/python3 -m sync_scanner -c config.json run

# 6. 抽样检查远端，下载少量文件比较哈希。
/usr/bin/python3 -m sync_scanner -c config.json verify --sample 100 --download 3
```

`adopt` 会输出 `matched / local_only / remote_only / size_mismatch`。local_only 和 size_mismatch 留待后续 run；remote_only 只记录、不修改。若云端确实包含所有当前文件，接管后的 plan 应为 0，首次 run 也应为 0 上传。不要为了获得 0 而忽略本地新增或远端尺寸不符。

parity 通过率必须为 100%。独立 parity 命令会从本地文件抽样，本地新文件尚未出现在远端也会使该样本失败；接管包含待传文件的已有网盘时，可以直接使用下述 remote 模式。空目录不能提供有效的路径校验证据。不要用错误映射建立空账本后直接上传。

remote 模式可复用当前映射已经通过的 parity 凭据。没有有效凭据时，先只读取得该目的地完整文件清单，从本地和远端同路径、同尺寸的共有文件抽样，再逐个 stat 验证映射，样本必须全部通过；没有共同样本则拒绝接管。每个目的地的本地独有和尺寸不符项登记为 pending，因此三个网盘已有集合不同也能首次接管。修改映射后旧凭据失效。assume 模式每次仍从本地重新抽样。

重新执行 `adopt --mode remote` 会以刚取得的远端清单更新该目的地；曾经上传成功但现在远端已缺失或尺寸变化的文件重新进入 pending。它不上传，核对 plan 后再 run。**仅升级指纹算法时应使用迁移工具保留原有证据**；重新接管可能把旧 Cloud Sync 索引未收录、或服务未完整列出的已核实文件重新变为待传。日常 run 仍不主动检查远端未变化文件，`verify` 只报告损坏，不自动安排修复。

快速模式 `adopt --mode assume --sample 200` 假定本地文件已经全部在云端。它仍要求 parity 全部通过，但抽样不能证明未抽中的文件存在；默认应使用 `remote` 模式。

Cloud Sync 迁移模式 `adopt --mode cloud-sync` 不列举远端，而是只读读取 `/volume1/@cloudsync` 下当前任务自己的 `event_info` 索引，把“本地路径 + 大小 + mtime + 远端大小”完全一致的文件登记为已上传。它仍会对共有文件执行一次远程抽样 stat 验证映射（`--sample`，默认 200）。参数 `--cloudsync-dir` 可改数据目录；当远端路径比 Cloud Sync 记录的 `server_folder_path` 多一层应用前缀（例如百度网盘实际路径是 `/baidu/apps/Cloud Sync/DSM`，Cloud Sync 记录的是 `/DSM`），自动匹配会失败，需要用 `--cloudsync-session SOURCE=SESSION` 显式指定，例如 `--cloudsync-session homes=9 --cloudsync-session sharephoto=44`，可重复。适合首次接管云端已有大量文件、又不想做全树 PROPFIND 的场景；没有 Cloud Sync 索引时退回 `remote` 模式。

Cloud Sync 索引逐项写入临时 SQLite 表，不在内存保留整份路径列表。复制期间主库 / WAL 发生变化或存在活动事务日志时拒绝接管，先停止 Cloud Sync 后重试；源索引始终只读。重复使用旧 Cloud Sync 索引时，保留本工具已经确认成功且当前本地版本未变化的上传记录，避免旧索引把后来成功上传的文件重新变为待传。

`--cloudsync-session SOURCE=SESSION` 只用于 cloud-sync 模式；SOURCE 必须映射到当前目的地，SESSION 必须是正整数且同一源不能重复指定。配置多个目的地时，显式会话必须配合 `--dest NAME` 只接管对应网盘，防止将一家网盘的索引复用到另一家；不指定会话时仍可逐目的地自动匹配。旧版单个数字的参数形式应改为按源指定。

## 常用命令

所有命令支持 `-c/--config`；除常驻 `web` 服务外，命令支持 `--json` 输出供脚本读取。

| 命令 | 行为 |
| --- | --- |
| `init` | 创建并检查账本与运行目录，不接管目的地 |
| `doctor` | 只读部署预检，检查本地环境和配置，不查询远端 |
| `scan` | 更新本地元数据，报告异常保护结果，不查询远端、不上传 |
| `parity --dest 115 --sample 200` | 验证指定目的地的路径映射，保存校验结果 |
| `adopt --dest 115 --mode remote` | 只读列举并接管指定目的地 |
| `plan --dest 115 --limit 20 --json` | 读取当前本地元数据与账本，报告待传清单 |
| `run` / `plan` | 启用轮换时只选当天目的地；未启用时选择全部目的地 |
| `run --dest 115` | 只执行指定目的地 |
| `run --max-transfer 1G --max-duration 30m` | 覆盖本次全局预算 |
| `run --dry-run` | 等价于 plan，无文件系统写入和远端请求 |
| `verify --sample 100 --download 3` | 抽查已记账成功的文件；可选下载后比较 SHA-256 |
| `status --json` | 查询账本中的上次运行、待传、失败和 missing 统计 |
| `web --host 127.0.0.1 --port 8787` | 启动轻量状态与配置页面；可加 `--read-only` 禁用修改 |
| `approve-changes --token TOKEN` | 重新扫描、核对令牌，更新保护基准并解除暂停，不上传 |
| `retry-reset --dest 115` | 重置指定目的地的重试等待与计数，不上传、不解除异常保护 |

账号指纹的一次性迁移使用 `python3 scripts/migrate-endpoint-fingerprint.py -c config.json` 默认只读预演；实际写入加 `--apply --previous-rclone-config /升级前备份/rclone.conf`。脚本自行加载部署目录的 src；它只操作账本，不扫描源或查询网盘，完整约束见部署文档。

plan 与 run 使用同一差异逻辑，但 plan 不更新扫描结果、不写日志、不创建锁文件。若两次命令之间文件发生变化，实际清单也会变化。`status` 展示已记录状态；查看当前本地变化使用 plan。

正常 run 使用 `copy --files-from-raw --no-traverse`，仅为待传文件增加 `--ignore-times`，确保同尺寸内容变更能够上传。它不使用远端 mtime 判断是否变化，不执行远端递归列举。成功后确认传输结果并重新检查本地元数据；文件在上传中被修改时保持待重试。

高层 `retries` 固定为 1：rclone 重新执行整批 `copy --ignore-times` 时，会再次传输该批已经成功的文件。应用层每次重新按账本生成清单，只补传未成功的项。保留可配置的 `low_level_retries`；启用下述 retry 后建议设为 1，避免两层重试放大请求。

## 网盘上传失败与指数退避

在顶层添加配置，示例已启用：

```json
"retry": {
  "enabled": true,
  "max_attempts": 6,
  "initial_delay": "1m",
  "max_delay": "1h",
  "multiplier": 2,
  "jitter": 0.2,
  "wait_in_run": true
}
```

`max_attempts` 包含首次尝试，默认总共最多 6 次。基础间隔为 1、2、4、8、16 分钟，额外增加 0–20% 随机延时，并受 max_delay 限制。失败状态按“源文件当前 size/mtime＋目的地映射”持久保存，手动重跑、NAS 重启不清零。上传前预留一次计数，中断后没有成功证据的尝试也保留计数，避免反复中断绕过上限。

明确的 401/403 认证或访问限制、507 容量不足会停止整个目的地的自动上传，413 文件大小限制停止相关文件。429、423、可识别的临时服务/网络错误让整个目的地冷却，阻止后续批次；一批完全失败且没有明确文件限制时也保守冷却目的地。未知错误仍执行有限退避，不能根据不透明的网盘错误正文保证准确分类。相同批次内部的请求仍由 rclone 控制。

仅当 rclone 错误日志明确暴露 Retry-After 时，程序才可把它作为最小等待时间；普通 JSON 日志不保证包含该 HTTP 响应头，不会通过打印全部 HTTP 头来获取它。错误摘要只保存 HTTP 状态和固定原因，不把服务响应中的 URL、账号或正文复制到摘要中。

`wait_in_run=true` 会在当前 run 内等待后重试。等待计入 max_duration，重传消耗计入同一 max_transfer；下一次等待超出运行窗口则退出 8、保留状态。启用轮换后也以当天午夜为截止，未完成项等下次轮到该目的地。等待后重新扫描并检查异常保护；发现异常立即暂停，保持已经确认的成功记录。字节/时长截止及上传期间本地变化不当作网盘失败增加次数。

`wait_in_run=false` 在本轮完成可执行的工作后退出，下次外部调度检查时间是否已到；它不创建后台定时器。旧配置没有 retry 块时默认禁用应用层退避，保持旧行为。已有冷却时间和停止标记仍会被读取，关闭开关或提高次数上限不会清除已停止记录。

`plan` / `status` / 运行摘要提供 `retry_waiting`、`retry_stopped`、`retry_destination`、受影响路径样本与 `next_retry_at`（Unix 秒）。run 返回 1 表示仍有未完成项，返回 8 表示运行窗口/预算不足。成功 run 即使此前出现临时失败，也可返回 0；日志保留尝试过程。

排除故障后执行 `retry-reset --dest NAME`，或者显式 `retry-reset --all`，再 plan/run。重置只清重试状态，不改成功记录、不上传、不解除异常保护；源文件内容版本发生变化可获得新的文件尝试额度，但目的地整体停止仍需重置。不要让脚本在失败后自动 reset。

## DSM 每日调度

在 DSM「控制面板 → 任务计划」创建计划的用户自定义脚本，选每天固定时间执行，例如 02:00。使用具有所需目录权限的用户；不要创建开机触发任务。

```sh
/volume1/backup/sync-scanner/scripts/run-daily.sh \
  -c /volume1/backup/sync-scanner/config.json
```

NAS 在计划时刻关机时不补跑，下次计划时间执行即可。脚本由 Python CLI 获取锁并写日志，不需要再套一层 `flock`。

启用轮换后仍只需这一个每日任务，不要分别为三个目的地设置 `--dest` 任务；脚本会由 CLI 计算当天目的地。暂停时脚本原样返回 5，可通过 DSM 任务结果和日志发现需要核对的变更。

手动预演也可调用脚本：

```sh
./scripts/run-daily.sh --plan -c ./config.json --json
./scripts/run-daily.sh --dry-run -c ./config.json --dest 115 --limit 20
```

脚本中的 `--plan`、`--dry-run` 均调用 `plan`，其余参数应为 plan 支持的参数。可通过 `SYNC_SCANNER_PYTHON` 指定 Python 可执行文件，通过 `SYNC_SCANNER_CONFIG` 指定默认配置。所有参数按原始参数边界传递，支持路径中的空格；脚本返回 CLI 的原始退出码。

| 退出码 | 含义 |
| --- | --- |
| `0` | 全部成功，或无待传 |
| `1` | 部分失败 / 校验失败 / 有文件未完成 |
| `2` | 配置或命令参数错误 |
| `3` | 已有进程持有锁 |
| `4` | 致命错误，例如源不存在、数据库损坏、rclone 不存在 |
| `5` | 异常变更保护暂停、缺少可信基准，或批准令牌无效；需人工核对 |
| `8` | 本次预算用尽，剩余文件下次继续 |

rclone 的流量上限退出码是 8，时长上限退出码是 10，本工具都转换为 8。planner 在剩余字节仍大于 0、但装不下待传的完整文件时，也会报告预算用尽；退出 8 不代表已精确发送到配置值。一次运行会生成可读日志与 JSON 摘要，记录扫描和各目的地的 planned/uploaded/failed/bytes；其中 bytes 是用于保守预算记账的 rclone 计数。失败时先查看配置中的日志目录。预算停止不等于目的地数据已全部完成。

## 账本备份与恢复演练

账本丢失不会删除云端明文文件，但必须重新只读接管，不能直接创建空状态后全量上传。可使用 SQLite backup API 取得一致的账本备份；运行中的 WAL 数据库不能只复制单个 `.db` 文件：

```sh
/usr/bin/python3 - <<'PY'
import sqlite3
source = sqlite3.connect('file:/volume1/backup/sync-scanner/state.db?mode=ro', uri=True)
target = sqlite3.connect('/volume1/backup/sync-scanner/state-backup.db')
try:
    source.backup(target)
finally:
    target.close()
    source.close()
PY
```

妥善保存配置和 rclone 凭据的独立备份。数据库损坏时保留原数据库及对应 WAL/SHM 供排查；从已确认的一致备份恢复，或选择新数据库路径，重新执行 `init → parity → adopt → plan`。不要把无备份的损坏账本直接删除。

上线前分别从每个目的地恢复已知文件到**新的测试目录**。例如从第一个目的地恢复一个已知文件：

```sh
mkdir -p /volume1/restore-test/remote-a
printf '%s\n' 'alice/Photos/known-photo.jpg' > /volume1/restore-test/restore-list.txt
/volume1/backup/sync-scanner/bin/rclone copy \
  'openlist:/115_open/disk/Synology/DSM' \
  /volume1/restore-test/remote-a \
  --config /volume1/backup/sync-scanner/rclone.conf \
  --files-from-raw /volume1/restore-test/restore-list.txt \
  --no-traverse --transfers 1 --bwlimit 2M
sha256sum \
  '/volume1/homes/alice/Photos/known-photo.jpg' \
  '/volume1/restore-test/remote-a/alice/Photos/known-photo.jpg'
```

用第二个目的地的 `aliyun:/Backup/DSM` 和独立的 `/volume1/restore-test/remote-b` 重复验证；sharephoto 使用对应映射。确认哈希相同且照片或文档可打开，再记录演练日期和结果。整盘故障时可以用 rclone 从远端下载到新磁盘；恢复命令允许列举远端，日常 run 的禁止递归列举约束不限制人工恢复。

## 故障排查与边界

- **plan 报账本存在未 checkpoint 的 WAL：** 为保证严格只读，plan 不主动恢复或 checkpoint 数据库。确认没有其他运行进程，然后执行 `scan` 完成写入命令的恢复与 checkpoint，再运行 plan。不要手工删除 WAL。
- **退出 5 / UPLOAD PAUSED：** 检查 `change_guard` 的数量、样本和原因。恢复损坏文件或确认变化正常后，重新 plan，使用新令牌执行 approve-changes；关闭开关、换日和重新接管都不会解除已有暂停。
- **parity 失败或要求重新 adopt：** 检查 115 URL 与 remote_base 是否重复 `/dav`，核对 source 和 remote 身份。配置变更后重新校验；不能跳过门禁。
- **423 / 409 / 超时 / 凭据失败：** 查看对应目的地的 rclone 日志，修正服务或凭据后重跑。另一个目的地保持独立状态；仍失败的文件不会标记成功。
- **锁被占用：** 等待实际运行结束。系统文件锁会在进程退出时释放；过期 PID 内容不等于活跃进程可以被强行替换。
- **源目录未挂载或权限不足：** 先恢复源可读性再重跑。账本记录源设备标识，设备变化时拒绝 scan/plan/run；重新挂载或迁移后通过显式 adopt 重新绑定。无法完整扫描的目录不应被误判为本地删除。设备标识无法识别同一设备上的假挂载空目录，使用网络挂载源时仍需在系统层确认挂载成功。
- **大文件未上传：** 检查 `max_file_size` 与单次预算。文件大于每次预算时不会自动获得更大的额度，需要显式调整预算。
- **云端文件被外部删除：** 日常运行不会查询未变化文件，因此不会自动发现或补传；用 verify 发现后人工决定恢复方式。
- **本地重命名：** 新路径上传，旧路径记为 missing，旧远端文件保留。没有版本历史，也不自动清理远端。
- **同大小且 mtime 被回拨：** 默认元数据比较检测不到这种原地内容变更。mtime 改变即使大小不变也会上传；可选的 mtime/hash 去重尚未实现。
- **特殊名称：** 支持中文、空格、引号与 0 字节文件；换行/回车文件名会报错并跳过。符号链接默认跳过，硬链接按路径分别处理。
- **中断边界：** 先上传成功、再提交账本。已持久记录的成功结果可恢复；远端已完成但本地尚无持久成功证据时，重跑可能保守重传该文件。这是 WebDAV 与 SQLite 无法共同事务提交的窗口，不能承诺任何 kill -9 时刻都严格只传一次。

在确认全部目的地流程、NAS 重启、故障注入和恢复演练全部通过前，保留 Cloud Sync 任务作为人工回退；由用户在切换完成后决定暂停或删除。

## 开发验证

从仓库目录运行标准库测试：

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
# 安装了指定版本 rclone 后，启用真实本地 WebDAV 测试：
RCLONE_TEST_BINARY=/绝对路径/rclone PYTHONPATH=src \
  python3 -m unittest discover -s tests -v
```

测试应覆盖本地扫描、差异与状态机、只读预演、映射门禁、预算和失败恢复，以及三目的地轮换、跨天暂停、显式批准和旧账本迁移。真实 rclone 集成测试使用本地 `rclone serve webdav`，以临时数据验证接管、同尺寸变化、重复运行和远端结果。测试方式与环境结果以测试输出和 [验收清单](docs/DESIGN.md#验收清单) 为准；不要把模拟进程结果当作真实 NAS 验收。

## 项目结构

```text
src/sync_scanner/   CLI、账本（SQLite）、扫描、rclone 适配、接管/校验、状态页面
tests/              标准库 unittest；14 项需要 RCLONE_TEST_BINARY 的真实集成测试
scripts/            DSM 调度脚本、发布打包、指纹迁移、远端清单核对
docs/               部署、状态页面、实现决策、验证记录
docs/architecture/  模块地图、任务池、治理进度
docs/adr/           架构决策记录
config.example.json 示例配置（rotation、change_guard、retry 全部启用）
```

## 参与

- 提交前请跑一遍 `PYTHONPATH=src python3 -m unittest discover -s tests`，改动涉及真实传输时再设 `RCLONE_TEST_BINARY` 跑集成测试。
- 这个项目的行为约束（不枚举远端、不重传、预算保守记账）是刻意设计，改动前先看 [REQUIREMENTS.md](REQUIREMENTS.md) 的非目标一节和 [docs/DESIGN.md](docs/DESIGN.md)。
- 发现安全问题请不要开公开 issue，见 [SECURITY.md](SECURITY.md)。
- 版本变化见 [CHANGELOG.md](CHANGELOG.md)。

## 许可

[MIT](LICENSE)。
