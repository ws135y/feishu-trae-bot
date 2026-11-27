# feishu-trae-bot

在飞书里给机器人发消息，程序在这台电脑上调起 traecli，用你自己的 Trae 账号额度和已配置的 MCP 工具回答，再把回答回到飞书。

- 只响应白名单里的 open_id，默认只有你自己。
- traecli 以只读沙盒运行，不改你电脑上的文件。
- 模型、MCP 服务器都用 traecli 自己的配置（`~/.trae/traecli.toml`）。

## 工作方式

```
飞书消息 ──WebSocket 长连接──> feishu_trae_bot.py ──启动进程──> traecli exec（只读沙盒）
                                                                        │ 调用 MCP 工具
飞书话题  <── HTTP 接口 ────── feishu_trae_bot.py <────回答────────┘
```

- 程序主动向飞书建一条 WebSocket 长连接收消息，不需要公网地址，也不用开端口。
- 用哪个机器人由 `.env` 里的 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` 决定。
- 每条消息都会新起一个 traecli 进程，回答完进程退出。上下文靠 traecli 存下来的会话 id 续上，不靠进程常驻。
- 同一个飞书应用同一时间只能有一个进程在收消息，开两个会互相抢消息。

## 准备条件

| 项目 | 要求 |
|---|---|
| 操作系统 | Windows |
| Python | 3.10 或以上 |
| traecli | 2.0，已登录（`traecli login`） |
| MCP 服务器 | 已在 `~/.trae/traecli.toml` 里配好，`traecli mcp list` 能看到 |
| 飞书应用 | 已开启机器人能力；事件订阅方式选「长连接」，并添加事件「接收消息 im.message.receive_v1」 |

飞书应用需要具备收发消息的权限（接收消息、以应用身份发消息）。App Secret 在飞书开放平台该应用的「凭证与基础信息」里。

## 安装

在 PowerShell 里执行：

```powershell
cd D:\pyProject\feishu-trae-bot

# 1. 把 MCP 免审批配置装进 traecli
Copy-Item .\feishu-bot.traecli.toml C:\Users\dragonpass\.trae\

# 2. 建虚拟环境并装依赖
D:\ProgramData\anaconda3\python.exe -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
```

第 1 步的作用：`traecli exec` 是非交互模式，弹不出审批框，MCP 工具默认会被拒绝。这个 profile 让 `es-mcp-server` 和 `kibana-mcp` 的工具免审批执行，只对机器人生效，不影响你平时交互式用 traecli。还要放行别的只读 MCP，照样在那个文件里加一段；带写入能力的服务器不要加。

## 配置

编辑 `.env`：

| 配置项 | 必填 | 说明 |
|---|---|---|
| `FEISHU_APP_ID` | 是 | 飞书应用 App ID |
| `FEISHU_APP_SECRET` | 是 | 飞书应用 App Secret，只放在本机，不要发给别处 |
| `ALLOW_OPEN_IDS` | 是 | 允许使用的 open_id，多个用逗号分隔 |
| `TRAECLI_BIN` | 否 | traex.exe 路径，默认 `%LOCALAPPDATA%\Programs\TraeCLI\bin\traex.exe` |
| `TRAE_PROFILE` | 否 | traecli 配置 profile，默认 `feishu-bot` |
| `TRAE_MODEL` | 否 | 指定模型，不填则用 traecli.toml 里的 |
| `WORKDIR` | 否 | traecli 的工作目录，默认 `workspace` |
| `TIMEOUT_SECONDS` | 否 | 单条消息最长处理时间，默认 900 秒 |
| `ACK_REPLY` | 否 | 收到消息后先回的提示，默认「收到，正在处理…」 |
| `ERROR_REPLY` / `TIMEOUT_REPLY` | 否 | 出错、超时时回的文字 |

同名环境变量可以覆盖 `.env` 里的值。

## 自检

不连飞书，只跑一次 traecli，确认 traecli 和 MCP 这一段正常：

```powershell
.\.venv\Scripts\python feishu_trae_bot.py --check "调用 kibana-mcp 的 check_connection"
```

输出里有会话 id、耗时、调用过的工具和回答。看到工具被调用并有返回内容就说明 MCP 免审批生效了。

## 启动

先停掉其他用这个飞书应用的进程（比如在监听的 lark-cli），再启动：

```powershell
cd D:\pyProject\feishu-trae-bot
.\.venv\Scripts\python feishu_trae_bot.py
```

然后在飞书里给机器人发消息。停止按 Ctrl+C。

程序开着的时候才能用；关了或电脑休眠，期间发的消息不会有回复，重启后需要重发。

## 开机自启

确认手动启动能正常收发后，可以注册成登录后自动在后台运行：

```powershell
schtasks /create /tn "feishu-trae-bot" /sc onlogon /f '/tr "\"D:\pyProject\feishu-trae-bot\.venv\Scripts\pythonw.exe\" \"D:\pyProject\feishu-trae-bot\feishu_trae_bot.py\""'
```

- 暂停：`schtasks /end /tn "feishu-trae-bot"`
- 取消自启：`schtasks /delete /tn "feishu-trae-bot" /f`
- 后台运行时看不到日志，排查问题时先暂停它，再在 PowerShell 里手动启动。
- 自启和手动启动不要同时开。

## 使用规则

- 回复在原消息的话题里。
- 在话题里回复，接着那个话题的上下文；在主输入框直接发，算一个新问题。
- 不同话题的上下文互不影响，回到旧话题里继续说，接的是那个旧话题。
- 话题和会话的对应关系存在 `sessions.json`，重启程序后仍然有效。
- 目前只支持文字消息。

## 常见问题

**发了消息没有回复**

- 是否有另一个进程也在用这个飞书应用收消息，先停掉它。
- 发送者不在 `ALLOW_OPEN_IDS` 里，日志里会有 `Sender not allowed`。
- 看启动窗口的日志有没有 `Message received`，没有说明长连接没收到，检查 App ID / Secret 和飞书应用的事件订阅是否选了长连接。

**回复「处理出错了」，里面有 `requires approval`**

profile 没装上。检查 `C:\Users\dragonpass\.trae\feishu-bot.traecli.toml` 是否存在，内容是否包含对应的 MCP 服务器。

**回复里提示 profile 不存在**

同上，重新执行安装里的第 1 步。

**提示找不到 traecli**

traex.exe 不在默认位置，在 `.env` 里用 `TRAECLI_BIN` 指定。

**每条消息都要等一会儿**

正常现象。每条消息都重新启动 traecli 并重连 MCP，耗时主要在这里。

**atlassian-mcp 没被调用**

它有写入类工具，默认没有给免审批。确实需要的话，先确认它在 `traecli exec` 里能连上，再自己往 profile 里加。
