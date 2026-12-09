# NAS 部署与首次运行（0.6.2）

适用于 DS920+、DSM、Python 3.8+ 和 rclone v1.76.0 linux-amd64。每天执行一次脚本，由配置中的 rotation 选择当天目的地。此版本没有文件快照或历史版本。

## 1. 准备部署文件

本机运行 `python3 scripts/build-release.py` 可生成 `dist/sync-scanner-0.6.2.tar.gz` 及 `.sha256`。压缩包只包含源码、静态页面、测试、示例配置、迁移工具与文档，不包含实际凭据、账本或日志。将包和校验文件复制到 NAS 的备份源以外目录，例如 `/volume1/backup/releases`：

```sh
cd /volume1/backup/releases
sha256sum -c sync-scanner-0.6.2.tar.gz.sha256
tar -xzf sync-scanner-0.6.2.tar.gz
cd sync-scanner-0.6.2
sha256sum -c SHA256SUMS
```

首次安装时将解压目录中的 `src`、`scripts`、`docs`、`README.md` 和 `config.example.json` 复制到 `/volume1/backup/sync-scanner`，另建 `bin` 存放经发布 SHA-256 核对的 rclone linux-amd64。无需 pip 或第三方 Python 包。

已有部署升级时先确保 DSM 的每日任务不会在文件替换期间启动，等待正在执行的程序结束，使用 [README 的 SQLite backup 方法](../README.md#账本备份与恢复演练) 保存一致账本、`config.json` 和原 `rclone.conf`，再替换代码。不要覆盖现有配置、口令、账本和日志。从 0.5.3、0.6.0 或 0.6.1 升级到 0.6.2 不修改账本结构，也不改变已保存的删除策略和上传排除路径；替换代码后只需重启 Web 服务，无需重新接管或重跑备份。旧 schema 1/2 在首次写入命令时自动增量迁移为 3；不能让更旧的程序打开 schema 3。

### 0.4.1 账号身份升级

旧版映射指纹未记录 WebDAV `user`；同一个 URL 换账号可能被当成原来的云空间。0.4.1 把非空 `user` 纳入身份。0.4.2 沿用此算法，并提供保留原审批和上传记录的迁移工具。没有 `user` 的 remote 保持原指纹，同一账号仅修改密码也不改变身份。

**仅指纹算法升级、账号和路径未变时，不应重新 adopt。** 已核实文件可能来自工具上传或独立 reconcile，陈旧 Cloud Sync 索引未必包含它们，远端列举也可能受到网盘限制。重新接管会重新建立记录，可能把这些文件变成 pending。正确流程是在未丢失原审批的账本上，仅改写匹配的旧指纹。

停止写任务、保存升级前备份、替换新代码后，先预演：

```sh
cd /volume1/backup/sync-scanner
/usr/bin/python3 scripts/migrate-endpoint-fingerprint.py -c config.json --json
```

预演严格只读：不创建缺失账本或锁，不读取源内容或访问远端。实际迁移必须提供**确实在升级前保存的原 rclone.conf**，工具比较 type、URL、vendor、root_folder_id 和 user；只更新指纹，不更新文件元数据、status、审批、重试等待/计数或保护基准。例如本次升级前备份目录为 `sync-scanner-backup-20261124` 时：

```sh
/usr/bin/python3 scripts/migrate-endpoint-fingerprint.py -c config.json \
  --previous-rclone-config /volume1/backup/sync-scanner-backup-20261124/rclone.conf \
  --apply --json
/usr/bin/python3 -m sync_scanner -c config.json doctor
/usr/bin/python3 -m sync_scanner -c config.json status --json
/usr/bin/python3 -m sync_scanner -c config.json plan --dest NAME --limit 30
```

将备份路径和 NAME 替换为本次升级前凭据文件、目的地名称；三个目的地分别核对 plan。旧指纹本身没有账号信息，不能拿当前文件或迁移时新复制的当前配置冒充升级前凭据。若账号、URL 或映射实际改变，应核对新目的地后显式执行 `adopt --dest NAME --mode remote`；此命令仅重接管所选目的地。

工具持有运行锁和规范账本路径的独占保护锁，写入前以 SQLite backup 创建权限 600、带随机后缀的 `state.db.bak-日期时间-...` 一致备份，再在单事务内更新 `source_dest/upload/batch/retry_file/retry_destination`。逐表检查其他所有字段和行数保持原样；失败回滚，成功保留备份。重复执行已经完成的迁移为无指纹更新、无新备份。

正常 run、scan、init 和旧指纹下的 cloud-sync/assume 接管会先拒绝，保留原审批并提示迁移。若 0.4.1 已经清空审批，工具不能猜回原 parity/adopt 时间；应先恢复升级前一致账本备份再迁移。默认预演遇到未 checkpoint 的 WAL 会拒绝且不写盘；写任务已结束后，带证明的 `--apply` 可备份包括已提交 WAL 的完整状态并完成迁移。schema 1/2 应先保留一致备份并处理 schema 升级；本工具针对 schema 3 的账号指纹变化。

迁移前后已核实记录与 gate 应保持一致；核对 plan 后再恢复每日任务。已有异常暂停仍按原人工核对流程处理。全新安装无需迁移，直接按普通首次接管流程即可。

## 2. 配置三个目的地

首次安装复制示例：

```sh
cd /volume1/backup/sync-scanner
cp config.example.json config.json
chmod 600 config.json
chmod 700 bin/rclone scripts/run-daily.sh
export PYTHONPATH=/volume1/backup/sync-scanner/src
```

示例已启用 rotation、change_guard、retry。需要核对：

- `sources` 的实际目录；账本、日志、锁、凭据必须位于这些目录外。
- `rotation.start_date`：第一项目的地对应的日期；`utc_offset` 默认中国时区 `+08:00`。确认 NAS 日期准确。
- `destinations` 顺序：115、阿里云、第三个网盘；所有目的地使用同一账本，各自独立记账。
- 示例只有已确认的 115 和阿里云路径；在 `destinations` 增加第三项的名称、remote 和每个源的远端目录。
- 用 `bin/rclone config --config /volume1/backup/sync-scanner/rclone.conf` 配置 WebDAV URL/账号，设置 `chmod 600 rclone.conf`。同一个 OpenList 可复用一个 remote；115 URL 已含 `/dav`，remote_base 不重复添加它。
- 默认 `max_transfer=20G`、`max_duration=4h`，首次实际运行会在下方用更小预算覆盖。示例低层重试设为 1，由应用层控制递增等待，避免两层重试放大请求。

旧配置未添加新功能块时保持旧行为，升级代码不会自动开启轮换、异常检查或指数重试。按 [README](../README.md) 添加三个顶层配置块。

### 同一个 OpenList 挂载多个网盘

地址、端口和认证完全相同不影响独立备份。用 rclone config 创建名为 `openlist` 的 remote，URL 例如 `http://192.0.2.10:5244/dav`，账号只保存在 rclone.conf 中。config.json 的目的地可按下面配置；阿里云和第三个网盘的挂载名称是示意，必须替换成 OpenList 中的实际路径：

```json
"destinations": [
  {
    "name": "115",
    "remote": "openlist",
    "maps": [
      {"source": "homes", "remote_base": "/115_open/disk/Synology/DSM"},
      {"source": "sharephoto", "remote_base": "/115_open/disk/Synology/DSM_SharePhoto"}
    ]
  },
  {
    "name": "aliyun",
    "remote": "openlist",
    "maps": [
      {"source": "homes", "remote_base": "/阿里云挂载点/Backup/DSM"},
      {"source": "sharephoto", "remote_base": "/阿里云挂载点/Backup/DSM_SharePhoto"}
    ]
  },
  {
    "name": "third",
    "remote": "openlist",
    "maps": [
      {"source": "homes", "remote_base": "/第三个挂载点/Backup/DSM"},
      {"source": "sharephoto", "remote_base": "/第三个挂载点/Backup/DSM_SharePhoto"}
    ]
  }
]
```

`name` 是独立记账和轮换身份，必须各不相同；`remote` 是连接配置，可相同；`remote_base` 是相对于 WebDAV URL 根目录的挂载路径，不能再重复 `/dav`。比如 `homes/alice/a.jpg` 对应 `openlist:/115_open/disk/Synology/DSM/alice/a.jpg`，下一目的地则使用它自己的路径。目的地还可以单独设置 `timeout` / `contimeout`：慢速 OpenList/115 建议 `10m`，其他目的地仍用默认 `5m`。`general.blacklist` 可列出精确的源相对文件路径，跳过已知无法完成的单个文件；它不改变 source 指纹。

同一个 remote 下各目的地的路径不能相同或相互包含，配置检查会拒绝这种情况。目的地失败不会因共用 remote 而直接暂停其他目的地；如果 OpenList 整个服务不可用，其他目的地轮到时也可能各自失败。改变已部署目的地的 remote、URL、user 或 remote_base 后，须重新 adopt 验证新映射；不要沿用旧路径的成功记录。

### 启用目的地级镜像删除

默认所有目的地保留远端副本。需要“本地删除、远端也删除”的目的地（例如阿里云盘、百度网盘）单独增加 `missing_policy` 和 `confirm_delete`，不要改全局 `general.missing_policy`：

```json
{
  "name": "aliyun",
  "remote": "aliyun",
  "missing_policy": "delete",
  "confirm_delete": true,
  "maps": [
    {"source": "homes", "remote_base": "/Backup/DSM"},
    {"source": "sharephoto", "remote_base": "/Backup/DSM_SharePhoto"}
  ]
}
```

启用前必须已经满足：

1. 该目的地通过 parity/adopt，且当前 `status` 正常。
2. 顶层 `change_guard.enabled=true`，并已通过首次 adopt 或 approve-changes 建立可信基准。缺少基准时配置会拒绝 `missing_policy=delete`，run 也会因异常保护暂停。
3. 至少有一个目的地保持 `keep`（例如 115）作为全量副本。删除意图会覆盖该目的地**所有历史 missing**，不只是启用之后的新删除。

首次切换建议按目的地灰度：

```sh
# 只读预览；deletable 是历史 missing 的总量，DELETE 是前 N 个路径样例
/usr/bin/python3 -m sync_scanner -c config.json plan --dest aliyun --limit 50

# 确认数量和路径后，用小预算实际执行；先上传新文件，再删除旧副本
/usr/bin/python3 -m sync_scanner -c config.json run --dest aliyun   --max-transfer 1G --max-duration 30m
```

删除批次与上传共用本次 `max_duration` 和轮换日界，但不用流量预算。大批历史 missing 会分多次 run 逐步清完；`status` 的 `deleted` 记录已完成数量，失败路径保持 `missing` 并在下次 run 重试。如果同一文件在删除后又出现在本地，它会重新进入待传队列并补传。要停止后续删除，删除这两个字段即可；已经删除的远端文件不会自动恢复。

删除在每个目的地的上传之后执行。若该目的地待传队列长期占满时长预算，删除会被顺延；临时把本次 `--max-transfer` 调小（例如 `1G`）可以让上传提前停止并留出删除时间，删除本身不占流量预算。

## 3. 使用正式运行用户做本地预检

```sh
/usr/bin/python3 -m sync_scanner -c config.json doctor
```

doctor 不上传、不连接远端、不创建账本或运行目录；它调用本地 `rclone version`，检查 Python >=3.8、SQLite >=3.24、安全扫描所需的目录描述符接口、可执行文件、凭据文件权限、remote 定义、源目录可打开及状态目录权限。某些 Python 构建虽满足版本号却缺少所需接口，会明确返回失败；不能跳过检查或改为跟随符号链接扫描。它不能证明网盘认证有效、完整子树可读或远端路径正确。务必用 DSM 调度将使用的同一个账号执行。

## 4. 接管和预演

确保 Cloud Sync 等程序不再写入这些备份目标。首次安装：

```sh
/usr/bin/python3 -m sync_scanner -c config.json init
/usr/bin/python3 -m sync_scanner -c config.json adopt --mode remote --sample 200
/usr/bin/python3 -m sync_scanner -c config.json plan --limit 30
```

adopt 只读取远端目录树。没有现成 parity 审批时，它从本地和当前远端共有的同路径、同尺寸文件中抽样验证映射；样本必须全部通过。这样三目的地已有集合不同也能初始化，local_only 和 size_mismatch 保留为待传。若没有可核对的共同文件会拒绝接管，需要先确认空目标的初始化方式，不能当作映射验证通过。已有有效审批可复用；独立 parity 命令仍严格核对选中的本地样本。

从 Cloud Sync 迁移时优先使用 `--mode cloud-sync`：它读取 Cloud Sync 自己的 `event_info` 索引（路径、本地 mtime/size、远端 size），只把完全一致的文件登记为已上传，仍从共有文件抽样 stat 验证映射，但不做全树 PROPFIND：

```sh
/usr/bin/python3 -m sync_scanner -c config.json adopt --mode cloud-sync --sample 50
```

如自动匹配不唯一，或需要指定应用路径前缀对应的会话，按源传入会话，并用 `--dest NAME` 限定这份索引所属的目的地。例如会话 9 / 44 对应 homes / sharephoto 时：

```sh
/usr/bin/python3 -m sync_scanner -c config.json adopt --dest NAME --mode cloud-sync \
  --cloudsync-session homes=9 --cloudsync-session sharephoto=44 --sample 50
```

NAME 使用配置中的对应网盘名称。会话编号要求正整数，不允许未知源或重复源；旧版 `--cloudsync-session 9` 形式应改为 `--cloudsync-session homes=9`。显式会话不能同时接管多个网盘；各目的地的 Cloud Sync 已备份集合可能不同，分别接管才能保持独立证据。

需要 Cloud Sync 任务仍在且索引未被删除；`--cloudsync-dir` 默认 `/volume1/@cloudsync`。源目录的 `exclude` 变化会使已接管凭据失效，必须重新 adopt（会重新建立异常保护基准）。远端路径比 Cloud Sync 记录的 `server_folder_path` 多一层应用前缀时（百度网盘 `/baidu/apps/Cloud Sync/DSM` 对应 `/DSM`），用 `--cloudsync-session SOURCE=SESSION` 显式指定，可重复：`--cloudsync-session homes=9 --cloudsync-session sharephoto=44`。

已知网盘限制：阿里云盘 WebDAV 拒绝文件名为 `.DS_Store` 的上传，返回 `409 Conflict`；在 `sources[].exclude` 中加入 `.DS_Store`（macOS 元数据，无备份价值）。`Thumbs.db`、`.bash_history` 等可以正常上传。

开启轮换后，默认 plan 只看当天目标。首次上线逐个执行 `plan --dest 115`、`plan --dest aliyun` 及第三个名称，核对每个目的地的待传数量、字节数和文件样本。看到异常的大量待传时先检查映射和接管结果。

已有账本升级后可以直接 plan。若保护基准缺失且退出 5，确认本地文件正常，再使用这次 plan 输出的令牌执行 `approve-changes --token TOKEN`；该命令不上传。已有异常暂停不会因升级或重新接管自动解除。

## 5. 当天目的地小预算试运行

```sh
/usr/bin/python3 -m sync_scanner -c config.json run --max-transfer 256M --max-duration 15m
/usr/bin/python3 -m sync_scanner -c config.json status --json
```

这个 run 会真实上传，使用当天目的地。检查日志的 uploaded、failed、bytes、retry_waiting、retry_stopped；预算不足退出 8 属于预期，不代表全部待传已经完成。用输出中的目的地名称做 `verify --dest NAME --sample 100 --download 3`，再按 README 恢复一个已知文件到新的测试目录，核对内容可打开及哈希一致。

示例绝对阈值为修改/消失文件大于 1000，或至少 20 个且超过基准 10%；批量整理照片等正常行为也可能触发，需要人工核对。纯新增不会单独触发。

## 6. 启用一个 DSM 每日任务

在 DSM「控制面板 → 任务计划」创建每日用户自定义脚本，例如每天 02:00：

```sh
/volume1/backup/sync-scanner/scripts/run-daily.sh -c /volume1/backup/sync-scanner/config.json
```

不加 --dest，不分别为三家建立每日任务。至少观察一个完整三天轮换周期及 NAS 重启后的无变化运行。运行后查任务结果，能用 DSM 的任务失败通知时启用该选项；程序目前没有发送消息或邮件的通知集成。

如果希望 DSM 只在仍有未解决问题时触发失败通知，可以显式选择通用的退出策略：

```sh
/volume1/backup/sync-scanner/scripts/run-daily.sh \
  -c /volume1/backup/sync-scanner/config.json \
  --exit-policy issues
```

`native` 保持程序原始退出码，也是默认行为；`off` 只适合不希望 DSM 根据业务结果发出通知的环境；`failure` 只对失败或需要人工介入的结果返回非零；`issues` 还会对部分完成、等待重试或其他未解决问题返回非零。配置错误、锁错误、数据库错误和其他致命错误在所有策略下仍返回非零。原始运行结果会继续写入摘要、账本和日志，策略只影响交给 DSM 的进程退出码。

启用该策略时，DSM 任务脚本必须直接保留 `run-daily.sh` 的退出码，并开启任务错误通知。不要在脚本中把退出码 `8` 或其他非零码改写为 `0`，否则新的结果策略不会触发 DSM 通知。`issues` 会把纯预算耗尽造成的部分完成也算作未完成项；如果只希望非零表示失败或需要人工介入，应使用 `failure`。

| 原始运行退出码（`native`） | 操作 |
| --- | --- |
| 0 | 完成或没有待传 |
| 1 | 有未完成、仍在冷却或重试耗尽的文件；检查状态和日志 |
| 2 / 3 / 4 | 分别为配置错误、已有进程运行、环境/账本等致命错误 |
| 5 | 异常保护暂停；先核对或恢复本地数据，再 plan → approve-changes |
| 8 | 字节、时长或轮换当日窗口不足；保留待传及重试状态 |

## 网盘故障后的恢复

日常查看可启用 [轻量状态页面](WEB.md)，它使用独立常驻进程，上传过程中也能查看阶段、最近速率和日志：

```sh
/volume1/backup/sync-scanner/scripts/run-web.sh --host 0.0.0.0 --port 8787
```

在可信局域网打开 `http://NAS的IPv4地址:8787`，输入 `config.json.web-token` 文件中的口令。常用参数可在页面修改；任务运行期间禁止保存。网页可选，关闭它不影响计划备份。首次启用、只读模式、DSM 开机启动和资源测量见上述文档。

默认总共最多尝试 6 次，等待约 1、2、4、8、16 分钟，每次增加最多 20% 随机延时；单次等待上限 1 小时。认证错误、容量不足等可直接停止。网盘返回的错误若未暴露 HTTP 状态，会按未知临时故障有限重试。rclone 的普通 JSON 日志不保证暴露 Retry-After；程序在日志中能识别时遵守它，否则使用配置退避，不承诺知道网盘未公开的限额。

达到次数上限会跨重启保持停止，日志和 status 会持续展示。修好账号、容量或网盘限制后：

```sh
/usr/bin/python3 -m sync_scanner -c config.json status --json
/usr/bin/python3 -m sync_scanner -c config.json retry-reset --dest 115
/usr/bin/python3 -m sync_scanner -c config.json plan --dest 115 --limit 30
```

retry-reset 只清该目的地的重试等待和计数，不改备份成功记录、不上传、不解除异常保护。可等待它下次轮换；如需立即重试，显式 run --dest 115。不要自动执行 retry-reset 或 approve-changes。

这次交付的本地验证不能代替真实 OpenList/网盘的权限、限速和恢复验证。详细环境及测试结果见 [VALIDATION.md](VALIDATION.md)。
