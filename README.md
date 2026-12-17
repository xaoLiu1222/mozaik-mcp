# Mozaik MCP

**Windows UI Automation MCP server for Mozaik 15.0.7.0** — 81 tools over stdio, hidden-desktop sessions, read-only file parsers, and safe UIA control.

[![CI](https://github.com/xaoLiu1222/mozaik-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/xaoLiu1222/mozaik-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Mozaik MCP 把 Mozaik 15.0.7.0 的本地业务操作包装为 [Model Context Protocol](https://modelcontextprotocol.io/) 工具。MCP 客户端通过 stdio 连接后，可以启动或附加本地 Mozaik 实例，管理任务与房间，读取 Cutlist/Pricing/库目录，运行 Optimize/GCode，导出报表与 Paperless 应用数据，并在需要时使用 `ui_*` 逃生工具。

> 本仓库只包含 MCP 服务器源码、测试、构建与发布脚本，**不包含** Mozaik 应用、.NET 运行时、许可证、启动器或任何第三方二进制。运行需要本机具备包含 `Start-Mozaik-Unlocked.ps1`、`App\`、`Runtime\` 的 Mozaik 分发目录（或通过环境变量指定等价组件）。请仅在你拥有合法授权的环境中使用。

## 特性

- **81 个工具**：会话/任务、Job、只读目录、Room 设计操作、Cutlist/Pricing、Settings、Optimize/CNC、GCode/AutoLabel、Render、Account/Update 以及 10 个 `ui_*` 逃生工具。
- **隐藏桌面会话**：默认在私有 Windows 桌面中运行 Mozaik，不显示窗口、不抢焦点、不触碰当前交互桌面；也支持显式 `visible` 与 `attach` 模式。
- **鼠标无关**：不移动/点击系统鼠标，不发送全局键盘输入；交互通过 UIA pattern 和目标窗口消息完成。
- **结构化契约**：工具返回 `structuredContent`；错误带稳定 `code`/`message`/`details`；长任务通过 `task_id` 轮询；未知对话框返回 `action_required`。
- **只读解析 + UI 写入**：JobDat、Pricing、OptimizeRuns、库目录等由文件只读解析；状态修改走应用 UI，写前备份，并写 JSONL 审计日志。
- **可控边界**：隐藏桌面不可用的菜单/截图返回 `requires_visible_session` / `screenshot_unavailable`；服务端权威功能不会被伪装成本地成功。

## 架构

```text
MCP client
   │  stdio (JSON-RPC)
   ▼
server.py / server_impl.py        FastMCP server, tools, tasks, audit
   │  JSON-line RPC over pipes
   ▼
worker.py on private Windows desktop
   │  PowerShell launcher (-AppDir/-RuntimeRoot/-Offline/-Distribution)
   ▼
Mozaik.exe 15.0.7.0  ── UIA / target-window messages ──►  Mozaik UI
```

- 父进程只负责协议、会话与任务编排，不直接访问交互桌面。
- 隐藏 desktop 通过原生 `CreateProcessW` + `STARTUPINFOW.lpDesktop` 创建；worker 在其中运行 UIA。
- 一个服务器同时只允许一个活动会话（Mozaik 自身为单实例应用），一个会话同时只运行一个长任务。
- 语义写入走 UI；文件解析只读；未知或危险对话框不会被猜测点击。

## 环境要求

- Windows 10/11 x64
- Python 3.11+（当前开发与 CI 使用 Python 3.14）
- 本机有可用的 Mozaik 15.0.7.0 分发目录，包含：
  - `Start-Mozaik-Unlocked.ps1`（启动器）
  - `App\Mozaik.exe`
  - `Runtime\dotnet.exe`
- 需要原生菜单或可见窗口的操作需要交互式桌面会话

## 快速开始

### 1. 获取源码并安装依赖

```powershell
git clone https://github.com/xaoLiu1222/mozaik-mcp.git
cd mozaik-mcp
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

### 2. 指向本地 Mozaik 分发目录

推荐设置 `MOZAIK_MCP_PACKAGE_DIR`：

```powershell
$env:MOZAIK_MCP_PACKAGE_DIR = "D:\path\to\MozaikUnlock"
python .\mcp\server.py
```

`server.py` 是 stdio MCP 服务器，启动后会等待 MCP 客户端通过 stdin/stdout 通信。也可以在 MCP 客户端的 `mcpServers` 配置中直接指定：

```json
{
  "mcpServers": {
    "mozaik": {
      "command": "D:\\path\\to\\mozaik-mcp\\.venv\\Scripts\\python.exe",
      "args": ["D:\\path\\to\\mozaik-mcp\\mcp\\server.py"],
      "env": {
        "MOZAIK_MCP_PACKAGE_DIR": "D:\\path\\to\\MozaikUnlock"
      }
    }
  }
}
```

如果分发目录不是标准布局，可以分别覆盖：

| 环境变量 | 作用 |
|---|---|
| `MOZAIK_MCP_PACKAGE_DIR` | 分发根目录；自动寻找 `Start-Mozaik-Unlocked.ps1`、`App\`、`Runtime\` |
| `MOZAIK_MCP_LAUNCHER_SCRIPT` | 启动器脚本完整路径 |
| `MOZAIK_MCP_APP_DIR` | Mozaik `App\` 目录（含 `Mozaik.exe`） |
| `MOZAIK_MCP_RUNTIME_ROOT` | .NET 8 运行时根目录 |
| `MOZAIK_MCP_DESKTOP_NAME` | 隐藏桌面名称，默认 `MozaikAppMcpHidden` |
| `MOZAIK_MCP_LOG_DIR` / `MOZAIK_MCP_BACKUP_DIR` / `MOZAIK_MCP_SCREEN_DIR` / `MOZAIK_MCP_DATA_DIR` | 日志、备份、截图、数据目录覆盖 |

完整环境变量、审计保留策略与工具参数见 [mcp/release/README.md](mcp/release/README.md)。

### 3. 在 MCP 客户端中调用

启动会话并读取当前任务：

```json
{"tool": "start_session", "arguments": {"mode": "hidden", "online": false}}
{"tool": "list_jobs", "arguments": {"session_id": "<session_id>"}}
{"tool": "get_cutlist", "arguments": {"session_id": "<session_id>"}}
{"tool": "close_session", "arguments": {"session_id": "<session_id>"}}
```

MCP 客户端会自动调用 `initialize` / `tools/list`；所有工具名称、参数和边界见 [mcp/release/README.md](mcp/release/README.md)。

## 构建独立 exe

```powershell
python -m pip install -r requirements-dev.txt
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\mcp\build_mcp.ps1 -Python (Get-Command python).Path
```

默认输出：

```text
dist\MozaikUnlock\Mcp\mozaik-mcp.exe
dist\MozaikUnlock\Mcp\README.md
dist\MozaikUnlock\Mcp\mcp-config.json
dist\MozaikUnlock\Mcp\Register-MozaikMcp.ps1
```

把生成的 `mozaik-mcp.exe` 放入分发目录的 `Mcp\` 目录，或用 `-OutputDir` 指定位置；`Register-MozaikMcp.ps1` 只修改显式指定的客户端配置，并在修改前自动备份。

## 测试

无需 Mozaik 实例的基础检查（本地或 CI）：

```powershell
python -m compileall -q mcp\server.py mcp\mozaik_app mcp\tests
python mcp\tests\test_safety_contract.py
python mcp\tests\test_restart_retry.py
python mcp\tests\test_runner_contract.py
```

端到端与回归测试需要本地分发包及 `Mozaik-copy` 样例夹具（因版权原因不包含在本仓库）：

```powershell
python mcp\tests\run_regression.py --package-zip D:\path\to\MozaikUnlock-15.0.7.0.zip --gcode-app-dir D:\path\to\Mozaik-copy --groups A,B,gcode
```

开发基线在 Mozaik 15.0.7.0 分发包上完成 **24/24** 隐藏回归（3 项静态检查 + 15 项 A 组 + 5 项 B 组 + 1 项 GCode 测试）。本仓库的 GitHub Actions 只运行编译和 3 项纯测试，不启动 Mozaik。

## 仓库结构

```text
.
├── .github/workflows/ci.yml      # 编译 + 纯测试
├── LICENSE                       # MIT
├── README.md
├── CONTRIBUTING.md
├── requirements.txt
├── requirements-dev.txt
└── mcp/
    ├── server.py                 # stdio MCP 入口 / --worker 入口
    ├── mozaik_app/               # 会话、worker、UIA、工具、任务、审计
    ├── release/                  # 发布 README、客户端配置、注册脚本
    ├── tests/                    # 3 个纯测试 + e2e + run_regression.py
    ├── build_mcp.ps1             # PyInstaller 单文件构建
    └── README.md                 # 开发说明
```

## 已知边界

- **版本耦合**：针对 Mozaik 15.0.7.0（build `b86202b7...`）开发和测试；UI 自动化依赖该版本窗口/控件结构，升级后需要重新验证。
- **visible-only 与在线路径**：需要原生菜单/截图/在线账户的工具在隐藏会话会返回 `requires_visible_session`、`requires_online_session` 或 `external_boundary`；这些路径的交互式/在线实机验收尚未全部完成。
- **隐藏桌面限制**：隐藏会话无法可靠打开原生 WPF 菜单，截图也可能返回 `screenshot_unavailable`；需要时使用 `start_session(mode="visible")`。
- **外部依赖**：默认分发不包含厂商 CNC post（`.pop/.AL`）；GCode/AutoLabel 和 3D SketchUp/Word 导出可能依赖本机额外软件或配置。
- **安全边界**：MCP 不注入系统键鼠、不自动确认 `Warning` 或未知对话框；调用方应处理返回的 `action_required` 和边界错误。
- **服务端结果**：AI/Cloud 渲染配额、OIDC、许可证服务器和更新器结果由服务端/外部决定，本地工具不会伪造成功。

## 贡献

欢迎提交 issue 和 PR。改动前请阅读 [CONTRIBUTING.md](CONTRIBUTING.md) 和 [mcp/README.md](mcp/README.md)；涉及工具行为时同时更新 `mcp/release/README.md`。

## License

[MIT](LICENSE)。Mozaik 及其相关名称归其权利人所有；本项目与 Mozaik/Cyncly 官方无关联，也不包含或分发 Mozaik 程序、运行时或许可证文件。
