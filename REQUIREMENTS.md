# sync-scanner 需求文档

- 文档版本：v0.2
- 日期：2026-11-23
- 状态：待评审
- v0.2 变更：确认远端路径映射、Python/rclone 环境、Cloud Sync 限速语义、历史上传量估算。
- 目标读者：本项目开发者与贡献者
- 参考环境：Synology DSM 7.x、单卷 NAS、Python 3.8、rclone 1.7x（文中数量级均以一台十余万文件的单盘 NAS 为参照，不是任何具体部署）

后续已确认扩展：同一目录备份到三个 WebDAV 目的地，按日轮换，并在大量原有文件变化时暂停；本次不实现快照或历史版本。具体行为与验收要求见 §17，涉及每日目的地选择时以该节为准。

---

## 0. 一句话摘要

做一个**很薄的本地索引 + 编排脚本**，调用 rclone 把 NAS 上的数据增量上传到两个 WebDAV 目的地。它必须满足三个硬约束：

1. **不重新上传已经存在于云端的文件**（家庭宽带曾被运营商按 PCDN 判定限速，不能再出现大批量上行）；
2. **任何一次 NAS 重启后都不枚举远端目录树**，只做本地元数据扫描；
3. **只上传新增/变化的文件**，已传过的文件不再读、不再传、不再查远端。

这不是一个同步软件，也不是常驻中间件。它是一个每天跑一次的批处理程序，负责“记账 + 生成待传清单 + 调 rclone + 更新账本”。

---

## 1. 背景与现状

### 1.1 硬件与存储

- 单块硬盘、单存储卷的 NAS（本文以 4 盘位机型、单卷 `/volume1` 为参照），**不会再加盘**。
- 备份目的：硬盘损坏后数据不丢。云端是唯一异地副本。
- 同期可能还运行 Syncthing（照片目录，sendonly），**不属于本项目范围，不要改动**。

### 1.2 典型的 Cloud Sync 任务

| 连接 | 目的地 | 会话 | 本地路径 | 方向 |
|---|---|---|---|---|
| conn A | OpenList → 网盘一（`http://192.0.2.10:5244/dav`） | 35 | `/volume1/homes` | 仅上传 |
| conn A | 同上 | 43 | `/volume1/sharephoto` | 双向 |
| conn A | 同上 | 52 | `/volume1/downloads/videos` | 仅下载 |
| conn B | aliyun-webdav（`192.0.2.10:8083`） | 32 | `/volume1/homes` | 双向 |
| conn B | 同上 | 42 | `/volume1/sharephoto` | 双向 |
| conn C | 第三个网盘 | 9 / 44 | homes / sharephoto | 已挂起，不参与扫描 |

会话号来自 Cloud Sync 自己的配置库（`session_table.server_folder_path`），部署时用 SQLite 只读查询取得，此处数字仅作示例。远端映射形如：

| 本地 source | 网盘一 `server_folder_path` | 网盘二 `server_folder_path` |
|---|---|---|
| `/volume1/homes` | `/115_open/disk/Synology/DSM` | `/Backup/DSM` |
| `/volume1/sharephoto` | `/115_open/disk/Synology/DSM_SharePhoto` | `/Backup/DSM_SharePhoto` |

rclone 侧的约定：

- 如果 WebDAV 服务的 URL 本身已带路径前缀（例如 OpenList 的 `http://host:5244/dav`），`remote_base` 只写挂载路径，**不要再加 `/dav`**。
- 完整远端路径 = `remote_base + "/" + rel_path`。例如本地 `/volume1/homes/alice/a.jpg` → `/115_open/disk/Synology/DSM/alice/a.jpg`。

> **最容易出错的地方**：若把 `/dav` 写进 `remote_base`，rclone 会请求 `/dav/dav/...`，所有文件都会被当成新文件重传。必须先用 `parity` 抽样 100% 通过。

### 1.3 文件规模（量级）

| 路径 | 总条目 | 其中 `@eaDir` | 有效条目 | 大小 |
|---|---:|---:|---:|---:|
| `/volume1/homes` | 约 100 万 | 约 70 万 | 十余万 | 数百 GiB |
| `/volume1/sharephoto` | 数千 | — | 数千 | 十余 GiB |

`@eaDir` 是 Synology 缩略图索引，Cloud Sync 和 Syncthing 都会跳过。

### 1.4 实测证据：Cloud Sync 的启动扫描无法通过“仅上传”绕过

按会话统计开机后日志中的 `rescaning directory`：两个 homes 会话各扫描了 6,000 个以上目录，耗时都在 2.5 小时左右，仅上传方向和双向方向的耗时几乎一样。同一台机器上本地完整遍历十余万有效条目只需 **33 秒**（warm cache，排除 `@eaDir`）。

结论：

- **启动对账与同步方向无关**，仅上传也会逐目录核对远端。
- 2 小时以上的绝大部分不是本地磁盘，而是远端 WebDAV 列举/比对。
- 两个时间段的 WebDAV 上传 URL 集合交集为 0：**启动扫描不会重传文件**，但耗时无法通过配置消除。

### 1.5 为什么不用现成方案

| 方案 | 结论 | 原因 |
|---|---|---|
| Cloud Sync 保持现状 | 可用但不满足 | 每次 daemon 启动都做远端对账，2.5h 级；改方向无效 |
| Cloud Sync + 不重启 | 兜底方案 | 只能减少频率，解决不了“任何一次重启” |
| Kopia / restic / Duplicati | **排除** | 仓库格式无法接管现有明文文件，首次必须全量上传全部数据；备份到两个云就是两倍上行，必然再次触发运营商 |
| rclone 单独使用 | 不够 | 无持久索引；每次运行仍要列远端；纯 WebDAV 不能设置 mtime，默认比较可能反复重传，`--size-only` 又会漏同尺寸修改 |
| Hyper Backup | 不可用 | DSM 7.2/7.4 的目标列表不含 WebDAV（只有 rsync/S3/云厂商） |
| Syncthing | 不可用 | 不能对接 WebDAV；且每次启动也做 initial scan |

### 1.6 环境确认结果（示例部署实测）

| 项目 | 结果 | 对开发的影响 |
|---|---|---|
| Python | `/usr/bin/python3` = **3.8.15**，无 `tomllib` | 配置使用 **JSON**（标准库），不要依赖 TOML |
| rclone | 未预装；`downloads.rclone.org` 可达，最新稳定版 **v1.76.0**；`curl`/`wget`/`unzip`/`7z` 均可用 | 下载 linux-amd64 静态二进制并固定版本，放在源目录外 |
| Docker | ContainerManager 可用 | 可选；v1 不依赖 Docker |
| sqlite3 | CLI 3.40.0；Python 模块 3.40.0 | 可用 |
| flock | `/usr/bin/flock` | 可用 |
| 磁盘 | 单卷数 TB，剩余空间充足 | 索引/日志空间充足 |
| Cloud Sync 状态 | 切换期间已禁用 | 开发/切换前不会自动启动 |
| 网盘上传限速 | Cloud Sync 的 `max_upload_speed` 是**单文件**速率（例如 1000 KB/s/文件），不是连接总带宽 | 并发多文件时总上行可以远超单文件限制；新工具必须用 rclone 的**聚合** `--bwlimit`，并保持 `--transfers 1` |
| 历史上传量估算 | 约 0.2–5 GiB/天（按当前文件大小估算，非精确流量） | 用来设定新工具的每日预算 |
| 当前空闲上行 | 数 KB/s | 平时没有持续大流量上传；历史峰值仍要受预算约束 |
| Syncthing | 可能同时运行（sendonly 照片目录） | 不在本项目范围；常开时建议把 rescan 间隔调大 |

