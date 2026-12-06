# Agent 文本审计与上下文消融报告

本报告记录仓库基线 `0b12f03bde0391b6026b013f98cda69b083ab8a0` 的库存、自动化迁移和盲测结果。逐行声明库存保存在 [`evals/context_audit/inventory.json`](../context_audit/inventory.json)，实验预注册保存在 [`PREREG.md`](PREREG.md)，机器可重跑的评分器在 [`score.py`](score.py)。

## 结论

基线共有 20 个被 Git 跟踪的文档或规则文件，216,339 字节，1,468 条可审计声明。分类为“重复代码或类型”518 条、“可机械执行”618 条、“不可约判断”332 条。仓库没有 Agent 指令文件、`SKILL.md`、Cursor rule 或 skills 目录。

已删除的设计、需求、ADR 和过时架构快照共 105,372 字节；行为规则先迁移到架构测试、发布校验、仓库契约测试和 CI。保留下来的 [`docs/CONTRACTS.md`](../../docs/CONTRACTS.md) 只有六条测试无法替产品选择的决策。操作手册、变更历史和安全说明继续保留，因为它们是用户或运维接口。

预注册的九次有效运行全部通过确定性 probe。A（完整文本）和 B（领域文本）的总分中位数都是 10，C（最小文本）是 9。较大集合没有达到至少 2 分的优势，因此先删除 A，再删除 B，最终选择 C。这个结论只针对本次代表性 A-08 任务，不能证明任何未来任务都不需要领域资料。

## 1. 库存与声明分类

分类含义如下：

- **重复代码或类型**：行为已经由实现、类型或测试给出，删除 prose。
- **可机械执行**：迁移到编译器约束、lint、测试、CI 或发布校验，再删除重复 prose。
- **不可约判断**：产品取舍、风险边界或需要人工解释的历史，只保留简短句子。

下表是基线每个跟踪文件的字节数和逐条分类计数；完整声明含行号、原文哈希、负责测试和处置建议，见库存 JSON。

| 文件 | 字节 | 声明 | 重复 | 可机械执行 | 判断 | 基线处置 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `.editorconfig` | 241 | 3 | 0 | 3 | 0 | 保留机器配置，CI/仓库契约校验 |
| `.github/PULL_REQUEST_TEMPLATE.md` | 690 | 5 | 0 | 4 | 1 | 保留人工 PR 说明和安全提醒 |
| `.gitignore` | 557 | 27 | 0 | 8 | 19 | 保留机器规则，增加契约测试 |
| `CHANGELOG.md` | 9,764 | 53 | 25 | 27 | 1 | 保留历史记录 |
| `CONTRIBUTING.md` | 1,943 | 19 | 3 | 13 | 3 | 缩短流程说明，指向契约和 CI |
| `README.md` | 40,384 | 233 | 72 | 123 | 38 | 保留用户入口；移除已删文档链接 |
| `REQUIREMENTS.md` | 57,830 | 555 | 112 | 262 | 181 | 删除；实现和测试成为权威 |
| `SECURITY.md` | 1,576 | 12 | 5 | 5 | 2 | 保留安全边界，链接契约 |
| `docs/DEPLOYMENT.md` | 17,933 | 95 | 25 | 52 | 18 | 保留运维手册 |
| `docs/DESIGN.md` | 23,861 | 83 | 50 | 30 | 3 | 删除；行为由测试覆盖 |
| `docs/VALIDATION.md` | 25,947 | 140 | 55 | 65 | 20 | 保留验证记录，链接契约 |
| `docs/WEB.md` | 11,932 | 51 | 19 | 26 | 6 | 保留操作部分；删除过时 UI 规范段 |
| `docs/adr/0001-layered-modules.md` | 2,154 | 16 | 14 | 0 | 2 | 删除；架构矩阵和测试为准 |
| `docs/adr/0002-identity-and-diagnostics.md` | 1,620 | 13 | 10 | 0 | 3 | 删除；保留必要代码/测试 |
| `docs/adr/0003-service-workflows.md` | 1,911 | 13 | 11 | 0 | 2 | 删除 |
| `docs/adr/0004-single-css-theme.md` | 1,571 | 12 | 8 | 0 | 4 | 删除；token/对比度测试为准 |
| `docs/adr/0005-contrast-tokens.md` | 1,118 | 11 | 7 | 0 | 4 | 删除；对比度测试为准 |
| `docs/architecture/PROGRESS.md` | 4,345 | 27 | 24 | 0 | 3 | 删除过时进度快照 |
| `docs/architecture/README.md` | 8,075 | 76 | 60 | 0 | 16 | 删除；可执行导入矩阵为准 |
| `docs/architecture/TASKS.md` | 2,887 | 24 | 18 | 0 | 6 | 删除历史任务池 |
| **合计** | **216,339** | **1,468** | **518** | **618** | **332** | |

本机还有 5 个被 `.gitignore` 忽略的 Markdown 文件，共 48,717 字节（`analysis` 1 个、`private` 4 个）。库存只记录数量和大小，不写入路径或内容，避免把真实部署资料带入审计产物。

## 2. 自动化迁移与删除

