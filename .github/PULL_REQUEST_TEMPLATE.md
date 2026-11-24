## 改了什么

<!-- 简述改动范围，涉及的命令/配置项 -->

## 为什么

<!-- 关联 issue；如果改变了「不枚举远端 / 不重传 / 保守预算」等约束，请说明理由 -->

## 怎么验证的

<!-- 测试命令与结果；涉及真实传输的贴关键日志片段（先删掉真实路径与凭据） -->

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## 检查清单

- [ ] 没有提交 `config.json`、`rclone.conf`、账本、日志或 `private/`
- [ ] 新行为有对应测试；旧账本能正常打开
- [ ] 文档（README / docs/ / CHANGELOG 的 `[Unreleased]`）已同步
- [ ] Python 3.8 语法兼容，未引入第三方依赖