> 说明：Cloud Sync 的 `max_upload_speed` 是“单文件速率”，不是连接级总带宽；它的并发上传数由全局设置决定。这正是历史上一旦并发较高、总上行会失控的原因。

### 1.7 Cloud Sync 数据库可直接用于接管

Cloud Sync 虽然不提供“导入/导出状态”的功能，但它自己的 SQLite 索引里保留了每个文件的本地路径、mtime、size 和远端 size，可以直接作为 `adopt` 的种子数据。

位置（只读访问，先 `cp` 到 `/tmp` 再打开，避免 `readonly database` 错误）：

- `/volume1/@cloudsync/session/<session_id>/event-db.sqlite` → 表 `event_info`（本地侧索引）
- `/volume1/@cloudsync/connection/<conn_id>/server-db.sqlite` → 表 `server_info`（远端索引）

`event_info` 关键字段：

| 字段 | 含义 |
|---|---|
| `path` | 相对 source 根的路径，以 `/` 开头（如 `/alice/Photos/a.jpg`） |
| `file_type` | **0 = 文件，1 = 目录** |
| `is_exist` | 本地是否存在 |
| `local_mtime` | 本地 mtime（Unix 秒） |
| `local_file_size` | 本地 size |
| `mtime` | Cloud Sync 记录的远端 mtime |
| `file_size` | 远端 size |
| `timestamp` | 最近一次处理时间 |

实测（示例部署）：

- **种子可靠性高**：随机抽 20 个文件，`local_mtime`、`local_file_size` 与磁盘 `stat` 结果 20/20 完全一致。
- **会话可能停在半途**：被中断的会话里，某个大目录只有寥寥几个目录项，时间戳正好是服务被停的时刻。接管后这部分会被判为“待上传”——这是真实缺失，不是重复上传，但必须让使用者明确知道并决定是否排除。`reconcile-remote-prefix.py` 就是为核对这种情况准备的。
- **WebDAV 连接通常没有远端索引**：`server_info` 行数常为 0，只有个别网盘的 Cloud Sync 连接会维护它。因此对纯 WebDAV 目的地无法从 Cloud Sync 直接拿到远端清单，只能靠 `event_info` 的 `file_size`。
- **远端 mtime 不可用**：`event_info.mtime` 与 `local_mtime` 的不一致率通常在 99% 以上。这说明 WebDAV 没有保留原文件 mtime，**rclone 默认的 size+mtime 比较会把几乎所有文件判为“已变化”而全部重传**。
- **`/dav` 重复的来源**：Cloud Sync 会把连接的 `root_folder_path` 和会话的 `server_folder_path` 拼接起来。rclone 的 remote URL 已经包含前缀时，`remote_base` 只能写后半段。

---

## 2. 目标与非目标

### 2.1 目标（Goals）

- **G1**：首次接管现有云端数据时，**不上传任何已存在文件**。
- **G2**：NAS 重启后，正常运行**不发起远端目录树列举**（PROPFIND 递归/全树列出）。
- **G3**：每次运行只上传新增/变化的文件；已成功上传且未变化的文件不再读、不再传。
- **G4**：两个目的地（115、阿里云）各自维护独立状态；一个失败不影响另一个。
- **G5**：上传受带宽/流量预算约束，避免再次触发 ISP PCDN 限制。
- **G6**：安全第一：默认永不删除远端；运行幂等；中断可续；失败可重试。
- **G7**：可观测：日志、状态查询、退出码、可选的失败通知。
- **G8**：零依赖、易部署：Python 标准库 + SQLite + rclone，可由 DSM 任务计划每天调用。

### 2.2 非目标（Non-goals）

- 实时同步 / inotify 守护进程。
- 双向同步（云 → NAS）。
- 版本历史 / 快照 / 去重（可作为 v2 可选特性）。
- 替代 Syncthing。
- 自己实现 WebDAV 客户端或 HTTP 传输（一律交给 rclone）。
- Web UI / 图形界面（原 v1 范围外；用户后续确认的轻量页面扩展见 §19）。
- 备份只下载方向的目录（语义不同，v1 不处理）。
- 管理/清理 Cloud Sync 任务（切换完成后由人工处理）。

---

## 3. 术语

| 术语 | 含义 |
|---|---|
| source | 本地备份源，例如 `/volume1/homes` |
| destination | 一个 rclone remote + 一个远端根路径，例如 `openlist:/115_open/disk/Synology/DSM`（rclone URL 已含 `/dav`） |
| rel_path | 相对于 source 根的路径，例如 `alice/Photos/a.jpg` |
| manifest | 本地 SQLite 索引，记录文件元数据和每个目的地的上传状态 |
| adopt | 首次接管：读取远端已有文件清单，建立初始状态，不上传 |
| plan | 只读预演：计算本次会传哪些文件，不写远端、不更新状态 |
| run | 实际执行：扫描 → 差异 → 调 rclone 上传 → 更新状态 |
| budget | 单次运行的带宽/流量/时间预算 |
| parity | 本地文件到远端路径的映射一致性校验 |

---

## 4. 总体方案

### 4.1 架构

```
┌─────────────┐    stat/read     ┌──────────────────┐
│ 本地文件系统 │ ───────────────▶ │ scanner          │
└─────────────┘                  │ (os.scandir)     │
                                 └────────┬─────────┘
                                          │ (path,size,mtime_ns,inode)
                                          ▼
                                 ┌──────────────────┐
                                 │ manifest.sqlite  │
                                 │ 文件表 + 上传状态 │
                                 └────────┬─────────┘
                                          │ 差异计算
                                          ▼
                                 ┌──────────────────┐
                                 │ planner          │
                                 │ 生成待传清单      │
                                 └────────┬─────────┘
                                          │ files-from 列表
                          ┌───────────────┴───────────────┐
                          ▼                               ▼
                 ┌─────────────────┐             ┌─────────────────┐
                 │ rclone copy     │             │ rclone copy     │
                 │ → 115 WebDAV    │             │ → 阿里云 WebDAV │
                 └────────┬────────┘             └────────┬────────┘
                          │ 成功/失败                      │
                          └───────────────┬───────────────┘
                                          ▼
                                 ┌──────────────────┐
                                 │ 更新状态 + 日志   │
                                 └──────────────────┘
```

### 4.2 与 rclone 的分工

- 本工具**不实现**：WebDAV 协议、HTTP、重试、限速、文件传输。
- rclone 负责：连接 WebDAV、上传、限速、低层重试、JSON 日志。
- 本工具负责：本地扫描、索引、差异、路径映射、清单生成、结果解析、状态更新、锁、预算、日志、通知。

### 4.3 关键设计原则

1. **正常运行时绝不列远端树**：只使用 `rclone copy --files-from-raw --no-traverse`，按文件逐个 HEAD，不做递归 PROPFIND。
2. **判断“已上传”依靠本地 manifest，不依赖远端 mtime**：纯 WebDAV 不支持设置 mtime，远端时间不可信。
3. **先记账后上传，还是先上传后记账？** 必须先上传成功、再提交状态。中途崩溃最多导致下一轮重传同一批文件，绝不允许“记了账但没传”。
4. **默认不删除远端**：本地删除只记录为 missing；只有 destination 显式配置 `missing_policy=delete`（且 `confirm_delete=true`、启用 change guard）时才镜像删除。
5. **路径映射必须与 Cloud Sync 现有布局一致**：否则会被当成“新文件”全部重传。

---

## 5. 功能需求

优先级：**MUST** 必须实现；**SHOULD** 应当实现；**MAY** 可选。

### 5.1 配置（FR-1，MUST）

