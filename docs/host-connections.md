# 本机 Agent 接入

只在想记录工作流、培养技能的机器上装。不想记录时，在网页上点「暂停记录」，或把这条 MCP 配置删掉。命令是 PowerShell 写法，地址以本机服务 `http://127.0.0.1:18766` 为例。

## 1. 拿到自己的令牌

每人用自己的令牌，不要共用：记录都记在令牌所属的人名下。

管理员在网页「成员」页添加成员，点「令牌」给他发一个；成员登录后也可以在同一页给自己再发（每人最多 10 个有效令牌）。令牌只显示一次，交给本人，存到 `~\.aipm-memory\token`（文件里只有令牌这一行）：

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.aipm-memory" | Out-Null
Read-Host "粘贴令牌" | Set-Content "$env:USERPROFILE\.aipm-memory\token" -NoNewline -Encoding ascii
```

机器丢了或人离开了，在「成员」页吊销令牌或停用成员，立刻失效。

仓库里的 `.local\token` 是搭建者的管理员令牌，只能搭建者在自己这台机器上用，不要发给别人。

## 2. 安装固定入口

每台机器做一次，需要本机有 Python。客户端只用标准库；测试是在 Python 3.12 上跑的，3.11 只核对过语法。

```powershell
$env:AIPM_MEMORY_URL = "http://127.0.0.1:18766"
Invoke-WebRequest "$env:AIPM_MEMORY_URL/client/launcher.py" -OutFile "$env:TEMP\aipm-memory-launcher.py"
python "$env:TEMP\aipm-memory-launcher.py" install
```

入口装到 `~\.aipm-memory\launcher.py`，`AIPM_MEMORY_HOME` 可以换目录。以后每次启动它都向服务核对版本，客户端和 `hook.py` 有新版就按清单里的哈希校验后更新；`hook.py` 只从服务下载，不认旁边现成的文件。

`hook.py` 没装上时，`install` 会明说，但不算失败（只用 MCP 不受影响）。要用 Hook 就改用 `install --hook`，这时 Hook 没装上会报错退出。

## 3. 登记到 Agent

### Claude Code

```powershell
claude mcp add --scope local aipm-memory --env AIPM_MEMORY_URL=http://127.0.0.1:18766 --env AIPM_MEMORY_TOKEN_FILE="$env:USERPROFILE\.aipm-memory\token" -- python "$env:USERPROFILE\.aipm-memory\launcher.py" mcp
```

`--scope local` 只在当前项目生效，想所有项目都用就改成 `--scope user`。

### Codex

```powershell
codex mcp add aipm-memory --env AIPM_MEMORY_URL=http://127.0.0.1:18766 --env AIPM_MEMORY_TOKEN_FILE="$env:USERPROFILE\.aipm-memory\token" -- python "$env:USERPROFILE\.aipm-memory\launcher.py" mcp
```

### Antigravity

把下面这段并进工作区 `.agents/mcp_config.json` 的 `mcpServers`，路径换成自己的：

```json
{
  "mcpServers": {
    "aipm-memory": {
      "command": "python",
      "args": ["C:/Users/你的用户名/.aipm-memory/launcher.py", "mcp"],
      "env": {
        "AIPM_MEMORY_URL": "http://127.0.0.1:18766",
        "AIPM_MEMORY_TOKEN_FILE": "C:/Users/你的用户名/.aipm-memory/token"
      }
    }
  }
}
```

## 4. 试一下

开一个新的 Agent 会话，对它说：

> 用 aipm-memory 的 memory_status 看看我连上的是谁。

## 5. 可选：Hook

Hook 可以不装。不装时，记录靠 Agent 自己调 `start_run`、`log_event`、`finish_run`。装了以后，Agent 每用一次工具，`hook.py` 就向服务报一条。

它上报的内容：工具名和成败、文件相对于当前目录的路径（目录外的文件只报文件名）、当前目录的名字、机器名、会话编号，以及读到技能文件时的技能名和内容指纹。命令、文件内容、工具输出、提示词都不上报。

它不会卡住 Agent：一次调用最多用约 1.5 秒（本机实测连得上时约 0.2 秒，连不上时约 1.2 秒），出什么错都安静退出。服务连不上时只慢这一次，之后 30 秒内的调用不再联网，直接存本地。发不出去的记录先存在 `~\.aipm-memory\spool.jsonl`，以后顺带补发；积压多了只留最新的 200 批。

配置不要手写。`%USERPROFILE%` 这类写法在 Git Bash 里不会展开，所以让入口按本机的实际路径生成，把打印出来的内容原样贴进去：

```powershell
$env:AIPM_MEMORY_URL = "http://127.0.0.1:18766"
python "$env:USERPROFILE\.aipm-memory\launcher.py" install --hook
python "$env:USERPROFILE\.aipm-memory\launcher.py" hook-config
```

Claude Code 贴到项目的 `.claude/settings.local.json`。打印出来的命令是这个样子，带着服务地址和 `hook.py` 的完整路径：

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "python \"C:/Users/xiaoming/.aipm-memory/hook.py\" --url http://127.0.0.1:18766 --host claude-code --event PostToolUse"
          }
        ]
      }
    ]
  }
}
```

实际打印的还有 `PostToolUseFailure` 和 `Stop` 两段。令牌不在命令里，Hook 自己从 `AIPM_MEMORY_TOKEN_FILE` 或 `~\.aipm-memory\token` 读。

Codex 用 `hook-config --host codex`，只打印 `PostToolUse` 和 `Stop`。Codex 的 hooks 配置格式和该放在哪个文件，没有实测。

## 地址限制

入口和 Hook 都只接受 HTTPS 地址或本机 HTTP 地址，避免令牌在网络上明文传输；地址不合规时 Hook 什么都不发。服务默认只监听本机，同事从别的机器连接需要先部署到内网并配上 HTTPS。

## 实测范围

这个服务还没有在真实的 Claude Code、Codex、Antigravity 会话里接过：第 3 节的登记命令、第 5 节的 Hook 配置都没有实测。跑过的只有自动测试（`tests/test_client.py`、`tests/test_bridge.py`）：对着本机的假服务装入口、校验并更新 `hook.py`，以及 Hook 的超时、补发、并发写入和中文机器名、中文路径。
