# Agent Capability Hub (ACH)

让不同 AI 助手共用同一份本地 Skill 和 Expert。助手接到任务时，能查找并取用合适的方法。

[中文口语、英文任务与本地别名](docs/task-matching.md) · [离线匹配评测](docs/SEMANTIC_RESOLVER_BENCHMARK.md) · [五分钟离线快速上手](docs/quickstart-offline.md)

**ACH v0.3.2 已正式发布。** 它支持本机中英文任务解析、显式点名、自定义别名与增量并发目录核验，不要求配置外部模型 API 或下载模型权重。常驻 MCP 启动时核验受管目录，并发热读与单条局部变更均可在 2 秒内完成（初次加载、来源变更或大批量更新仍可能需要数秒）。

[更新记录](CHANGELOG.md) · [v0.3.2 并发与语义发布审查](docs/RELEASE_AUDIT_V032.md)

[已发布的 0.3.2 稳定版](https://github.com/NMTZ-z/agent-capability-hub/releases/tag/v0.3.2) · [稳定版源码 ZIP](https://github.com/NMTZ-z/agent-capability-hub/archive/refs/tags/v0.3.2.zip)。本文其余示例针对本目录中的代码。

## 1. 安装

准备 Python 3.12 或更高版本。在包含 `pyproject.toml` 的源码目录中运行以下命令。

```sh
python3.12 -m venv .venv && .venv/bin/python -m pip install '.[mcp]'
```

如果启动时提示缺少 MCP，复制 ACH 在终端给出的修复命令，它会把依赖装进当前 Python 环境。

## 2. 连接助手

所有支持 MCP 的客户端都可以接入 ACH。把示例里的 Python 和数据目录换成你自己的**绝对路径**（不要留 `~` 或 `$HOME`）：Python 路径为项目目录下的 `.venv/bin/python`，数据目录可选个人目录下的 `.local/share/ach`，并确保配置与下一步命令使用同一个数据目录。

**Codex** · 在 `~/.codex/config.toml` 添加：

```toml
[mcp_servers.ach]
command = "/absolute/path/to/ach/.venv/bin/python"
args = ["-I", "-B", "-m", "ach", "--root", "/absolute/path/to/ach-data", "serve", "--transport", "stdio"]
```

**Claude Desktop / Cursor / Antigravity / Windsurf / Trae / Kiro** · 打开各自的 MCP JSON 配置（如 Claude Desktop 的 `claude_desktop_config.json`、Cursor 的 `~/.cursor/mcp.json`、Antigravity 的 `~/.gemini/config/mcp_config.json`），将 `ach` 加入已有的 `mcpServers`：

```json
{
  "mcpServers": {
    "ach": {
      "command": "/absolute/path/to/ach/.venv/bin/python",
      "args": ["-I", "-B", "-m", "ach", "--root", "/absolute/path/to/ach-data", "serve", "--transport", "stdio"]
    }
  }
}
```

**Claude Code** · 直接在终端运行一行命令添加：

```sh
claude mcp add ach -- /absolute/path/to/ach/.venv/bin/python -I -B -m ach --root /absolute/path/to/ach-data serve --transport stdio
```

**Hermes Agent** · 在 `~/.hermes/config.yaml` 的 `mcp_servers:` 下添加：

```yaml
mcp_servers:
  ach:
    command: /absolute/path/to/ach/.venv/bin/python
    args:
      - "-I"
      - "-B"
      - "-m"
      - "ach"
      - "--root"
      - "/absolute/path/to/ach-data"
      - "serve"
      - "--transport"
      - "stdio"
```

如果 Hermes 连接的是本机常驻 HTTP 服务，把 `command` / `args` 换成 `url: http://127.0.0.1:9601/mcp` 与 `enabled: true` 即可。

**WPS 灵犀 / Cherry Studio 等图形化客户端（及其他 MCP 助手）** · 打开客户端的「设置 → MCP / 连接器 / 扩展工具」添加自定义 MCP 服务：

- **本地 `stdio` 模式**：命令填 `/absolute/path/to/ach/.venv/bin/python`，参数依次填 `-I`、`-B`、`-m`、`ach`、`--root`、`/absolute/path/to/ach-data`、`serve`、`--transport`、`stdio`。
- **共享 `Streamable HTTP` 模式**：先按[共享服务](docs/shared-daemon.md)启动本机常驻服务，再在客户端填入地址 `http://127.0.0.1:9601/mcp`。

保存后重新加载连接。多个助手需要共用一份本机常驻服务时，见[共享服务](docs/shared-daemon.md)。

## 3. 试一次，再决定要不要接入 WorkBuddy

用同一个数据目录安装两份原创示例。这个步骤可以离线运行：

```sh
.venv/bin/python -m ach --root "$HOME/.local/share/ach" demo
```

打开新会话，对助手说：“请用 ACH 整理这段会议纪要。我们决定周五交初稿。发布日还没确定。请分开列出决定和行动项，未提供的负责人标为待确认。”另一个示例是项目简报。

想接入更多能力时，对助手说“打开 ACH 首次设置”，并在确认界面选择 **全部启用**。ACH 会从 GitHub 获取固定版本的 WorkBuddy 公开归档。724 项都可选，已知有 1 项源内符号链接限制，其余 723 项曾成功接入。当前结果以进度和核验为准。也可以选择 **跳过**，以后再启用。客户端没有确认界面时，按[首次设置](docs/first-use.md)由你在终端执行一条命令。

ACH 将已取得的能力供助手检索和读取。运行外部脚本、安装依赖或使用账户需要各自的授权。框架采用 [MIT](LICENSE)，WorkBuddy 权利与署名见[第三方声明](THIRD-PARTY-NOTICES.md)。

## 4. 从旧版本升级

保留数据目录和备份，在新目录安装稳定版。确认升级后再更新客户端使用的 Python 路径，沿用原来的 `--root`，重连并刷新工具列表。调用 `get_capability_read_contract` 核对 `server_version` 为 `0.3.2`。共用服务的升级和回退见[共享服务](docs/shared-daemon.md)。

搜索、目录卡和任务计划默认返回摘要。依据 `next_call` 读取，并保留原始版本绑定。详见[字段变化和分页读取方式](docs/task-matching.md#目录卡和原有客户端)。
