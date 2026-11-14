# 贡献指南

欢迎 Issue 与 Pull Request。安全漏洞按 [SECURITY.md](SECURITY.md) 私密报告。

## 开发与验证

Fork 并克隆项目，在独立环境安装文字依赖。真实配置只写本机 `.env`；公开模板保持空密钥。语音按[独立文档](docs/VOICE_SETUP.md)配置。

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

测试用临时数据库和模拟模型，不需要真实 key，不应依赖付费请求、录音或真实用户数据。

## 修改原则

- 保持层职责清楚，避免无关重构与冗余依赖。
- 查询保留用户与角色过滤，删除需验证其他关系不受影响。
- 行为变化同步修改文档，明确网络请求和存储范围。
- Bug 修复补必要回归；不要用真实对话作公开测试数据。
- 运行人设在 `character_layer.py`，`personas/` 仅为设计说明。

## 提交前

```bash
git add .
python tools/check_release.py --staged
git diff --cached --stat
git diff --cached
```

确认没有真实凭据、`.env`、数据库、日志、录音或用户档案再提交。不要用 `git add -f` 绕过忽略规则。检查脚本只覆盖常见模式，不能替代人工检查或专业扫描。

PR 请说明问题触发方式、修改后行为、验证结果和未验证的外部环境。贡献沿用 Apache 2.0；不要加入无权再分发的代码、权重或素材。