- 支持一个 **JSON** 配置文件（NAS 实测 Python 3.8.15，无 `tomllib`；JSON 是 v1 的默认且唯一必需格式。如果以后升级到 Python 3.11+，可选支持 TOML，但不是 v1 要求），包含：
  - 全局：数据库路径、日志目录、锁文件、rclone 可执行文件路径、rclone 配置文件路径、默认带宽、并发、预算。
  - sources：名称、本地根、include/exclude。
  - destinations：名称、rclone remote 名、每个 source 对应的 `remote_base`、带宽/预算覆盖。
- 配置错误必须在启动时失败，退出码 2。
- 配置变更（例如新增 source/dest）不得破坏已有状态；未知 source/dest 视为未初始化，必须显式 `adopt`。

### 5.2 本地索引（FR-2，MUST）

- 使用 SQLite（WAL 模式）。
- 必须记录：
  - 文件：source、rel_path、size、mtime_ns、inode（可选）、first_seen、last_seen。
  - 每个 destination 的上传状态：size、mtime_ns、uploaded_at、status、attempts、last_error。
  - 运行历史：开始/结束时间、扫描数、新增、变化、missing、上传数、字节数、错误数。
- rel_path 唯一性：`(source_id, rel_path)`。
- 所有状态更新必须在事务中完成。
- 数据库损坏时必须能检测并报错；不得静默重建（重建会导致重传）。

### 5.3 首次接管（adopt，FR-3，MUST）

目标：在不传输文件内容的前提下，把云端已有文件登记为“已上传”。

支持三种模式，按顺序选择第一个可用的：

#### 模式 A：Cloud Sync 数据库（推荐，默认）

前置条件：`/volume1/@cloudsync/session/<id>/event-db.sqlite` 存在且可读。

- 按 `source + remote_base` 匹配到对应的 Cloud Sync session（见 §1.7 的映射表；匹配依据是 `session_table.server_folder_path` 与 `sources[].root`）。
- 先把 DB **复制到临时目录**再以只读方式打开（`cp` + `sqlite3 file:...?mode=ro`），不要直接打开生产库。
- 只取 `file_type = 0 AND is_exist = 1` 的行；忽略目录。
- 只把 `local_file_size = file_size` 的行登记为 `status='ok'`；size 不一致的行标记 `pending`（说明上次上传未完成或本地已变化）。
- 写入：`rel_path = path`（去掉开头的 `/`）、`size = local_file_size`、`mtime_ns = local_mtime * 1e9`、`remote_size = file_size`、`remote_mtime = mtime`、`source='cloud_sync'`、`remote_verified=0`。
- **adopt 完成后必须立即跑一次本地 `scan`**，用磁盘真实 `stat` 复核：
  - DB 有、磁盘无 → `missing`；
  - DB 有、磁盘 `mtime/size` 不一致 → `pending`；
  - 磁盘有、DB 无 → `pending`（首次上传）。
- 输出统计：`adopted` / `local_changed` / `local_only` / `db_only`，以及每个 destination 相对本地扫描的覆盖率。覆盖率低于 99% 时在日志中显著告警，并在 `plan` 前要求人工确认。
- 本模式不需要任何远端请求，**不消耗上行流量**，耗时约等于一次本地扫描。

#### 模式 B：远端清单（remote-list）

适用于 Cloud Sync DB 不可用、或想独立校验远端的情况。

- 对每个 destination 执行 `rclone lsjson -R --files-only <remote>:<remote_base>`。
- 只读，不上传；115 的 WebDAV 每个目录一次 PROPFIND，实测全树可能需要 1–3 小时。
- 解析远端 rel_path + size，与本地扫描结果按 `rel_path + size` 匹配。
- 匹配成功：写入上传状态（status=ok，`source='remote_list'`，`remote_verified=1`）。
- 本地有、远端无：标记 pending，等待上传（不要立即上传）。
- 远端有、本地无：记录为 remote_only，默认不处理。

#### 模式 C：假定本地（assume-local，MAY）

- 只扫描本地，假定所有文件已由 Cloud Sync 上传。**不推荐**。
- 必须强制运行 `parity --sample N`（默认 200），抽样校验远端存在且 size 一致；任何失败则中止，不得进入 run。

#### 通用规则

- 三种模式都必须输出统计：matched / local_only / remote_only / size_mismatch。
- **adopt 期间禁止调用任何上传命令。**
- **前置条件**：`remote_base` 映射必须已通过 parity 校验（见 FR-14）。
- 接管结果必须可重复执行（幂等）：重复 `adopt` 不得把已上传状态改回 pending，除非本地 mtime/size 确实变化。

### 5.4 本地扫描（scan，FR-4，MUST）

- 递归遍历 source；使用 `os.scandir`，不跟随符号链接（默认跳过并记录）。
- 跳过目录要在进入前剪枝（性能）：
  - 默认：`@eaDir`、`#recycle`、`@tmp`、`@synoconfd`、`.stfolder`。
  - 其他排除由配置提供（例如 `node_modules`、`.git`、`target`、`*.tmp`）。
  - **默认不得排除用户数据**；示例配置可给出建议，但必须显式启用。
- 记录 `st_size`、`st_mtime_ns`、`st_ino`。
- 不读取文件内容（除非启用可选 hash 校验）。
- 性能目标：20 万文件 warm cache < 2 分钟；冷 cache < 10 分钟。超过阈值要在日志中警告。
- 输出统计：扫描文件数、跳过数、目录数、耗时。

### 5.5 差异计算（diff，FR-5，MUST）

对每个 (source, destination) 计算：

- **new**：本地有、manifest 无。
- **changed**：manifest 有，但 size 或 mtime_ns 不同。
- **unchanged**：size 和 mtime_ns 都相同。
- **missing**：manifest 有、本地无（本地删除或移动）。
- **pending**：之前上传失败或中断，status != ok。

规则：

- 默认按 `size + mtime_ns` 判断变化。
- 若文件 mtime 变化但 size 相同，且配置 `hash_on_mtime_change = true`，则计算本地哈希并与 manifest 中记录的上次哈希比较；相同则只更新 mtime，不重传（MAY）。
- 若 `size` 相同、`mtime_ns` 相同，但文件内容被原地改写且时间被回拨（极端情况），默认检测不到；文档必须声明该限制。
- 新增文件即使 mtime 很旧也必须上传（以 manifest 是否存在为准）。
- `missing` 默认**不删除远端**；仅在状态中记录。全局 `missing_policy` 只允许 `keep`。destination 级 `missing_policy = keep|delete` 默认继承 `keep`；`delete` 必须同时设置 `confirm_delete=true` 并要求 `change_guard.enabled=true`。`archive` 不实现。

### 5.6 预演（plan，FR-6，MUST）

- 输出每个 destination 的：待传文件数、总字节、按 source 分组、失败重试数。
- 可选输出前 N 个文件路径。
- **不得写远端、不得更新 manifest、不得修改文件系统。**
- 支持 `--json` 输出，供脚本/人工核对。
- plan 与 run 必须使用完全相同的差异逻辑，避免“预演说 0，实跑传一堆”。

### 5.7 上传（run，FR-7，MUST）

- 为每个 destination 生成独立的 `--files-from-raw` 清单，路径为相对于 source 根的 rel_path。
- 调用形式（参数必须可配置）：

  ```bash
  rclone copy "<local_root>" "<remote>:<remote_base>" \
    --files-from-raw "<list>" \
    --no-traverse \
    --transfers 1 \
    --checkers 2 \
    --tpslimit 0.5 --tpslimit-burst 1 \
    --bwlimit 2M \
    --retries 3 --low-level-retries 5 \
    --timeout 5m --contimeout 30s \
    --use-json-log --log-level INFO \
    --log-file "<logfile>"
  ```

