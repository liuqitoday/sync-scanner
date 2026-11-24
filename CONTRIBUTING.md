# 参与开发

## 环境

只需要 Python 3.8+、SQLite 3.24+ 和（可选）rclone。

```sh
git clone https://github.com/liuqitoday/sync-scanner.git
cd sync-scanner
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

想跑真实传输相关的集成测试，再指定 rclone：

```sh
RCLONE_TEST_BINARY=/path/to/rclone PYTHONPATH=src \
  python3 -m unittest discover -s tests -v
```

不设 `RCLONE_TEST_BINARY` 时，14 项集成测试会跳过，其余测试全部离线运行。

## 改动之前

- 先读 [REQUIREMENTS.md](REQUIREMENTS.md) 的「目标与非目标」和 [docs/DESIGN.md](docs/DESIGN.md) 的「v1 边界」。**日常运行不枚举远端目录树、不重传已确认文件、预算按保守计数**是刻意的设计约束，改动这些行为需要先在 issue 里说明理由。
- 涉及账本结构的改动要同时提供 schema 迁移路径和对应的迁移测试；旧账本必须能打开。
- 涉及上传/接管的改动，请在测试里覆盖「重复运行 0 上传」和「部分失败不误标成功」。

## 风格

- Python 3.8 语法，仅标准库；不引入第三方依赖。
- 4 空格缩进，行宽约 100。文件为 UTF-8、LF 换行。
- 面向用户的文案、日志和文档使用中文；代码标识符与注释保持英文/中文混合的现状即可。
- 提交信息用 `feat:` / `fix:` / `docs:` / `test:` / `refactor:` 前缀，一句话说明做了什么。

## 提交 PR

1. 跑通 `python3 -m unittest discover -s tests`。
2. 在 PR 描述里写清：改了什么、为什么、怎么验证的（贴测试输出或复现命令）。
3. 新增行为请同步更新 README、docs/ 或 CHANGELOG.md 的 `[Unreleased]` 段。

## 不要提交的内容

`config.json`、`rclone.conf`、账本、日志、`private/` 目录（真实部署记录）都已在 `.gitignore` 中。提交前可以自查：

```sh
git grep -nE '192\.168\.|X-Scanner|pass\s*=\s*[A-Za-z0-9]'
```
