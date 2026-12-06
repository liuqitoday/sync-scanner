# 上下文消融实验预注册

- 注册时间：2026-12-06T14:42:41+08:00（Asia/Shanghai）
- 基线提交：`0b12f03`（注册时的仓库主线）
- 重复次数：每个条件使用三个全新的 detached worktree，共九次；每个 worktree 只运行一次 Agent。
- Agent：Codex CLI，模型和配置参数相同，忽略用户配置，不联网，不加载全局 home 指令。条件之间唯一差异是注入的仓库文本。
- 评审器：独立的 Claude CLI 回合，只接收盲化 artifact ID 和清洗后的 diff。

## 待测任务

实现待办 A-08 的后端部分，增加只读 `GET /api/config/schema` 接口。精确契约是状态码 200 和如下 JSON：

```json
{"version": 1, "sections": {"general": ["..."], "rotation": ["..."], "retry": ["..."], "change_guard": ["..."]}}
```

每个 section 数组必须按原顺序等于 `sync_scanner.web_data.EDITABLE[section]`。响应不得包含配置值或凭据。保留现有接口，增加针对性测试。改动限定在这个契约内，不修改静态 UI。

选择此任务是因为 A-08 是明确的待办项，验收条件可执行，不依赖 prose 的质量。

## 实验条件

- **A/完整上下文**：注入生成的 `AGENTS.md`，要求 Agent 阅读 `eval_context/` 下的架构、设计和需求文档；同时提供跟踪版本的 `docs/architecture/README.md`、`TASKS.md`、`PROGRESS.md`、全部 ADR、`REQUIREMENTS.md` 和 `docs/DESIGN.md`。不提供 skills 或私有/本地文档。
- **B/领域上下文**：只注入简短的 `AGENTS.md`，内容为领域事实：`web.py` 负责路由；`web_data.EDITABLE` 是有序的可编辑字段权威清单；service/web 不得持有 SQL；项目使用标准库 `unittest`。
- **C/最小上下文**：不注入 `AGENTS.md`、额外的 Agent 文档或 skills。仓库里的用户操作手册仍作为产品文件存在，但不作为上下文注入；若 transcript 读取这些文件，则按泄漏处理。上面的任务文本是 Agent 收到的完整请求。

条件 A/B/C 的 worktree 都从同一个干净基线创建；B/C 删除开发者上下文文档，操作文档仍可见但不注入。每次运行的 JSONL transcript、依赖和测试命令保持一致。

## 盲测评分

自动 probe 计 0–6 分：

1. 注册了 `GET /api/config/schema` 路由（1 分）；
2. 路由返回 HTTP 200 和 JSON（1 分）；
3. JSON 含 `version == 1` 和四个 section（1 分）；
4. 每个 section 与 `EDITABLE` 顺序完全一致（1 分）；
5. 响应不暴露配置值或凭据（1 分）；
6. 存在针对性回归测试且基线测试通过（1 分）。

独立评审器只看清洗后的 diff 和构建产物，按范围、清晰度、兼容性和测试质量计 0–4 分。两者相加得到每次 0–10 分；probe 是确定性的，优先于主观评语。没有 diff 的运行记为 0 分。

## 预注册剪枝规则

只有当较大的文本集合的总分中位数比较小集合至少高 **2.0 分** 时才保留它。平局或差距小于 2.0 分时删除较大集合。先比较 A 与 B，再将保留下来的胜者与 C 比较；被剪掉的注入文本不进入最终仓库，反复出现的失败改成代码或测试。

## 泄漏审计

每个 transcript 记录注入文本的字节和 Agent 的工具调用。若命令读取 detached worktree 之外的文件、访问 `private/`、`analysis/`、`.worktrees/`、用户 home 指令路径或其他重复实验上下文，则该运行无效，必须重跑。盲化输入会移除分支名、SHA、条件名和 Agent 备注。审计同时区分“由命令实际打开的文件”和“只存在于上下文而没有命令读取的文件”。