- 必须串行处理 destination（默认），避免上行流量翻倍。可选 `--parallel-destinations`（MAY，默认关）。
- 每个 destination 独立失败；一个失败不阻塞另一个。
- 结果确认（MUST 至少满足一种）：
  1. 解析 rclone `--use-json-log`，只把 `Copied`/`Moved` 成功的文件标为 ok；
  2. 或上传后对每个文件执行 `rclone lsjson --stat <remote>:<path>`，确认 size 一致。
  - 默认建议 2，因为更可靠；变更集通常只有几十到几百个文件。
- 失败文件保持 pending，下一轮重试；记录 attempts 和 last_error。
- 文件在上传过程中被修改：上传完成后重新 stat；若 mtime/size 已变，不标记 ok，下一轮重传。
- 大文件：记录警告；建议配置 `max_file_size` 跳过大视频（默认不限制）。
- 空文件、0 字节文件正常上传。

### 5.8 状态更新与幂等（FR-8，MUST）

- 只有确认远端成功后，才在同一事务中写入 `status=ok`、size、mtime_ns、uploaded_at。
- 任何异常/中断后重新运行，必须只补传未成功的文件。
- run 必须可重复执行：无变化时第二次 run 上传 0 文件、0 字节。
- 不允许“先标记 ok 再上传”。

### 5.9 删除与重命名（FR-9，MUST/SHOULD）

- 本地删除：默认保留远端文件，记录 missing；`status` 查询可见。
- `archive` 不实现；配置 `missing_policy=archive` 必须拒绝。
- destination 级 `missing_policy=delete`（MAY）：必须显式设置 `confirm_delete=true`，并要求 `change_guard.enabled=true`；只影响该目的地。只删除账本中有该映射和当前版本成功上传/接管记录、且当前完整扫描确认缺失的文件。`plan` 先显示 `deletable` 和样例路径，`run` 在上传后执行删除；删除失败保持 missing 并在下次 run 重试。
- 删除使用 `rclone delete --files-from-raw --no-traverse`，不递归枚举远端；不删除 `remote_only`、黑名单文件、当前不可读子树中的文件或删除前重新出现的文件。成功删除记为 `deleted`；同版本文件重新出现时重新上传。
- 重命名：视为“新路径上传 + 旧路径 missing”。delete 目的地在上传成功后删除旧路径；keep 目的地保留旧远端文件。不实现 inode 重命名检测。
- 任何情况下不得因为本地路径暂时不可访问（挂载失败、权限错误）而把文件判为 missing 并删除远端。

### 5.10 带宽、流量与时间预算（FR-10，MUST）

- 支持全局和 per-destination：
  - `bwlimit`（rclone 语法，如 `2M`、`500K`）。
  - `max_transfer`（单次运行最大上传字节数，映射 rclone `--max-transfer`）。
  - `max_duration`（单次运行最大时长，映射 rclone `--max-duration`）。
- 达到预算时优雅停止，剩余文件保持 pending，不报致命错误。
- 退出码中区分“预算用尽”（部分成功）和“真实失败”。
- 建议默认值：`bwlimit=2M`、`transfers=1`、`tpslimit=0.5`。实际值按 ISP 情况调整。
- 两个 destination 默认串行；如需错峰，可通过调度或配置实现。

### 5.11 锁与并发（FR-11，MUST）

- 运行前获取排他锁（锁文件 + PID/时间戳）。
- 已有运行中时，退出码 3，不执行任何操作。
- 崩溃遗留的锁：若 PID 不存在或超过 `stale_lock_seconds`，允许接管并记录警告。
- 同一 manifest 不允许并发写。

### 5.12 日志与退出码（FR-12，MUST）

- 人类可读日志 + 每次运行的 JSON 摘要。
- 日志轮转：按大小或天数，保留 30 份。
- 日志中不得出现 rclone.conf 内容、WebDAV 密码、完整认证 URL。
- 退出码：
  - 0：全部成功（无待传或全部上传成功）。
  - 1：部分失败（有文件 pending/失败）。
  - 2：配置错误。
  - 3：锁被占用。
  - 4：致命错误（数据库损坏、源不存在、rclone 不存在）。
  - 8：预算用尽而停止（视为部分成功，下次继续）。
- JSON 摘要包含：run_id、开始/结束、每个 source 的扫描数、每个 dest 的 planned/uploaded/failed/bytes、耗时。

### 5.13 校验与恢复（FR-13，MUST/SHOULD）

- `parity`（MUST）：抽样本地文件，按映射路径检查远端存在且 size 一致；输出通过率。上线前要求 100%。
- `verify`（MUST）：抽样 N 个已上传文件，检查远端 size；可选 `--download M` 下载 M 个文件并比较哈希。
- 文档必须包含恢复步骤：如何用 rclone 从两个 WebDAV 拉回数据、如何校验。
- 恢复演练必须在上线前完成一次。

### 5.14 路径映射校验（FR-14，MUST）

- 每个 (source, destination) 必须配置 `remote_base`，映射规则：
  `remote_path = remote_base + "/" + rel_path`
- **已确认的映射（来自 Cloud Sync `session_table.server_folder_path`）**：

  | source | 115 `remote_base`（rclone URL 已含 `/dav`） | 阿里云 `remote_base`（rclone URL 不含 `/dav`） |
  |---|---|---|
  | `homes` | `/115_open/disk/Synology/DSM` | `/Backup/DSM` |
  | `sharephoto` | `/115_open/disk/Synology/DSM_SharePhoto` | `/Backup/DSM_SharePhoto` |

- **禁止把 `/dav` 写进 115 的 `remote_base`**：rclone 的 115 remote URL 已经是 `http://192.0.2.10:5244/dav`，再加 `/dav` 会变成 `/dav/dav/...`，导致全部重传。
- 上线前必须用现有 Cloud Sync 已上传的数据做 parity 抽样，确认映射与 Cloud Sync 布局完全一致。
- 若 parity 通过率不是 100%，禁止进入 run；否则会把已有文件全部当新文件重传。

### 5.15 调度（FR-15，MUST）

- 提供 `scripts/run-daily.sh`：设置环境变量、获取锁、调用 run、写日志、返回退出码。
- DSM 任务计划每天执行一次；**不要注册开机任务**。
- 若计划执行时 NAS 关机，不要求补跑；下次开机后的计划时间再跑。
- 脚本必须可在 SSH 下手动执行，支持 `--plan` 和 `--dry-run`。

### 5.16 通知（FR-16，MAY）

- 支持失败/部分失败时执行一个配置的命令钩子（例如 Telegram、邮件、DSM 通知）。
- 钩子必须有超时，失败不影响主流程。
- 通知内容包含：运行结果、失败数、日志路径。

### 5.17 安全（FR-17，MUST）

- rclone.conf 权限 600，不放入代码仓库。
- 本工具对源目录只读，绝不修改/移动/删除本地文件。
- 默认不删除远端。
- 运行用户需有源目录读权限；建议使用专用用户或 root（DSM 任务计划默认 root）。
- 不把密码写入配置文件；rclone.conf 由用户手动维护。

### 5.18 可移植性（FR-18，MUST）

- Python 3.8+（NAS 实测 3.8.15）；配置使用 **JSON**，不依赖 `tomllib`。
- 仅使用标准库：`sqlite3`、`os`、`subprocess`、`json`、`hashlib`、`fcntl`/`os.open`、`logging`、`argparse`、`datetime`。
- 不依赖 Docker；NAS **未安装 rclone**，需放置 linux-amd64 静态二进制（例如 `/volume1/backup/sync-scanner/bin/rclone`），建议固定 **v1.76.0**（2026-11-23 实测可下载）。Docker 可用，但不作为 v1 依赖。
- 支持在 NAS 或一台常开的 Linux 主机（通过 NFS/SMB 挂载源）运行；路径与调度方式由配置决定。

