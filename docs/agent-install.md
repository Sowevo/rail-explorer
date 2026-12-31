# Rail Explorer · Agent 安装指南

1. 打开 [GitHub Releases](https://github.com/Sowevo/rail-explorer/releases)，选择编号最大的 `rail-preview-数字` 预发布版。
2. 从同一版本下载 `.whl` 和 `rail-explorer-skill.zip`，核对 GitHub 提供的 SHA-256。
3. 用 Python 3.10+ 创建并激活独立虚拟环境，用 pip 安装下载的 `.whl` 文件。
4. 将 ZIP 中的 `rail-explorer` 文件夹解压到当前 Agent 的 Skill 目录，阅读其中的 `SKILL.md`。
5. 运行以下命令，确认 CLI 和预览命令可用，地区清单包含 `china` 和 `japan`。向用户报告安装版本、路径和验证结果。

```sh
rail --help
rail preview --help
rail data list
```

无需 Docker。首次查询某个地区时，CLI 会自动下载对应数据库，安装时无需提前下载。