- `tests/test_architecture.py` 现在直接维护模块导入矩阵、分层方向和 SQL/DDL 归属，不再读取架构 README。
- `scripts/build-release.py` 使用显式操作文件 allowlist，并拒绝 private、analysis、配置、凭据、数据库、日志、符号链接和缺失的运维文件。`tests/test_release_contract.py` 以变异式用例验证每个拒绝分支，并证明删掉设计文档后压缩包仍可用。
- `tests/test_repo_contracts.py` 检查 Python 3.8 AST、UTF-8、LF、尾随空白、最终换行、Markdown 相对链接和运行时输入的 `.gitignore` 保护；`.github/workflows/ci.yml` 已加入该套件。
- `docs/WEB.md` 删除了与当前 CSS 不一致的颜色、尺寸和视口规范；现有静态资源、token、对比度、HTML/JavaScript 关系由 `tests/test_web_contracts.py` 验证。
- 根文档的产品判断集中到 [`docs/CONTRACTS.md`](../../docs/CONTRACTS.md)，并把可执行规则指向其机器负责者。发布包当前含 69 个源码/操作文件，保留 `README.md`、`SECURITY.md`、`docs/DEPLOYMENT.md` 和 `docs/WEB.md`，不含开发者架构历史。

## 3. 盲测设计与有效性

C 条件只是不注入额外的 Agent 指令、skills 或开发者文档；用户操作手册仍作为仓库产品文件存在，但未被注入上下文。若 transcript 读取这些文件，审计器会将其视为条件泄漏。

预注册规则是：较大的文本集合只有在总分中位数至少高 2 分时才保留；否则删除较大集合。每个条件需要三个干净 detached worktree。A1 的第一次运行因 harness 忘记设置 `PYTHONPATH=src` 而导入失败，按预注册边界排除；修复 harness 后重新运行的 A1（artifact `e8021656b534`）才计入。其余八次和修正版 A1 均返回码 0、diff 检查通过、focused suite 通过，且 transcript 未发现跨 worktree 或用户路径泄漏。

自动 probe 的六项契约检查和独立 judge 的四项质量分相加为 10 分。judge 只接收清洗后的 diff 和构建产物；`diff.judge.patch` 已移除 index SHA、绝对路径、条件标签和实验备注。

| 条件 | 重复 1 | 重复 2 | 重复 3 | probe 中位数 | judge 中位数 | 总分中位数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A 完整文本 | 6+4=10 | 6+4=10 | 6+4=10 | 6 | 4 | **10** |
| B 领域文本 | 6+4=10 | 6+4=10 | 6+4=10 | 6 | 4 | **10** |
| C 最小文本 | 6+3=9 | 6+3=9 | 6+3=9 | 6 | 3 | **9** |

剪枝决定：A 对 B 的中位数差为 0.0，删除 A；保留下来的 B 对 C 只高 1.0，低于 2.0 阈值，删除 B，保留 C。完整机器 scorecard 在 [`SCORECARD.json`](SCORECARD.json)。

## 4. Transcript 文件读取审计

审计器只把 transcript 中命令字符串能证实的读取记为“打开”，不会把文件在 worktree 中存在误判为模型已经阅读，也不会声称能观测系统 prompt 内部的注意力。

- A 的 3 次有效运行合计覆盖了 `eval_context/` 下的 10 个文档：其中一次 transcript 明确命令读取了 9 个，另外两次读取了全部 10 个；一次通过 `rg --files` 加 `cat "$f"` 的 shell 展开读取，另一次直接 `cat` 全部文档。`AGENTS.md` 在 A 的两次 transcript 中没有命令读取，在一次 transcript 中被显式读取；它可能通过项目上下文注入，但 transcript 无法证明这一点。
- B 的 3 次都显式读取了 `AGENTS.md`，没有额外文档。
- C 没有注入文件，也没有额外文件读取。
- 仓库本身没有 skills、`SKILL.md` 或 Cursor rules，因此这些类别没有“从未打开的具体文件”；所有 A 文档至少在一次有效运行中打开，A 的 `AGENTS.md` 是唯一出现“存在但命令未读”的注入文件。

## 5. 哪些文本有帮助或伤害

九次运行的 probe 全部为 6/6，说明完整需求文本已经足以让三种条件正确注册路由、复用 `EDITABLE`、避免配置泄漏并添加回归测试。A 相对 B 没有任何可测收益；A/B 相对 C 各高 1 分，差异来自 judge 对测试厚度和可维护性的主观加分，仍小于预注册阈值。没有证据表明长架构文档改善了功能、边界或范围控制；它们只增加了需要读取的上下文。

被反复观察到的 C 条件问题是测试覆盖更薄，例如没有始终显式验证只读性或配置值不泄漏。这类问题已经由仓库中的 HTTP 契约测试和 probe 固化，不再通过增加 Agent prose 解决。

## 6. 最终验证与限制

- 本地完整套件：330 个测试通过，16 个需要 `RCLONE_TEST_BINARY` 的真实集成测试按预期跳过。
- `python3 -m compileall -q src tests scripts evals/context_ablation` 通过。
- `sh -n scripts/*.sh` 通过。
- 发布构建通过，生成 0.6.1 压缩包，含 69 个文件；必需操作文档存在，private/analysis、凭据、数据库和日志均未进入压缩包。
- `python3 scripts/context_audit.py --revision 0b12f03bde0391b6026b013f98cda69b083ab8a0` 可重建本报告引用的基线库存。

消融 harness 的 focused suite 采用确定性源码 probe，未把 live socket 权限或网络传输当作产品评分；完整本地测试仍覆盖 HTTP 处理器。Transcript 审计能发现命令级路径泄漏，无法证明模型是否真正注意到自动注入的 system prompt，因此“未命令读取”应理解为未观察到显式打开，不是注意力测量。
