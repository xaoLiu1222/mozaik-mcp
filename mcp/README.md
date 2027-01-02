# Mozaik MCP — 开发说明

正式 MCP 源码位于本目录，入口为 `server.py`；同一入口在 `--worker` 参数下作为内部 UIA worker 运行。构建产物安装到 `dist\MozaikUnlock\Mcp\`。

## 目录

| 路径 | 作用 |
|---|---|
| `server.py` | 入口：MCP stdio server 或 `--worker` 内部 RPC worker |
| `mozaik_app/control.py` | UIA 控制、目标窗口消息输入、PrintWindow 截图、菜单/树/节点缓存 |
| `mozaik_app/worker.py` | 在指定桌面运行的 JSON-line RPC worker；应用启动、关闭、UIA 操作 |
| `mozaik_app/sessions.py` | Worker 进程/隐藏桌面拉起、会话生命周期、单活动会话管理 |
| `mozaik_app/actions.py` | 会话安装、Job、Cutlist/Pricing、Optimize 任务、对话框策略 |
| `mozaik_app/server_impl.py` | FastMCP stdio 服务器、工具定义、结构化结果/错误包装、审计 |
| `mozaik_app/tasks.py` | 长任务 handle（task_id、wait/get/cancel） |
| `mozaik_app/audit.py` | JSONL 审计日志、备份及保留策略 |
| `mozaik_app/paths.py` | 包根、App/Runtime、日志/备份/截图目录解析 |
| `mozaik_app/contracts.py` | `ToolAnnotations`、成功/错误/图像结果、`AppError`/`action_required` |
| `release/` | 随 exe 分发的 README、mcp-config 模板和注册助手 |
| `tests/mcp_test_client.py` | 标准 stdio JSON-RPC 测试客户端 |
| `tests/e2e_core.py` | 基础纵向切片验收（job、cutlist、pricing、optimize） |
| `tests/e2e_gcode.py` | GCode/AutoLabel 验收（需带测试 post 的 App 副本） |
| `tests/e2e_aux.py` | `get_settings`、`render_history`、`render_options` 验收 |
| `tests/e2e_jobs.py` | Job create/copy/rename、名称校验与列表验收（在隔离 App 副本上运行） |
| `tests/e2e_categories.py` | 分类移动、Trash、restore、permanent delete 与 category 过滤验收 |
| `tests/test_readonly_catalog.py` | 只读目录模块 136 项断言（无需启动应用） |
| `tests/e2e_catalog.py` | 7 个只读目录工具的 stdio MCP 验收 |
| `tests/e2e_rooms.py` | Room 选择、Room Viewer 3D/Render、Product Viewer、Room 重命名与保存核验（隔离 App 副本） |
| `tests/e2e_pricing.py` | Pricing run 创建、进度等待、保存持久化与 run 计数核验（隔离 App 副本） |
| `tests/e2e_fileops.py` | Job Export/Import 的 folder picker、overwrite 备份、Warning/Success 对话框与导入清理 |
| `tests/e2e_room_settings.py` | Room Heights 更新、备份、保存重开与 get_rooms 核对（隔离 App 副本） |
| `tests/e2e_status.py` | 离线会话 account/license/update 只读状态核验 |
| `tests/e2e_design_auto.py` | Autobuild Tops 与 Automatic Molding（Baseboards）备份/保存/counts 核对 |
| `tests/e2e_order_state.py` | Order Products 网格与 Room 标签实时状态只读核验 |
| `tests/e2e_pricing_export.py` | Pricing run 选择、CSV SaveFileDialog 导出、overwrite 备份/Finished 确认 |
| `tests/e2e_settings_update.py` | Job Manager Settings 列读取、更新、备份、重启持久化与恢复 |
| `tests/e2e_create_room.py` | `+ New Room` 创建、Enter Name、保存重开与 get_rooms 核对 |
| `tests/e2e_clear_room.py` | Room Clear 对话框清除 moldings、备份、保存与 counts 核对 |
| `tests/e2e_visible_exports.py` | visible-only 导出/编辑器/账户/更新工具在隐藏会话返回 requires_visible_session；install_update 返回 external_boundary |
| `tests/e2e_visible_settings.py` | visible-only `set_units` / `admin_center` 在隐藏会话返回 requires_visible_session |
| `tests/test_runner_contract.py` | runner 纯单元测试：选择边缘、stage 命名、只读清理、work-dir 安全（含已含 stage 的目录拒绝复用）、预热计数、summary 形状、stray 进程归属（stage/gcode 路径与 launcher 命令行匹配、work-dir 非归属根、查询失败即报错、Terminate 身份复核、默认目录名含 PID）（不启动应用） |
| `tests/e2e_saved_view.py` | Save Current View 新建视图、查重、备份与 SavedViews.xml 核对 |
| `tests/e2e_render_guard.py` | `render_start` 离线会话返回 requires_online_session |
| `tests/test_safety_contract.py` | 静态安全契约 + 提示/对话框行为纯测试：禁止前台激活/注入 API、禁止休眠的 activate/switch RPC、Warning 不自动确认、ui_menu 走 visible 守卫、Admin Center 无单 CheckBox 回退、Units/Admin Center 只自动处理信息框、空标题窗口按控件 ID 发现、ToggleState 全部经 `_toggle_is_on` 解析（禁止 `bool(toggle_state)`）；纯测试覆盖空标题候选、无消息文本提示连续处理、Warning 不自动关闭、ToggleState 三态与 Indeterminate 复选框仍触发 toggle |
| `tests/run_regression.py` | 统一隐藏会话回归入口：全新解压 stage-A/stage-B/stage-G、静态预检 + A/B/gcode、gcode 夹具预热、日志与 summary.json、仅针对本次 stage/gcode 夹具归属进程的 WMI stray 清理 |

## 架构

1. 外部 MCP 客户端以 stdio 启动 `mozaik-mcp.exe`（或源码 `python mcp\server.py`）。
2. `start_session` 由会话管理器创建隐藏桌面 `MozaikAppMcpHidden`，通过 `CreateProcessW` + `STARTUPINFOW.lpDesktop` 拉起 `--worker` 子进程，只有该 worker 在该桌面调用 UIA。
3. worker 通过包内 `Start-Mozaik-Unlocked.ps1` 启动解锁后的 `App\Mozaik.exe`，使用包内 .NET 8 `Runtime\`；默认 `-Offline`，`online=true` 则保留真实 OIDC 路径。
4. 父进程只做会话/任务/审计/结果协议，不接触交互桌面。`close_session` 让 worker 关闭应用，`Save Changes?` 自动选择 Yes，随后启动器恢复 License/凭据；stdio 断开时 lifespan/atexit 也执行该清理。
5. 一个服务器同时只允许一个活动会话（Mozaik 本身有全局单实例 Mutex）；同一会话同时只运行一个长任务。
6. 所有工具结果显式返回 `structuredContent`；错误 `isError=true` + `{error:{code,message,details}}`。动作工具带 `readOnlyHint`/`destructiveHint`/`idempotentHint`/`openWorldHint`，服务端不弹确认。未知对话框返回 `action_required`（含窗口、控件和可用时的截图）。
7. 语义写入走 UI；JobDat/Pricing/OptimizeRuns 和文件清单用只读解析。隐藏桌面原生 WPF 菜单不可打开，需要菜单的操作返回 `requires_visible_session`，改用 `start_session(mode="visible")`。

## 当前实现状态（第二阶段增量）

已注册 81 个工具：

- 会话/任务：`start_session`、`attach_session`、`get_session`、`restart_session`、`close_session`、`get_screenshot`、`get_task`、`wait_task`、`cancel_task`
- Job：`list_jobs`、`get_job`、`open_job`、`save_job`、`close_job`、`delete_job`、`restore_job`、`move_job_to_category`、`create_job`、`copy_job`、`rename_job`、`import_job`、`export_job`
- 只读目录：`get_rooms`、`get_saved_views`、`list_room_templates`、`list_product_library`、`list_libraries`、`get_library_item`、`get_exports`（visible-only：`open_library_editor`）
  - `open_library_editor(kind, close=True)` 按根 `AutomationId`（BAML 根 `x:Name`）正向识别新打开的库编辑器，菜单经 `menu_command(..., async_dispatch=True)` 异步派发（**单飞**：前一次异步菜单未结束时拒绝叠加，失败 `details.menuError` 记录同步派发拒绝原因，异步线程内失败见 worker stderr 日志）；菜单前窗口快照失败抛 `window_snapshot_failed`（fail-closed）。关闭用非阻塞 `WM_CLOSE`，不代答 `Save?`（留 `savePromptLeft`）；详见 `mcp/release/README.md`。
- Room 交互：`select_room`、`room_viewer`、`rename_room`、`create_room`、`clear_room`、`save_current_view`、`product_viewer`、`update_room_settings`、`autobuild_tops`、`autobuild_molding`、`get_room_tab_state`
- Order 只读：`get_order`
- 导出（部分）：`export_pricing_csv`
- Cutlist/Pricing/Settings/System：`get_settings`、`get_job_manager_settings`、`update_settings`、`get_cutlist`、`get_pricing`、`run_pricing`、`export_pricing_csv`、`get_account_status`、`get_update_status`
- 导出（visible-only，隐藏会话返回 requires_visible_session）：`export_cutlist`、`export_html_report`、`export_dxf_sheets`、`paperless_configure`、`paperless_export`
- License（visible-only）：`manage_licenses`
- Account/Updates：`account_session`（visible-only；Help → Log in to Cyncly Account / Logout of Cyncly Account）、`check_for_updates`（visible+online）、`install_update`（external_boundary）
- Units/Admin（visible-only）：`set_units`、`admin_center`
- Render：`render_options`、`render_history`、`render_start`（online 边界）
- Optimize/CNC：`optimize_start`、`optimize_list_runs`、`optimize_get_run`、`gcode_start`、`cnc_list_posts`、`cnc_request_post`
- UI 逃生：`ui_windows`、`ui_tree`、`ui_find`、`ui_action`、`ui_state`、`ui_menu`、`ui_wait`、`ui_input`、`ui_window`、`ui_screenshot`

第二阶段已覆盖：`get_settings` 只读解析；GCode/AutoLabel 完整生成流（GCode Options、Squaring Cut Options、Complete；支持标签与翻转选项；post 缺失时 `post_file_missing`）；CNC post 包清单；Room Viewer Render 页打开与控件读取；RenderHistory 解析。第三阶段增加 Job 创建/复制/重命名（Home 对话框、名称校验、Done. 提示与 Home 刷新）。第四阶段增加 `move_job_to_category`/`restore_job` 与 Trash 语义的 `delete_job`（普通=移入 Trash，permanent=True=永久移除）、分类过滤、`All` 分类切换与 Home 异步加载等待。第五阶段增加 7 个只读目录工具（Room/SavedViews/模板/产品库/库清单/单条/导出盘点）；`readonly_catalog.py` 独立模块 136 项断言通过。第六阶段增加 `select_room`、`room_viewer`、`rename_room`（Room 标签选择、Room Viewer 3D/Render/Gallery、Saved View 选择、Edit Room Name + 保存核验）；`e2e_rooms.py` 在隔离 App 通过。

首次启动恢复：当前分发包已预置干净的 `App\State.dat`（固定过去日期码），全新解压后首次启动不再出现 `Invalid Date Codes` Notice。`start_session` 仍保留兼容恢复逻辑：旧包或 `State.dat` 缺失/无效时，MCP 会消费 `Invalid Date Codes` Notice，在应用自行退出后受控重启自有实例一次，并在结果中返回 `startupRecovery`。相关实现：`actions.ensure_stable_startup`、`_drain_prompts`。

当前边界与后续：visible-only 语义（Cutlist/HTML/DXF/Paperless/Manage Licenses/Library 编辑器/Units/Admin Center/Request CNC Post、`account_session` 的 logout 分支）、online 渲染/登录/更新安装仍未在交互式/在线环境实机验收（目前只有 `attach_session`+`list_jobs` 与 `account_session(action="login")` 在最终包可见会话实测通过）；`render_start` 离线返回 `requires_online_session`，`install_update` 始终 `external_boundary`。Libraries CRUD、Preferences、画布/产品编辑、undo/redo 未专用化为语义工具，当前通过编辑器入口 + `ui_*` 操作；在没有 visible 验收前不加入未经验证的语义写入。

安全与稳定性契约（评审收口）：`ui_menu` 与语义菜单共用 `actions.menu_command`，隐藏会话统一返回 `requires_visible_session`；worker 已移除 `activate_window`/`switch_window` RPC 及 `SetForegroundWindow`/`SwitchToThisWindow` 调用；`close_app` 不再自动确认 `Warning`（`Notice`/`Done.`/`Success`/`Finished` 仍自动确认）；`restart_owned_app` 在 `wait_for_main` 出现 `startup_timeout` 且存在 Mozaik 窗口时关闭并重试一次，`startup_timeout` 详情包含 launcher 状态用于诊断。

## 构建

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\mcp\build_mcp.ps1
```