### 5.19 文档与仓库（FR-19，MUST）

- 仓库包含：
  ```
  sync-scanner/
    REQUIREMENTS.md
    README.md                 # 使用说明、部署、恢复
    config.example.json
    scripts/run-daily.sh
    src/sync_scanner/...      # 代码
    tests/                    # 单元 + 集成测试
  ```
- README 必须包含：环境要求、rclone.conf 示例（不含密码）、初始化/adopt/parity/plan/run 步骤、DSM 任务计划配置、恢复演练步骤、故障排查。

### 5.20 v1 完成定义（FR-20，MUST）

- 在真实环境完成：adopt → parity 100% → plan 0 待传 → run 0 上传 → 修改一个文件 → plan 1 → run 1 → 远端 size 一致。
- 重启 NAS 后执行 run：不产生远端目录树列举；无变化时上传 0。
- 两个 destination 均通过上述流程。
- 中断测试、失败注入、恢复演练全部通过。
- 文档齐全，Cloud Sync 任务可安全暂停/删除。

---

## 6. 非功能需求

| 编号 | 需求 | 目标 |
|---|---|---|
| NFR-1 | 本地扫描性能 | 20 万文件 warm < 2 min；冷 < 10 min |
| NFR-2 | 无变化运行耗时 | < 1 min（不含 rclone 启动） |
| NFR-3 | 内存占用 | < 200 MB（20 万文件） |
| NFR-4 | 数据库大小 | 20 万文件 < 200 MB |
| NFR-5 | 正常运行远端请求 | 0 次全树 PROPFIND；只有待传文件的 HEAD/PUT |
| NFR-6 | 上传带宽 | 严格遵守 bwlimit / 预算 |
| NFR-7 | 幂等性 | 任意中断后重跑不产生重复上传 |
| NFR-8 | 可观测性 | 每次运行有摘要、退出码、日志 |
| NFR-9 | 安全性 | 不泄露凭据；不写源；默认不删远端 |
| NFR-10 | 可维护性 | 单文件/少量模块；无第三方依赖；有测试 |

---

## 7. 数据模型（参考）

```sql
PRAGMA journal_mode=WAL;

CREATE TABLE source (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  local_root TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE destination (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  remote TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE source_dest (
  source_id INTEGER NOT NULL,
  dest_id INTEGER NOT NULL,
  remote_base TEXT NOT NULL,
  PRIMARY KEY (source_id, dest_id)
);

CREATE TABLE file (
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL,
  rel_path TEXT NOT NULL,
  size INTEGER NOT NULL,
  mtime_ns INTEGER NOT NULL,
  inode INTEGER,
  hash TEXT,
  first_seen INTEGER NOT NULL,
  last_seen INTEGER NOT NULL,
  UNIQUE (source_id, rel_path)
);

CREATE TABLE upload (
  file_id INTEGER NOT NULL,
  dest_id INTEGER NOT NULL,
  size INTEGER NOT NULL,
  mtime_ns INTEGER NOT NULL,
  uploaded_at INTEGER,
  status TEXT NOT NULL DEFAULT 'pending', -- pending|ok|error|missing
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  PRIMARY KEY (file_id, dest_id)
);

CREATE TABLE run (
  id INTEGER PRIMARY KEY,
  started_at INTEGER NOT NULL,
  finished_at INTEGER,
  status TEXT NOT NULL,
  scanned INTEGER NOT NULL DEFAULT 0,
  new_count INTEGER NOT NULL DEFAULT 0,
  changed_count INTEGER NOT NULL DEFAULT 0,
  missing_count INTEGER NOT NULL DEFAULT 0,
  uploaded_count INTEGER NOT NULL DEFAULT 0,
  uploaded_bytes INTEGER NOT NULL DEFAULT 0,
  error_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE run_dest (
  run_id INTEGER NOT NULL,
  dest_id INTEGER NOT NULL,
  planned INTEGER NOT NULL DEFAULT 0,
  uploaded INTEGER NOT NULL DEFAULT 0,
  failed INTEGER NOT NULL DEFAULT 0,
  bytes INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (run_id, dest_id)
);
```

说明：

- `upload.status=missing` 表示本地已删除但远端保留。
- `upload.size/mtime_ns` 是“上传时”的本地值，用于判断文件是否在上传后又被修改。
- `hash` 可选，仅对 mtime 变化且 size 相同的文件计算。

---

## 8. 配置示例（JSON）

> NAS 实测 Python 3.8.15，无 `tomllib`，因此 v1 使用 JSON。若以后升级到 Python 3.11+，可以再增加 TOML 支持。

```json
{
  "general": {
    "db": "/volume1/backup/sync-scanner/state.db",
    "log_dir": "/volume1/backup/sync-scanner/logs",
    "lock": "/volume1/backup/sync-scanner/lock",
    "rclone": "/volume1/backup/sync-scanner/bin/rclone",
    "rclone_config": "/volume1/backup/sync-scanner/rclone.conf",
    "bwlimit": "2M",
    "transfers": 1,
    "checkers": 2,
    "tpslimit": 0.5,
    "max_transfer": "20G",
    "max_duration": "4h",
    "stale_lock_seconds": 21600,
    "log_keep": 30
  },
  "sources": [
    {
      "name": "homes",
      "root": "/volume1/homes",
      "exclude": ["@eaDir", "#recycle", "@tmp", "@synoconfd", ".stfolder"]
    },
    {
      "name": "sharephoto",
      "root": "/volume1/sharephoto",
      "exclude": ["@eaDir", "#recycle", "@tmp", "@synoconfd", ".stfolder"]
    }
  ],
  "destinations": [
    {
      "name": "115",
      "remote": "openlist",
      "bwlimit": "2M",
      "maps": [
        { "source": "homes", "remote_base": "/115_open/disk/Synology/DSM" },
        { "source": "sharephoto", "remote_base": "/115_open/disk/Synology/DSM_SharePhoto" }
      ]
    },
    {
      "name": "aliyun",
      "remote": "aliyun",
      "bwlimit": "2M",
      "maps": [
        { "source": "homes", "remote_base": "/Backup/DSM" },
        { "source": "sharephoto", "remote_base": "/Backup/DSM_SharePhoto" }
      ]
    }
  ]
}
```

注意：

- 115 的 rclone `url` 已包含 `/dav`，所以 `remote_base` **不再写 `/dav`**。
- `max_transfer` / `max_duration` 是**单次运行**的硬预算；达到后优雅停止，剩余留到下一轮。
- `exclude` 使用 glob；默认只放 DSM 系统目录，不要默认排除用户数据。

rclone.conf 示例（由用户手动创建，权限 600，不要提交到仓库）：

```ini
[openlist]
type = webdav
url = http://192.0.2.10:5244/dav
vendor = other
user = <user>
pass = <obscured>

[aliyun]
type = webdav
url = http://192.0.2.10:8083
vendor = other
user = <user>
pass = <obscured>
```

---

## 9. CLI 规范

