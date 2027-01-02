# 五分钟离线快速上手

本教程使用 ACH 随包附带的两份原创示例，体验初始化、搜索、任务解析、目录卡片和正文读回，最后连接 MCP。全程不需要下载完整的外部能力库，也不调用模型服务。

## 准备

在 macOS 或 Linux 的同一终端按顺序运行以下命令。先准备 Python 3.12 或更高版本与已安装的 ACH。前四步只需核心包，第五步还需已安装的可选 MCP 依赖。可在断网前完成[安装](../README.md#1-安装)，也可以使用已有环境。教程本身无需 API Key、模型或外部目录。

在项目根目录运行。若你使用其他环境，请把第一行改为该环境中 Python 的绝对路径。

~~~sh
ACH_PYTHON="$PWD/.venv/bin/python"
"$ACH_PYTHON" -I -B -m ach --version
~~~

稳定版应输出 `ach 0.3.1`。如果提示找不到 `ach`，先检查解释器路径。

## 1. 初始化独立示例目录

创建一个临时目录。记下输出中的两行绝对路径，第五步需要它们。

~~~sh
ACH_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/ach-quickstart.XXXXXX")"
printf '%s\n' "$ACH_PYTHON" "$ACH_ROOT"
test -n "$ACH_ROOT" && "$ACH_PYTHON" -I -B -m ach --root "$ACH_ROOT" demo
~~~

应看到 `meeting-summary-demo` 和 `project-brief-demo`。若创建目录失败或没有这两个示例，先停下检查临时目录的写入权限。

## 2. 搜索能力

~~~sh
"$ACH_PYTHON" -I -B -m ach --root "$ACH_ROOT" search "会议纪要"
~~~

结果中应包含 meeting-summary-demo。搜索仅用于发现能力，不会安装或执行。

## 3. 解析任务

~~~sh
"$ACH_PYTHON" -I -B -m ach --root "$ACH_ROOT" resolve "整理这段会议纪要，列出决定和行动项"
~~~

计划应选中 meeting-summary-demo，并返回带版本绑定的下一步读取指令。也可以直接点名，用它确认名称解析：

~~~sh
"$ACH_PYTHON" -I -B -m ach --root "$ACH_ROOT" resolve "@meeting-summary-demo"
~~~

能力计划只提供工作方法，不代表任务已经完成，也不授权运行外部代码。

## 4. 看短卡片并读回

~~~sh
"$ACH_PYTHON" -I -B -m ach --root "$ACH_ROOT" card meeting-summary-demo --type skill
"$ACH_PYTHON" -I -B -m ach --root "$ACH_ROOT" inspect meeting-summary-demo --type skill
~~~

`card` 的结果不含 `body`。`inspect` 应返回 `body`，开头是 `# Meeting summary demo`。

## 5. 用 MCP 连接助手

在 Codex 的 `config.toml` 中添加下面的配置。把 `command` 改为第一条路径，把 `--root` 后面的值改为第二条路径。其他 MCP 客户端可复用相同的命令和参数。

~~~toml
[mcp_servers.ach_demo]
command = "/绝对路径/ach/.venv/bin/python"
args = ["-I", "-B", "-m", "ach", "--root", "/绝对路径/ach-quickstart-data", "serve", "--transport", "stdio"]
~~~

保存并重载后，可以直接对助手说

> 只用 ach_demo。先调用 get_capability_read_contract 核对版本。再用 resolve_task 解析“整理这段会议纪要，列出决定和行动项”。用 get_capability_card 查看选中项，按卡片的 next_call 原样传递 read_binding 读取示例，告诉我它要求如何处理缺少的负责人和日期。

应选中 `meeting-summary-demo`，回答应提到把未知的负责人或日期标为未知。若正文分页，按 `next_offset` 继续读取直到它为空。

该配置使用本地 stdio，不会启动共享 HTTP 服务，也不会连接远端模型。

体验结束后，先移除 `ach_demo` 配置并重载，再按第二条路径清理本次临时目录。
