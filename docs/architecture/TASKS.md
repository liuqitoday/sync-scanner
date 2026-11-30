# 架构优化任务池

状态：`todo` / `doing` / `done` / `blocked`。每项必须对应一个可独立验证的批次；产品决策或破坏性迁移标记 `blocked`，不阻塞其他独立任务。

| ID | 任务 | 价值 | 风险 | 状态 | 验收 |
| --- | --- | --- | --- | --- | --- |
| A-01 | 提取 `limits.py`，统一目的地覆盖键和有效值 | 页面/传输一致 | 低 | done | 单元测试 + 全量测试 |
| A-02 | 提取 `paths.py`，统一相对路径校验 | 安全规则唯一 | 低 | done | 路径边界测试 |
| A-03 | 提取 `identity.py`，统一 rclone 端点解析和映射指纹 | 解耦 db/retry | 中 | done | 指纹兼容测试 + 迁移测试 |
| A-04 | 提取 `diagnostics.py`，解耦 rclone 与 retry | 依赖倒置 | 低 | done | 错误分类测试 |
| A-05 | 拆分 `service.py` 为 plan/adopt/run/verify/status 工作流 | 局部性/可维护性 | 中高 | done | 全量工作流测试 |
| A-06 | 将 service/web 中的统计、抽样、缺失查询收拢到 Manifest | 数据访问边界 | 中 | done | 状态/计划/网页测试 |
| A-07 | 统一配置 JSON 解码与有效值计算 | 单一配置源 | 低 | done | `decode_config`、`limits`、页面契约测试 |
| A-16 | 提取 Dashboard ConfigStore（配置读取/保存/CAS 独立） | 页面边界 | 中 | todo | 配置保存/并发/回滚测试 |
| A-08 | 后端提供设置 schema，删除 app.js 字段清单重复 | UI 契约唯一 | 中 | blocked | API/UI 契约测试 |
| A-09 | 合并 `style.css` 两套主题层 | 设计系统唯一 | 中 | done | 截图/可访问性回归 |
| A-10 | 增加架构 AST 检查、API/静态资源契约测试 | 防回归 | 低 | done | CI 通过 |
| A-11 | 统一 Rclone 基础参数构造，消除 `_common`/`copy` 重复 | 参数一致性 | 低 | done | 参数契约测试 |
| A-12 | 清理文档/构建 allowlist 漂移 | 发布一致性 | 低 | done | 构建归档检查 |
| A-13 | 提取 `RunBudget` 纯预算对象 | 降低 transfer 分支 | 低 | done | 预算边界测试 + 全量测试 |
| A-14 | 收拢 adoption/change_guard/retry 的事务表 SQL 到专用 store | 数据访问边界 | 中高 | todo | 事务/回滚测试 + 全量测试 |
| A-15 | 将状态读模型从 Service 解耦，供页面直接复用 | 页面只读边界 | 低 | done | Web/状态测试 + 全量测试 |

## 待确认（产品/破坏性）

| ID | 事项 | 原因 | 状态 |
| --- | --- | --- | --- |
| P-01 | 是否将页面配置 schema 暴露为公共 API | 若第三方脚本依赖 `/api/config` 字段，需要版本化 | 待确认 |
| P-02 | 是否将重构分支合并回 `main` 并发布新版本 | 已由用户确认，合并并发布 0.4.7 | done |

## 完成定义

每个批次必须：行为测试通过；无新增循环依赖；旧实现已删除；文档/ADR 更新；独立 review 无阻塞发现；提交信息说明范围和验证结果。