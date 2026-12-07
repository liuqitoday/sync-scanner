# 安全说明

## 报告问题

请通过 GitHub 的私有报告渠道提交：仓库页面 **Security → Advisories → Report a vulnerability**。

请不要在公开 issue、讨论区或 PR 里披露未修复的漏洞细节。

报告里尽量包含：受影响版本、复现步骤、影响（例如能否读到未授权文件、能否绕过备份预算）、以及你建议的修复方向。

## 这个工具的威胁模型

sync-scanner 设计为在可信局域网内、由同一个系统用户运行的批处理工具，不是多租户服务：

- 它读取本机源目录、写入本机 SQLite 账本，调用 rclone 访问你自己配置的 WebDAV 目的地。
- 状态页面（`web`）只支持 IPv4 / localhost 直连，使用 HTTP 和口令登录，**不应当暴露到公网**；需要远程访问时用 SSH 隧道。
- 页面只能查看状态和修改白名单内的配置字段，不能触发上传、修改源/远端路径，也不能读取 rclone 凭据。
- 期望的文件权限：`config.json`、`rclone.conf`、`config.json.web-token` 为 600；账本所在目录不对其他用户开放。

不在范围内（按设计接受的风险）：

- 拥有运行用户权限的人可以修改配置、账本和源文件。
- rclone 及其连接的服务自身的漏洞；请向对应项目报告。
- 运行日志和状态页面可能包含文件名，但不包含密码或凭据。
- WebDAV 服务端不保留 mtime、不支持原子的远端事务，导致严格 exactly-once 无法实现；这一边界与其他不可测试的决策记录在[可执行契约](https://github.com/liuqitoday/sync-scanner/blob/main/docs/CONTRACTS.md)中。