脚本用 PyInstaller 6.22.3 生成单文件 console exe，放到 `dist\MozaikUnlock\Mcp\mozaik-mcp.exe`，并复制 `release\` 下的 README、配置模板和注册助手。之后由 `dist\Build-MozaikUnlockRelease.ps1` 把它与完整 App/Runtime 一起打进 zip。

- `mcp-config.json` 中的 `<PACKAGE_DIR>` 需要替换为实际包目录。
- 注册助手只修改显式指定的客户端配置并在修改前备份。DSH 开发注册名为 `mozaik-app`，与旧 `analysis/tools/mozaik_mcp` 的 `mozaik` 并存；重载 DSH 后生效。

## 验收

```powershell
$env:MOZAIK_MCP_DESKTOP_NAME = 'MozaikAppMcpE2EDev'
& 'C:\Program Files\Python314\python.exe' .\mcp\tests\e2e_core.py
```

当前脚本验证：

1. `initialize` + `tools/list`
2. `start_session(hidden, offline)`
3. `list_jobs` → `open_job("Sample Kitchen")`
4. `get_job` → `get_cutlist`（27 行）→ `get_pricing`
5. `optimize_start` → `wait_task` → `Pattern #1`–`Pattern #4`（本次包内全新任务 Run #1）
6. `close_session` → 进程 0 / License 不存在 / 凭据读取退出码 2