```
sync-scanner [-c CONFIG] <command> [options]

命令：
  init       创建数据库和目录结构
  adopt      首次接管：从 Cloud Sync 数据库 / 远端清单 / 本地假定建立初始状态（不上传）
    --dest NAME            只处理指定目的地
    --mode cloud-sync|remote|assume   默认 cloud-sync（不可用时回落 remote）
    --cloudsync-dir DIR    Cloud Sync 数据目录，默认 /volume1/@cloudsync
    --sample N             assume 模式的抽样校验数量，默认 200
    --dry-run              只统计，不写数据库
  scan       只扫描本地并更新文件元数据（不比较、不上传）
  plan       预演：输出每个目的地的待传数量和字节数（只读）
    --dest NAME
    --json
    --limit N              只显示前 N 个路径
  run        执行上传
    --dest NAME            只处理指定目的地
    --max-transfer SIZE    覆盖配置
    --max-duration DUR     覆盖配置
    --dry-run              等价于 plan
  parity     路径映射抽样校验
    --dest NAME
    --sample N             默认 200
  verify     上传结果校验
    --dest NAME
    --sample N             默认 100
    --download M           下载 M 个文件并比较哈希，默认 0
  status     查看上次运行、待传、失败、missing 统计
```

约定：

- 所有命令都支持 `-c/--config`。
- 所有命令默认返回上文的退出码。
- `--json` 输出必须是单行或多行合法 JSON，便于脚本消费。
- 任何命令都不应修改源文件。

---

## 10. rclone 调用规范

### 10.1 清单文件

- 每个 destination 一个 `files-from` 文件。
- 使用 `--files-from-raw`：一行一个路径，不做 glob 解释。
- 路径为相对于 source 根的 rel_path（例如 `alice/Photos/a.jpg`）。
- 不支持含换行符的文件名（v1 限制，遇到时记录错误并跳过）。

### 10.2 必需参数

```bash
rclone copy "<local_root>" "<remote>:<remote_base>" \
  --files-from-raw "<list>" \
  --no-traverse \
  --transfers 1 --checkers 2 \
  --tpslimit 0.5 --tpslimit-burst 1 \
  --bwlimit 2M \
  --retries 3 --low-level-retries 5 \
  --timeout 5m --contimeout 30s \
  --use-json-log --log-level INFO \
  --log-file "<logfile>"
```

**不要给 `run` 加 `--size-only` 或 `--ignore-times`，也不要依赖 rclone 默认比较来判断“已上传”：**

- 实测 `event_info.mtime` 与本地 `local_mtime` 的不一致率约 **99.7%**（§1.7）。WebDAV 不保留原文件 mtime，rclone 默认的 size+mtime 比较会把几乎所有文件判为“已变化”，从而全量重传。
- 因此“是否已上传”只能由本地 manifest 决定；manifest 算出需要上传的清单后，rclone 只负责执行。
- `--size-only` 会跳过“size 相同但内容已变”的文件，和 manifest 的判定冲突，**不得用于 `run`**。
- `--size-only` 只允许用于 `verify`、`adopt --dry-run`、人工排障这类“远端对照”场景。
- 同理，`--ignore-times` 会让 rclone 无条件重传，**任何情况下都不得使用**。

### 10.3 结果确认

优先级：

1. 解析 JSON 日志中的成功记录（`Copied`/`Moved`）；
2. 对每个文件执行 `rclone lsjson --stat "<remote>:<path>"`，比较 size。

无论采用哪种，**只有确认成功才写 `upload.status='ok'`**。

### 10.4 预算

- `--max-transfer` 对应 `max_transfer`。
- `--max-duration` 对应 `max_duration`。
- 需测试当前 rclone 版本在达到预算时的退出码，并在文档中记录；工具应把“预算用尽”识别为部分成功（退出码 8）。

### 10.5 rclone 版本

- 建议 >= 1.65。
- 在 README 中记录实际版本；升级后必须重跑集成测试（JSON 日志格式、退出码可能变化）。

---

## 11. 边缘情况

| 场景 | 期望行为 |
|---|---|
| 源目录不存在/未挂载 | 致命错误，退出 4；不得把文件判为 missing |
| 权限不足读某个文件 | 记录错误，继续其他文件；该文件下一轮重试 |
| 文件在上传过程中被修改 | 上传后重新 stat；若变化，不标记 ok，下一轮重传 |
| 文件名含中文/空格/引号 | 正常支持；使用 `--files-from-raw` |
| 文件名含换行符 | 记录并跳过，日志警告 |
| 符号链接 | 默认跳过并记录；不跟随 |
| 硬链接 | 按路径分别处理，不特殊去重 |
| 大小写冲突（`A.jpg` / `a.jpg`） | 记录警告；云端可能不区分大小写 |
| 0 字节文件 | 正常上传 |
| 文件数极多（>100 万） | 扫描仍应可行；日志警告；可分批 |
| 数据库损坏 | 报错退出 4；禁止自动重建 |
| 锁文件残留 | 超过 `stale_lock_seconds` 可接管 |
| 一个目的地凭据失效 | 该目的地失败，另一个继续；失败文件保持 pending |
| 云端文件被外部删除 | 默认不感知；`verify` 可抽样发现；不自动重传，除非本地文件变化 |
| 115 返回 423/409 | rclone 重试；仍失败则保持 pending，下一轮继续；低并发 |
| 预算用尽 | 优雅停止，退出 8，剩余 pending |
| 本地文件被删除后重新出现 | 若 size/mtime 与 manifest 相同，视为已上传；否则重传 |
| 时钟回拨/时区变化 | 使用 `st_mtime_ns`，不依赖本地时间戳字符串 |

---

## 12. 验收标准与测试计划

### 12.1 验收标准

| 编号 | 标准 |
|---|---|
| AC-1 | adopt 后，plan 显示 0 个待传文件（除本地新增） |
| AC-1a | `adopt --mode cloud-sync` 后，登记的已上传文件数与 Cloud Sync 索引一致；索引未覆盖到的目录被正确判为 pending |
| AC-1b | `adopt` 全程无任何网络上传；Cloud Sync DB 只读打开，退出后原库 mtime/内容不变 |
| AC-2 | 首次 run 上传 0 字节（在 parity 100% 的前提下） |
| AC-3 | 连续两次 run，第二次上传 0 文件、0 字节 |
| AC-4 | 修改 1 个文件后，plan 显示 1；run 后远端 size 一致，manifest 标记 ok |
| AC-5 | 重启 NAS 后 run：无递归 PROPFIND；无变化时上传 0 |
| AC-6 | 上传中 kill -9；重跑只补传未完成文件，无重复 |
| AC-7 | 一个 destination 凭据错误时，另一个成功；失败文件下一轮重试 |
| AC-8 | keep 目的地本地删除后远端仍在，status 显示 missing；delete 目的地删除后显示 deleted |
| AC-9 | 重命名后新路径上传；keep 目的地保留旧远端，delete 目的地上传成功后删除旧路径 |
| AC-10 | 带宽限制生效（实测不超过配置值） |
| AC-11 | 预算用尽时停止，退出 8，剩余 pending |
| AC-12 | 日志不含密码；rclone.conf 权限 600 |
| AC-13 | verify 抽样全部通过；下载校验哈希一致 |
| AC-14 | 排除规则生效，`@eaDir` 等不进入清单 |
| AC-15 | 20 万文件扫描 < 2 分钟（warm） |

### 12.2 测试方法

- 单元测试：扫描/差异/路径映射/配置解析/状态机。
- 集成测试：本地启动 `rclone serve webdav` 作为假远端，跑完整流程。
- 真实环境灰度：
  1. 选一个小目录（例如 `zhaojing/Photos` 的一个子目录）；
  2. adopt + parity + plan；
  3. 修改/新增/删除各一个文件；
  4. run + verify；
  5. 再扩大到 `SynologyDrive`；
  6. 最后全量。
- 重启测试：重启 NAS 后执行 run，检查 rclone 参数和 OpenList 访问日志，确认没有全树 PROPFIND。

---

## 13. 分阶段实施

