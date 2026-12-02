# AI委员会

Windows 本地多模型协作桌面应用，支持方案讨论、审批、隔离实施、验收及恢复。可配置 Codex、DeepSeek Harness、Claude 和自定义成员。

## 运行

需要 Python 3.11+ 和 Git；使用相应成员时，还需安装对应 CLI 并自行配置凭据。

```powershell
python app.py
```

也可双击 `启动 AI委员会.cmd`。首次使用请运行环境检查，并在应用中设置成员。

## 测试

```powershell
python -X utf8 -B scripts/check_tests.py
```

本仓库仅提供程序、测试和示例。配置、密钥、聊天、运行记录、开发截图和个人实验不包含在发布版本中。