如需对冻结 exe 做同样测试，使用 `McpTestClient(None, command=[...mozaik-mcp.exe], env=...)`。`mcp\tests\e2e_gcode.py` 和 `e2e_aux.py` 也支持 `MOZAIK_MCP_EXE`；GCode 用 `MOZAIK_MCP_APP_DIR` 指向带 `.pop/.AL` 测试素材的 `Mozaik-copy`，并传入包内 Runtime/Launcher 的环境覆盖。App 目录很久未读时首次启动可能因磁盘冷读超过 180–300s；测试前读取全部文件预热或先运行 `Verify-Package.ps1`。

统一回归（推荐）：

```powershell
python .\mcp\tests\run_regression.py                      # stage-A + stage-B + gcode，全新解压并 Verify
python .\mcp\tests\run_regression.py --groups A           # 非破坏性 15 项（含 visible settings）
python .\mcp\tests\run_regression.py --tests e2e_gcode --gcode-app-dir Mozaik-copy
python .\mcp\tests\run_regression.py --exe D:\build\mozaik-mcp.exe --groups A,B
```

runner 会把每项测试日志与 `summary.json` 写入 `mcp\tests\logs\regression-<时间>-<PID>\`；成功时删除临时 stage，失败时保留。每次 run 的 work-dir/log-dir 必须唯一：默认目录名带 PID；`--work-dir` 指向已含 `stage-*` 的目录会被拒绝（可能是并发 run 或失败保留的 stage）。stray 统计与 `--cleanup-stray` 仅针对本次 run 拥有的进程：`ExecutablePath` 位于本次 stage（或 `gcode_app_dir`）下的 `Mozaik.exe`/`Optimize.exe`，以及命令行含本次 stage/gcode 夹具或测试日志目录并运行 `Start-Mozaik-Unlocked.ps1` 的 `powershell.exe`/`pwsh.exe`；work-dir 本身不是归属根。用户/系统里无关的 Mozaik/Optimize 进程只打印跳过说明，不计为 stray、不会被终止；`Terminate` 前会按 ProcessId+Name(+ExecutablePath) 复核身份。进程查询失败时 runner 直接报错退出，不会把"查不到"当成"无残留"。

## 已知技术边界

- 隐藏桌面无法打开原生 WPF 菜单；需要 `File`/`Libraries`/`Tools`/`Help` 的操作在隐藏会话返回 `requires_visible_session`。DXF 导出菜单因此当前只能在可见会话调用。
- `PrintWindow`/`WM_PRINT` 对隐藏桌面的 WPF/D3D 窗口返回空白或纯色图；`get_screenshot` 此时返回 `screenshot_unavailable`，不会返回伪造图片。可见会话可正常截图。
- 隐藏会话的保存通过关闭窗口触发 `Save Changes?` → Yes 再重新启动并重开任务实现（原生 File > Save 菜单不可用）。
- 偶发关闭时 `Mozaik.exe` 会挂起为僵尸进程（`HasExited=True` 但仍残留；`Stop-Process`/`taskkill` 无效）。启动器现改为轮询 `HasExited` 并对残留 PID 发送 WMI `Terminate`，`finally` 中 License/凭据/Paperless 恢复分步容错；runner 的 `--cleanup-stray` 也会清理归属本次 stage/gcode 夹具的残留进程与绑定本次路径的 launcher。测试后仍应检查进程与 License/CredTool 基线。
- `e2e_gcode` 在冷盘启动时可能超过 240s 启动超时并显示未命名窗口；`run_regression.py` 会在 gcode 前按 8KB 预读 App 目录全部文件，避免把冷读误判为启动失败。
- `ui_input` 只发送目标窗口消息（`PostMessage`/`SendMessage`），不使用 `SendInput`，默认不抢焦点；复杂画布/3D 操作可能需要显式可见会话。
- `attach_session` 要求用户已打开可见 Mozaik；附加会话的 `save_job` 依赖原生菜单，当前未在可见桌面自动化测试中复验。
- 首次打包修复：`App\Data\MachineTemplates.dat` 默认模板、Sample Kitchen/Sample Job 的材料模板类别映射，避免 `Missing  in Material Library`。它们只是样例业务配置，不修改核心二进制。

## 与打包相关的文件

- 包内说明：`dist\MozaikUnlock\Mcp\README.md`
- 启动器：`dist\MozaikUnlock\Start-Mozaik-Unlocked.ps1`
- 完整分发包构建：`dist\Build-MozaikUnlockRelease.ps1`