### Phase 0：只读原型（1 天）

- 配置解析、扫描、manifest、plan、parity。
- 不实现上传。
- 输出“如果今天运行会传哪些文件”。
- 与 Cloud Sync 实际上传记录对比一周。

### Phase 1：单目的地可用（1–2 天）

- 实现 run（只到 115）。
- JSON 日志解析/远端 size 确认。
- 锁、退出码、日志。
- 小目录验证。

### Phase 2：双目的地 + 运维（1 天）

- 第二目的地。
- 预算、限速、通知钩子。
- 状态查询、文档。

### Phase 3：灰度与切换（1–2 周，主要是观察）

- 扩大目录范围。
- 与 Cloud Sync 并行对比（Cloud Sync 暂停写入或只读）。
- 恢复演练。
- 全量切换；保留 Cloud Sync 任务作为回退，确认稳定后再删除。

### Phase 4（可选）

- hash 校验、重命名检测、`_deleted` 归档、版本历史。

---

## 14. 风险与未决问题

### 14.1 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| `remote_base` 映射错误 | 全部文件被当新文件重传 | parity 100% 后才允许 run；小目录灰度 |
| rclone/OpenList 423/409/超时 | 部分文件失败 | 低并发、重试、pending 机制、日志告警 |
| 纯 WebDAV 无 mtime | 不能用远端时间判断变化 | 本地 manifest + 上传后 size 确认 |
| 云端文件被外部移动/删除 | 本地不变时无法感知 | 定期 `verify` 抽样；文档声明限制 |
| 脚本 bug 误标 ok | 备份缺失 | 上传后 size 确认；恢复演练；保留 Cloud Sync 回退 |
| 单盘故障导致 manifest 丢失 | 需要重建索引，可能重传 | manifest 可重建（只读列远端）；备份数据本身在云端 |
| ISP 再次限速 | 断网/封禁 | bwlimit、max_transfer、串行目的地、错峰 |
| Python/rclone 升级 | 行为变化 | 固定版本；升级后跑集成测试 |

### 14.2 已确认的环境结论

- **远端映射**来自 Cloud Sync 的 `session_table.server_folder_path`；WebDAV URL 已含路径前缀时，`remote_base` 不能再重复该前缀。
- **Python 3.8** 没有 `tomllib` → 用 JSON 配置，仅标准库。
- **rclone 未预装** → 放 linux-amd64 静态二进制，固定版本。
- **Cloud Sync 在切换期间禁用**；本工具不修改它的任务。
- **限速语义**：Cloud Sync 的 `max_upload_speed` 是单文件速率，不是总带宽；新工具必须用聚合 `--bwlimit`。
- **历史上传量** 约 0.2–5 GiB/天，用来反推每日预算；空闲时几乎没有上行。
- **Cloud Sync 索引可直接接管**：`session/<id>/event-db.sqlite` 的 `event_info` 含 `path / file_type / local_mtime / local_file_size / file_size / mtime`；抽样与磁盘 `stat` 完全一致。可用于 `adopt --mode cloud-sync`，全程不联网、不上传。
- **各目的地可接管数量不同**：不同网盘的 Cloud Sync 会话覆盖的文件集合可以不一样，接管后必须逐目的地核对 plan，不能假设三份副本一致。
- **被中断的会话会少一段**：中断点之后目录未被索引，接管后会判为 pending；这是真实缺失，需要人工决定补传或排除。
- **纯 WebDAV 连接通常没有远端索引**：`server_info` 常为 0 行，远端清单只能靠 `event_info.file_size` 或重新列举。
- **远端 mtime 不可靠**：不一致率通常在 99% 以上，因此不能用 rclone 默认的 size+mtime 比较判断“已上传”，必须由本地 manifest 决定。

### 14.3 仍需决定（部署时按实际情况选择）

1. **每日上传预算**：建议先设 `bwlimit=2M`、`max_transfer=20G`；最终值要结合宽带套餐和运营商阈值。
2. **是否保留两份全量副本**，还是“一份全量 + 关键数据第二份”（后者能砍掉一半上行）。
3. **只下载方向的目录是否备份**：v1 建议不备（语义不同，且通常已有本地来源）。
4. **是否需要版本历史**（防误删/勒索）：v1 默认无；需要的话加 `_versions/` 会占用额外云空间。
5. **失败通知**：Telegram、邮件还是 DSM 通知。
6. **Cloud Sync 切换后**：暂停还是删除？保留多久作为回退。
7. **重命名**：是否接受“新路径上传、旧远端保留”；v1 默认接受。
8. **运行位置**：NAS（Python 3.8 足够）还是常开的另一台主机（网络挂载源）。v1 建议 NAS。
9. **接管后发现的真实缺口**（某个从未传完的大目录）：补传，还是从该目的地排除、只保留在另一份副本？如果决定不补传，需要 destination 级别的排除规则（当前配置只有 source 级别 `exclude`）。

---

## 15. 附录：调查方法

原始证据（会话号、目录计数、时间戳、文件数与字节数）来自具体部署，未收入本仓库，以免泄露个人环境信息。要在一台新机器上复现同样的结论，方法如下：

### 15.1 Cloud Sync 启动扫描

日志：`/volume1/@appdata/CloudSync/log/synocloudsync.log.2.xz`、`.log.1`。解压后按会话统计 `rescaning directory` 的第一条和最后一条时间戳，与开机时间对照；同时统计同一时段的 WebDAV 上传 URL 数量，可以确认“启动扫描不重传，但会逐目录列举远端”。

### 15.2 本地遍历性能

```bash
time find /volume1/homes -xdev -not -path "*/@eaDir*" >/dev/null
```

### 15.3 文件计数

```bash
find /volume1/homes -xdev -not -path "*/@eaDir*" | wc -l
find /volume1/sharephoto -xdev -not -path "*/@eaDir*" | wc -l
```

### 15.4 启动扫描不重传

取开机扫描前后两个时间段的 WebDAV 请求 URL 集合，交集应为空。

### 15.5 外部资料

- rclone WebDAV 文档（Plain WebDAV 不支持 modified times）：
  https://rclone.org/webdav/
- rclone 论坛：WebDAV change detection 基于 size、modtime 不保留：
  https://forum.rclone.org/t/direct-nfs-or-rclone-through-webdav/43663/3
- rclone WebDAV 大量文件性能（无 fast-list，逐目录 PROPFIND）：
  https://forum.rclone.org/t/webdav-mount-extremely-slow-when-file-list-grows-in-a-directory/35527
- OpenList + rclone 实践（`--transfers 1 --tpslimit 0.5 --ignore-existing`）：
  https://www.xrgzs.top/posts/openlist-sync.html
- AList #8325（rclone → 115 经 WebDAV 的 423/timeout，未修复）：
  https://github.com/AlistGo/alist/issues/8325
- OpenList #1072（WebDAV 权限）：
  https://github.com/OpenListTeam/OpenList/issues/1072
- Kopia + OpenList 实践（405 时加 `--parallel=1`）：
  https://findblog.net/go?id=25423
- Synology Hyper Backup 目标列表（无 WebDAV）：
  https://www.synology.com/zh-tw/dsm/7.4/software_spec/hyper_backup
- Synology Cloud Sync 帮助（方向/一致性检查/数据库位置）：
  https://kb.synology.com/zh-cn/DSM/help/CloudSync/cloudsync

---

## 16. 明确不采用的方案（避免重复讨论）

