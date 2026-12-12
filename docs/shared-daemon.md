# 本机多个助手共用 ACH

在 macOS 上，常驻服务可让多个宿主连接同一个数据目录。下面用回环地址，只供本机连接。

先在终端试运行。首次使用请准备好数据目录。端口已有服务时选择其他空闲端口。

```sh
mkdir -p "$HOME/.local/share/ach"
.venv/bin/python -I -B -m ach --root "$HOME/.local/share/ach" serve --transport streamable-http --host 127.0.0.1 --port 9601 --path /mcp
```

在支持 Streamable HTTP 的客户端添加 `http://127.0.0.1:9601/mcp`。在客户端查询版本并试用同一个样例。日常使用请选择同一个数据目录。跨设备连接需要另行配置认证与传输保护。

## macOS LaunchAgent

用[配置模板](../deploy/launchd/com.local.agent-capability-hub.mcp.plist.example)创建你的用户级 LaunchAgent 文件。将 `__ACH_PYTHON__` 改为虚拟环境 Python 的绝对路径，`__ACH_ROOT__` 改为数据目录，`__ACH_LOG_DIR__` 改为已创建的日志目录。保留 `ProcessType=Interactive`。用 `plutil -lint` 校验填好的文件。

如为全新配置，将文件保存为 `~/Library/LaunchAgents/com.local.agent-capability-hub.mcp.plist`。结束同端口的手工试运行后，加载：

```sh
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.local.agent-capability-hub.mcp.plist"
```

停止当前用户的服务：

```sh
launchctl bootout "gui/$(id -u)/com.local.agent-capability-hub.mcp"
```

日志由模板中的输出路径指定。升级已有服务前先停止写入，保留启动配置、旧环境和数据目录的一致性备份。让新版本读取备份的独立副本，验过版本、首配选择和代表性能力后再使用。回退时恢复配套的旧环境、配置和原数据目录。停止或卸载框架时可保留数据目录。

## 客户端断开后

如果旧会话的请求返回 404，或客户端报告 `standalone SSE stream: exceeded 5 retries without progress` 并关闭连接，请释放该连接器缓存，重新初始化连接，再调用 `tools/list` 刷新工具。只重做本次确实需要的幂等读取。若故障发生在写入、下载、确认或反馈操作中，先查询当前状态，不自动重放。

排查时分别记录独立 GET 事件流和工具 POST 的状态、调用耗时与服务进程是否更换。不要在日志里保存会话令牌或正文。默认目录卡可直接使用，新建会话后可以查看 `detail` 可选项。
