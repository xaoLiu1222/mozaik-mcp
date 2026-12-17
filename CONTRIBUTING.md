# Contributing

感谢你愿意改进 Mozaik MCP。这个仓库维护 Mozaik 15.0.7.0 的 Windows UI Automation MCP 服务器；它不包含 Mozaik 二进制或启动器。

## 开发环境

- Windows 10/11 x64
- Python 3.11+（CI 与当前开发使用 3.14）
- `python -m pip install -r requirements.txt`
- 需要运行 e2e 时，另外准备本地分发包和 `Mozaik-copy` 样例夹具（不在本仓库中）

启动方式和工具说明见 [README.md](README.md)；开发架构、文件地图和历史问题见 [mcp/README.md](mcp/README.md)；81 个工具的完整契约与边界见 [mcp/release/README.md](mcp/release/README.md)。

## 安全与行为硬约束

以下规则优先于便利性；修改控制层、worker、actions 或对话框逻辑前请先确认：

1. **禁止系统级键鼠注入或前台激活**：不得引入鼠标移动/点击、全局键盘注入、`click_input`、`send_keys`、`SendInput`、`mouse_event`、`keybd_event`、`SetForegroundWindow`、`SwitchToThisWindow`。
2. **默认隐藏桌面**：使用原生 `CreateProcessW` + `STARTUPINFOW.lpDesktop` 拉起 worker；不要用 `subprocess.STARTUPINFO.lpDesktop`（该字段不存在，会被忽略）。可见/附加会话只在调用方明确要求时使用。
3. **只在目标窗口内交互**：UIA pattern 与 `PostMessageW`/`SendMessageW` 是允许的输入路径；复杂画布/3D 需要可见桌面时显式返回 `requires_visible_session`。
4. **未知对话框必须停下**：返回 `action_required`，不要猜测按钮。`Warning` 不得自动确认；自动确认仅限已建模的信息提示（`Notice`/`Done.`/`Success`/`Finished`）与自有会话关闭时的保存确认。
5. **业务写入走 UI，文件读取只读**：写操作前自动备份并写审计；不要直接改写应用数据文件来绕过 UI 语义。
6. **服务端/外部结果不得伪造**：离线 `render_start` 返回 `requires_online_session`，`install_update` 返回 `external_boundary`；未在 visible/online 实机验证的能力保持明确边界。
7. **隐藏守卫必须可测试**：visible-only 工具在隐藏会话中先返回 `requires_visible_session`（`ui_menu` 走 `actions.menu_command`）；不要新增未经 visible 验证的语义写入工具来绕过编辑器边界。

## 修改与测试

提交前至少运行：

```powershell
python -m compileall -q mcp\server.py mcp\mozaik_app mcp\tests
python mcp\tests\test_safety_contract.py
python mcp\tests\test_restart_retry.py
python mcp\tests\test_runner_contract.py
```

- 新增/删除工具会改变当前 81 个工具计数：必须同步更新 `mcp/release/README.md`、相关测试与 `mcp/README.md`。
- 修改 worker/session/actions/对话框策略时，增加对应的纯测试或隐藏 e2e 守卫；需要真实应用的 e2e 需在提交说明中标注依赖的本地分发版本和结果。
- 修改构建/发布脚本时，至少验证 `mcp/build_mcp.ps1` 的语法与产物路径；e2e 回归需要本地完整包时，请在 PR 中写明测试环境和日志位置。
- 不要把本地分发包、`Mozaik.exe`、`.NET` 运行时、许可证、测试 post/样例夹具或任何用户数据提交到仓库。

## 提交

- Commit / PR 说明请写清改动目的、影响的工具/域、已运行的测试，以及未验证的 visible/online 路径（如有）。
- 参与贡献即表示同意以仓库的 [MIT License](LICENSE) 授权你的贡献。
- Issue 中请附上 Windows 版本、Python 版本、MCP 客户端、复现步骤与必要的日志（先去除账号、路径等敏感信息）。