1. **Kopia / restic / Duplicati**：仓库格式无法接管现有明文文件，首次必须全量上传全部数据；备份到两个云就是两倍上行，违反“不能大批量上传”的硬约束。
2. **rclone 单独使用**：没有持久索引，每次仍列远端；纯 WebDAV 的 mtime 不可靠，`--size-only` 会漏同尺寸修改。
3. **Cloud Sync 改仅上传**：实测无效，上传方向仍会逐目录对账。
4. **Cloud Sync + 只取消每日重启**：只能减少频率，不能解决任意一次重启。
5. **Hyper Backup**：不支持 WebDAV 目标。
6. **Syncthing**：不能对接 WebDAV；且同样在启动时做 initial scan。
7. **把 Cloud Sync 跑在常开 VDSM 上**：许可证、NFS 挂载可靠性、空目录误判风险，均不推荐。
8. **修改 Cloud Sync 的 event-db 绕过扫描**：不受支持，升级即失效，可能触发全量重传。

---

## 17. 已确认扩展：每日轮换与异常变更保护

用户确认采用每日轮换和异常变化暂停，暂不考虑快照或历史版本。扩展于程序 0.2.0 实现，替代 §14.3 中关于副本数量和本次是否实现版本历史的待定项。

1. **独立记账**：同一源可映射到三个及更多目的地；是否已备份必须按源文件、目的地和映射身份判断，不同目的地已有文件集合可以不同。
2. **每日轮换**：默认 run/plan 每天只选一个目的地，按固定起始日期、UTC 时差和配置顺序计算，循环 A → B → C → A。同一天重试和重启不切换，漏跑不补跑，失败不回退到其他目的地。维护命令默认覆盖全部目的地，显式 --dest 可手动选择。
3. **异常阻断**：在远端操作前比较所有配置源与可信元数据基准。原有文件修改或消失超过绝对数量阈值，或达到最小数量且超过比例阈值时，暂停整个 run；纯新增不单独触发。缺少可信基准或无法完整扫描同样禁止上传。
4. **持续暂停**：run 触发后写入持久暂停，退出 5。跨天、跨目的地、重启、普通扫描、重新接管、提高阈值或关闭开关均不能清除已有暂停；plan/dry-run 不写入暂停。
5. **显式恢复**：人工核对当前变更后，使用最近预演或暂停运行的令牌执行 approve-changes。重新扫描并校验令牌，接受当前元数据并清除暂停；不上传、不改变目的地成功记录、不绕过接管门禁。扫描不完整或令牌失效时拒绝批准。
6. **基准与兼容**：保护基准独立于普通扫描与上传状态。首次成功接管、完整成功运行或显式批准可建立/更新基准；失败和预算中止不推进基准。旧账本迁移保留上传记录；旧配置不含新功能块时保留原行为，示例配置启用两项功能。
7. **范围限制**：仅保存一份元数据基准，无文件内容快照、历史版本和自动删除。元数据不变或低于阈值的损坏不保证识别。

新增验收：三个目的地已有文件不同仍各自正确补传；跨月和时区午夜正确轮换；触发后远端零调用且第二天仍暂停；批准后只有当天目的地上传，其他目的地待传记录保留；旧账本只读预演及迁移不丢记录。

## 18. 已确认扩展：持久重试、共享 OpenList 和部署准备

扩展于程序 0.3.0 实现。用户要求网盘上传失败后递增间隔重试，达到上限停止，并补充高优先级上线能力。用户另确认部分网盘共享 OpenList 地址、端口和账号，仅挂载路径不同。

1. **持久重试**：按文件当前 size/mtime 和目的地映射保存失败计数、下次时间与停止标记。可配置首次间隔、倍数、最大间隔、随机增量和最大尝试次数（包含首次）。默认示例最多 6 次，基础间隔 1、2、4、8、16 分钟，最多增加 20%，单次上限 1 小时。重启和手动运行不能清零或绕过冷却；达到上限后只有显式重置或新的文件版本取得新额度。
2. **故障隔离**：明确认证/访问限制与容量不足停止该目的地，文件过大停止该文件；限流、临时服务和网络故障进入目的地冷却，避免后续批次继续请求。无法识别的错误仍有限退避。rclone 普通日志能明确提供 Retry-After 时遵守它，未提供时不能承诺按其限额等待。部分成功只重试失败文件。
3. **窗口约束**：等待和重试共享最初的流量、时长和目的地预算，开启轮换时不跨当天午夜继续重试。等待后重扫并检查异常保护。预算截止和本地变化不消耗网盘失败额度；崩溃时保留预留计数，有明确成功日志可恢复成功。
4. **人工恢复与可见性**：plan/status/摘要显示等待、停止、次数、原因及下次时间；`retry-reset --dest NAME` 或 `--all` 只重置重试状态，不上传、不改变成功记录、不解除异常暂停。停止目的地的状态统计须覆盖尚未执行过的待传文件。
5. **共享 OpenList**：多个 destination 的 remote 可相同，name 必须唯一、remote_base 各指向对应挂载路径。所有成功、接管、轮换和重试状态独立于 IP/账号去重。改路径使旧映射审批失效；同一 remote 的相同或嵌套跨目的地路径应报错。
6. **已有集合不同**：remote adopt 没有有效 parity 时，先读该目标清单，再从本地/远端共有的同路径同尺寸文件中抽样校验。样本须非空且全部通过；各目的地缺少的文件仍待传。无共同样本不可视为映射已验证，assume 模式不放松已有门禁。
7. **上线准备**：提供离线只读 doctor 检查 Python/SQLite、安全扫描接口、rclone 版本、凭据权限、remote 定义和目录权限；提供不含生产配置/凭据/账本的源码发布包和 SHA-256 清单，以及升级、灰度运行、DSM 单任务调度和恢复文档。旧配置默认不启用新重试策略，schema 1/2 自动增量迁移到 3，保留原状态。

新增验收：真实本地 WebDAV 注入 503/429 并观察递增时间、上限跨进程持久化与手动恢复；共享一个 remote 的三条路径各自接管和轮换，一条路径 403 不影响其余路径；plan/dry-run/doctor 无状态写入；旧账本兼容；在可用 Python 3.8 构建实际执行测试并单独记录 NAS 实机待验项。仍不实现快照和历史版本。

## 19. 已确认扩展：轻量状态、记录与配置页面

用户要求评估并实现资源占用较低的小页面，便于查看状态、记录和配置。扩展于 0.4.0 实现，取代原 v1 对 Web UI 的范围排除。

1. **独立可选服务**：Python 3.8 标准库 HTTP 服务与原生静态页面，无额外运行依赖。只在有人查看时读取状态；页面停止不影响每日备份。
2. **状态和记录**：按目的地及远端路径展示独立数量、轮换、冷却和停止状态；任务运行时可读取阶段及最近一批传输信息；提供最近运行摘要和有限文件事件。
3. **资源上限**：15 秒可见页面轮询，后台暂停；账本按变化缓存并至少间隔 60 秒重算，查询约 5 秒超时；历史最多 50 条，日志每次只读末尾 64 KiB / 40 条事件；不扫描源目录、不访问网盘。
4. **配置编辑**：仅开放限速、预算、轮换、重试和异常保护参数。使用原有严格校验、配置版本冲突检查、运行锁、原子替换及一份旧配置备份。运行中禁止保存，路径和凭据通过原有本地流程管理。
5. **访问控制**：默认只监听本机，启用独立随机口令、有限期会话与请求来源检查；可显式绑定局域网 IPv4，支持只读启动模式。不提供上传触发或保护解除接口。

验收包括上传占锁时仍可读取进度、共享 OpenList 路径统计独立、无源扫描和远端操作、缓存与日志上限、非法/冲突/运行中配置拒绝、登录与跨站保护、桌面和手机实际交互，以及大账本下的本机资源测量。NAS 端资源和服务自启动由部署灰度确认。
