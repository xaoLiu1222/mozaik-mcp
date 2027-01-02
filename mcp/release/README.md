# Mozaik MCP

`mozaik-mcp.exe` 是 Mozaik 15.0.7.0 的应用控制 MCP 服务器，通过 stdio 与 MCP 客户端通信。它随完整分发包提供，运行时不需要 Python，使用包内 `App\` 与 `Runtime\`。

## 启动方式

MCP 客户端用 stdio 启动本目录的 `mozaik-mcp.exe`，不需要额外参数。服务器会：

- 接收标准 MCP JSON-RPC（initialize / tools/list / tools/call）。
- 收到 `start_session` 后在独立隐藏桌面 `MozaikAppMcpHidden` 中启动解锁版 Mozaik，不显示窗口、不移动鼠标、不注入全局键盘、不抢前台焦点。
- 分发包内附带干净的初始 `App\State.dat`（94 字节、固定过去日期码，无用户/机器信息），全新解压后首次启动可直接进入主窗口，不再出现 `Invalid Date Codes` Notice，也不需要二次启动。若该文件被删除/损坏，MCP 的 `start_session` 仍会自动消费 `Invalid Date Codes` 提示并受控重启自有实例一次，结果中的 `startupRecovery` 说明是否发生恢复。若 240s 内仍未出现主窗口，通常是磁盘冷读变慢，预热文件或先运行 `Verify-Package.ps1`。
- 收到 `close_session` 或 stdio 断开时自动关闭自己启动的实例，并恢复 License/凭据/Paperless 状态。
- 把审计元数据写入 `%LOCALAPPDATA%\MozaikMcp\logs\audit-*.jsonl`（默认保留 14 天）；破坏性操作前的备份写入 `%LOCALAPPDATA%\MozaikMcp\backups\`（默认保留 30 天且每个对象最近 20 份）。

默认离线启动（不依赖 Cyncly 账户）。需要在线登录/云服务时使用 `start_session(online=true)`。

## 注册到 MCP 客户端

`Register-MozaikMcp.ps1` 只修改显式指定的客户端配置，并在修改前写带时间戳的备份。

```powershell
# Claude Desktop (%APPDATA%\Claude\claude_desktop_config.json)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Register-MozaikMcp.ps1 -Client claude

# Cursor (%USERPROFILE%\.cursor\mcp.json)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Register-MozaikMcp.ps1 -Client cursor

# DSH Desktop profile（开发/内部使用，建议使用独立 serverName）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Register-MozaikMcp.ps1 -Client dsh -ServerName mozaik-app

# 任意兼容 mcpServers JSON 的客户端
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Register-MozaikMcp.ps1 -Client cursor -ConfigPath D:\path\mcp.json
```

DSH 修改后需要重载 DSH 或新开会话。`mcp-config.json` 是通用 `mcpServers` 模板，`<PACKAGE_DIR>` 需替换为实际解压目录。

## 当前工具（81 个）

### 会话与任务

`start_session(mode="hidden"|"visible", online=false, startup_timeout_sec=180)`
`attach_session()`
`get_session(session_id)`
`restart_session(session_id, online=?)`
`close_session(session_id)`
`get_screenshot(session_id, ...)`
`get_task(session_id, task_id)` / `wait_task(session_id, task_id, timeout_sec=30)` / `cancel_task(session_id, task_id)`

会话内所有语义工具都必须显式传 `session_id`。长任务（Optimize 等）返回 `task_id`，用任务工具轮询；同一会话同时只运行一个长任务。

### Job / Home

`list_jobs`、`get_job`、`open_job`、`save_job`、`close_job`、`delete_job`、`restore_job`、`move_job_to_category`、`create_job`、`copy_job`、`rename_job`、`import_job`、`export_job`

- 从隐藏会话的 Mozaik 主窗口 Home 任务表读取/打开任务；`list_jobs` 返回每个任务的 JobDat `category`，可按 `Active`/`Completed`/`Lost`/`Trash`/`all` 过滤。Home 名称查找会显式切到 `All` 分类，不依赖上次停留的分类页。
- `create_job(name)` 通过 Home > New Job → Enter Name 创建并打开任务；`copy_job(job_id, new_name)`、`rename_job(job_id, new_name)` 通过 Home 行选择 + Copy/Rename 完成。新名称会做 Windows 文件夹合法性与重名校验；这些操作会先自动保存并关闭当前打开的任务。
- `move_job_to_category(job_id, category)` 通过 Home > Move To Category 在 Active/Completed/Lost/Trash 之间移动；移入 Trash 前自动备份。
- `delete_job(job_id)` 备份后经 Move To Category 移入 Trash；`permanent=True` 再在 Trash 中通过 Delete + 确认永久移除目录。`restore_job(job_id, category="Active")` 从 Trash 恢复到 Active/Completed/Lost。
- 复制/重命名的完成提示 `Done.` 自动确认；复制后 Home 网格自动刷新。需要重命名刚复制的任务时，如果 Home 行尚未生成，会自动重新载入 Home 再定位。
- `export_job(job_id, dest_dir, overwrite=False)` 通过 Home → Export Job 打开 in-process folder picker（class `#32770`，路径框 `1152`，选择按钮 `1`），将任务复制到 `<dest_dir>\<job_id>`；目标已存在时必须传 `overwrite=true`，会先备份到 `backups/job_export/<job>/...` 并接受 app 的覆盖 Warning。目标目录可自动创建；拒绝 App/Jobs 目录、系统目录、盘根和 UNC/设备路径。
- `import_job(source_path, overwrite=False)` 通过 Home → Import Job 的 folder picker 导入含 `JobDat.dat` 的文件夹；目标 job 已存在时需 `overwrite=true`（先备份并替换）；`Success` 对话框自动确认。返回 imported/opened/jobId/backup。
- `Success` 与 `Done.`/`Notice` 一样作为已知信息对话框自动确认。
- 切换、保存或关闭任务前自动处理 `Save Changes?` 自动保存。
- `JobDat.dat`、文件清单、Optimize run 文件只读解析。

### Cutlist / Pricing / Settings / Optimize / CNC

`get_settings`、`get_cutlist`、`get_pricing`、`run_pricing`、`export_pricing_csv`、`optimize_start`、`optimize_list_runs`、`optimize_get_run`、`gcode_start`、`cnc_list_posts`、`cnc_request_post`

- `export_pricing_csv(dest_path, run_name=?, overwrite=False)`：Pricing 标签 → `PricingTemplate_ComboBox` 选择定价 run（默认为 Pricing.dat 最新 run，组合框列表包含 run 名 + `+ Select Template`）→ 等 Export_Button enabled → 打开 `Location to Save CSV File`（#32770，Edit 1001，Button 1）→ 写入 CSV → 自动确认 `Finished`。要求 dest_path 为现有安全目录下的 `.csv` 绝对路径；已存在默认 `output_exists`，`overwrite=true` 时先备份 `pricing_csv` 再替换。返回 runName/bytes/lineCount/preview/backup。
- `run_pricing(run_name=?, template=?, room=?)` 通过 Pricing → Create Pricing Run 打开 `New Pricing Template Run`（RunNameTextBox/TemplateComboBox/RoomComboBox）；提交时为 `Please Wait` 进度窗口等待，完成后通过关闭/保存/重启/重开将内存 Pricing 结果写入 `Pricing.dat`，并返回最新 run 与备份；期间出现的材料估算 Notice 收集在 messages 中。

- `get_settings` 只读解析 `App\Settings` 下的 XML 设置与当前任务的打印/视图设置。
- `get_cutlist` 读取 Cutlist 标签页 DataGrid 的列、可见行和结构化字段。
- `get_pricing` 解析 `Pricing.dat`，返回运行摘要及最新运行的非零项目。
- `optimize_start` 先自动保存/重启并重开当前任务，再异步执行 Cutlist → Optimize → 运行排料 → 等待 Pattern；返回 `task_id`。任务的成功结果包含 `runTitle`、`patterns`、`notices` 和 Optimize 窗口句柄。
- `gcode_start` 从当前已加载的 Optimize run 生成 GCode（异步）：可选 `material`、`create_labels`、`flipped_sheets`、`individual_flipped`；自动处理 GCode Options、Squaring Cut Options 与 Complete。机器 post 缺失时返回 `post_file_missing`。结果列出该任务目录中生成/更新的 `.TAP`、标签图与 XML 等文件。
- `cnc_list_posts` 列出 App 的 `.pop` 与同名 `.AL`；`cnc_request_post` 打开下载页面（可见会话）。
- 首个实测流程：`start_session` → `open_job("Sample Kitchen")` → `get_cutlist` → `get_pricing` → `optimize_start` → 等待任务 → `gcode_start`（带测试 post/AL）→ 4 个 `.TAP` + 24 个 JPG 标签 + XML → `close_session`。

### Render / Settings

`render_history`、`render_options`

- `render_history` 只读解析 `RenderHistory.xml`，返回批次、状态与图片路径。
- `render_options` 打开 Room Viewer 的 Render 页、读取按钮/开关/配额等可见控件后关闭 Room Viewer（用于后续渲染操作与状态检查）。

### Read-only catalogs（文件解析，不操作界面）

`get_rooms`、`get_saved_views`、`list_room_templates`、`list_product_library`、`list_libraries`、`get_library_item`、`get_exports`

- `get_rooms` 解析当前/指定任务的 `Room*.des`：房间名称、尺寸参数子集、墙体、产品/顶板/线条计数等；忽略 `.bak/.bak2/.sbk`。
- `get_saved_views` 解析 `SavedViews.xml`，兼容 `RoomUniqueId`/`RoomIndex` 两种房间引用，可按房间过滤。
- `list_room_templates` 返回 `RoomParmsTemplates.dat`、`RoomSettingsTemplates.dat` 的模板清单。
- `list_product_library` 解析 `Product Libraries/*/Library.ndx` 节点树；`list_libraries` 支持 materials、material_templates、texture_groups、door_profiles、drawers、parts、notes、products、inserts，带分页/过滤/缺失库报告；`get_library_item` 按名称或 ID 取单条。
- `get_exports` 只读盘点任务已有报告/导出文件、报表模板、标签模板及 Paperless 配置与配置输出目录中的 `.mzkasy/.mzkcut/.mzkord` 文件；不触发导出。
- 这些是只读文件工具，不依赖可见会话；文件在未保存前可能落后于内存状态。

### Design / Room（隐藏会话已验证基础交互）

`select_room`、`room_viewer`、`rename_room`、`product_viewer`、`update_room_settings`、`autobuild_tops`、`autobuild_molding`、`create_room`、`clear_room`、`save_current_view`

- `save_current_view(name, room=None, save=True)`：Room Viewer 3D View → `BtnViewSaveView` → `Save Current View`（MyAddSavedViewDialog，AddNew_RadioButton、NewName_TextBox、OK_Button）→ 关闭 Viewer → 默认 save_job → get_saved_views 核对 SavedViews.xml；保存前查重并备份 Room 文件/SavedViews.xml。空名/重复名拒绝。

- `update_room_settings(settings, room=None, save=True)`：在 Room → Heights/Depths/Clearances 页设置字段（mm）：Heights（wallHeight/soffitHeight/baseCabinetHeight/wallCabinetHeight/fridgeCabinetHeight/rangeHoodHeight/vanityCabinetHeight/wallThickness）、Depths（wallDepth/baseDepth/tallDepth → WallCabDepth_TextBox/BaseCabDepth_TextBox/TallCabDepth_TextBox）、Clearances（fridgeClearance/windowClearance/doorClearance/rangeClearance → 对应 TextBox，允许 0）；备份 Room 文件，Save_Button + save_job + get_rooms 逐字段核对。
- `clear_room(room=None, clear=[...], save=True)`：Room → `Delete_Button`（实际打开 `Room Clear` 对话框）→ 按选项勾选 Clear All Walls/Cabinets/Appliances/Counter Tops/Moldings/Toe Skins/Rulers/Annotations（支持 `all`）→ OK → 保存重开 → counts 前后对比；先备份 Room 文件。

- `create_room(name, save=True)`：Room 标签 `Room_ComboBox` → `+ New Room` → Enter Name（`InputTextBox`/`OK_Button`）→ 在 Room 选择器重选新房间 → 默认 save_job 并核对 Room*.des；创建前备份 Room 文件。空房间可能无法打开 Room Viewer（因此不靠 Viewer 标题验证）。

- `autobuild_tops(room=None, save=True)`：Tops 标签 → 选房间 → `AutoTops_Button`；备份 Room 文件，保存重开并返回 tops/moldings 等 counts 前后对比（Sample Kitchen Room1 3→3，changed=False）。
- `autobuild_molding(room=None, selections=None, save=True)`：Molding → `AutoMold_Button` → `Automatic Molding` 对话框（`AMCeil_CheckBox` Ceiling、`AMCrown_CheckBox` Crown、`AMLRail_CheckBox` Light Rail、`AMChair_CheckBox` Chair Rail、`AMBase_CheckBox` Baseboards、`AMToeSkins_CheckBox` Toe Skins）；可指定 selections，未指定时使用当前勾选；至少一项须为 True；OK 后备份/保存/核对 counts（Sample Kitchen Room1 moldings 3→6，changed=True）。

- `select_room(room)` 在 Room 标签的 `Room_ComboBox` 中选择房间（支持 `1. Room 1` 这类带序号显示），并通过打开/关闭 Room Viewer 标题核对当前房间。
- `room_viewer(tab="3d"|"render"|"gallery", view=None, room=None, close=True)` 打开 Room Viewer，切到对应页，可选选择 Saved View，返回控件快照，默认关闭窗口。
- `rename_room(new_name, room=None, save=True)`：备份 Room*.des/SavedViews.xml，调用 Edit Room Name → Enter Name，验证 Room Viewer 标题；默认关闭→保存→重启→重开并核对磁盘 Room 名称。
- `product_viewer(product=None, tab="3d"|"top"|"front"|"left"|"right"|"back", close=True)`：Order → Products 行选择后 `ProductsThreeD_Button` 打开 `Product Viewer (<name>)`，切页并返回控件；不触发文件导出。
- 画布绘制、产品放置/编辑仍未语义化；Tops/Molding 自动构建与 Heights/Depths/Clearances 已实现（见上）。Room*.des 的只读汇总请使用 `get_rooms`。

### Render（options/history 已隐藏验证；render_start 为 online 边界）

`render_options`、`render_history`、`render_start`

- `render_start(view=None, backend="ai"|"cloud", wait_sec=60)`：离线会话直接返回 `requires_online_session`（冻结验证）；online 会话在 Room Viewer Render 页选择可选 saved view、可选 BackendToggle（cloud）、等 BtnRender enabled 后点击，并轮询 RenderHistory 新 batch；未知对话框 action_required。online 真实渲染/配额/云端结果未验证（服务端权威 + OIDC）。
- `render_options` 打开 Render 页并读取按钮/quota 控件；`render_history` 解析 RenderHistory.xml。

### Paperless / Export App Data（visible-only）

`paperless_configure`、`paperless_export`

- `paperless_configure(dest_dir)`：File → Export → Export to Apps… → Export App Data → ConfigureDevices_Button → Device Configuration（`ExportDir_TextBox` + OK_Button）；备份 ShopData.xml/AppDeviceConfigurations.xml；返回 FileLocation。**注意**：启动器 guard 在当前会话把 ShopData 指向 `%APPDATA%\Mozaik\PaperlessExport`，并在退出时恢复/删除临时 ShopData，因此配置属会话内生效（关闭后可能恢复）；输出文件仍保留在所选目录。
- `paperless_export(dest_dir=?, run_name=?, timeout=120)`：Export App Data（可选先 configure）→ ExportAll_Button → Select Drawing Template（UseCurrentDisplaySettings_RadioButton → OK）→ 轮询 FileLocation 下新 `.mzkasy/.mzkcut` 并返回文件清单/备份。
- 两者隐藏会话均返回 `requires_visible_session`（已冻结验证）；visible 路径尚未实机验收。

### Reports / Exports（部分：Pricing CSV 已隐藏验证；Cutlist/HTML/DXF 为 visible-only）

`export_pricing_csv`、`export_cutlist`、`export_html_report`、`export_dxf_sheets`

- `export_dxf_sheets(timeout=120)`：**visible session only**。File → Export → Export DXFs…，收集 job `DXFs` 下新生成/更新的 `.dxf`；隐藏会话返回 `requires_visible_session`（已冻结验证）；visible 路径尚未实机验收。

- `export_cutlist(format="csv", dest_dir)`：**visible session only**。Cutlist 标签 → File → Export → Export Cutlist… → Cutlist Export 对话框（CSV_RadioButton/Txt_RadioButton/Tiger_RadioButton/Razor_RadioButton、Loc_TextBox、Exp_Button、OK_Button）；设置目标后导出并返回目标文件清单。隐藏会话直接返回 `requires_visible_session`（已在冻结测试验证）；visible 路径尚未实机验收。
- `export_html_report(tab="cutlist")`：**visible session only**。File → Export → Export to HTML… → 可选 Cutlist Printing Options 对话框 OK → 收集 Reports/*.html；隐藏返回 `requires_visible_session`（已冻结验证）；visible 路径尚未实机验收。

### Libraries（只读清单 + visible 编辑器入口）

`list_libraries`、`get_library_item`、`open_library_editor`

- `open_library_editor(kind, close=True)`：**visible session only**。Libraries 菜单（Products/Materials/Material Templates/Texture Groups/Parts/Doors/Drawer Boxes/Hardware/Part Templates/Inserts/Shapes/Notes/Replacement Rules/Door Column Pricing/Edge Assignments）打开编辑器，返回脱敏控件快照（最多 80 项）；隐藏会话 requires_visible_session。编辑器按**正向根身份**识别：只采纳**菜单点击后新出现**且**根 `AutomationId` 等于该 `kind` 对应的 BAML 根 `x:Name`**（`_LIBRARY_EDITOR_ROOT_IDS`，如 `MyReplacementRulesDialog`、`MyMaterialsLibraryDialog`）的窗口——其它任何窗口（预存的或新弹出的 Notice/Save 提示、无 `MessageTextBox` 的选择框/进度框、其它工具窗）一律不采纳、不关闭；根 `AutomationId` 探测带短超时，探测异常视为“未确认”继续等，不会把探测失败当成安全。`windowTitle` 返回**实际运行时标题**（与 BAML 默认标题可能不同）：如 `shapes` → `"Molding Profiles"`、`replacement_rules` → `"Missing Material Replacements"`、`material_templates` 只读时 → `"Material Templates (Read Only)"`、`door_column_pricing` → `"Door Styles and Prices for Column Pricing"`、`edge_assignments` → `"Banding Edge Assignments"`。菜单通过 `menu_command(..., window_hwnd=<主窗口>, async_dispatch=True)` **异步派发**到 worker 辅助线程执行，避免叶子菜单项同步 `Invoke()` 卡在模态 `ShowDialog()` 上堵死 worker。`async_dispatch` 带**单飞锁**：上一次异步菜单序列尚未结束（例如先前打开的模态编辑器仍开着）时，新的派发会被同步拒绝——`details.menuError` 记录拒绝原因，随后候选轮询继续等待或超时返回；异步线程内菜单执行失败会写入 worker 的 stderr 日志（`menuError` 仅记录同步派发拒绝原因，不捕获异步线程内部异常）。菜单打开前的窗口快照若失败会直接报 `window_snapshot_failed`（fail-closed，绝不拿空集当快照去认窗口）。候选轮询总预算 15s（逐候选受剩余时间约束）：若到期编辑器未打开但屏幕上有仍存在的阻断提示框（锁冲突 `Warning`、读库失败 `Notice`、空库提示等），抛 `action_required`（读取提示框 `MessageTextBox` 原文消息）并把提示留给用户处理；无提示才报 `library_dialog_missing`。`close=True` 通过**非阻塞** `WM_CLOSE`（`close_window(..., non_blocking=True)`，`PostMessage` 投递后立即返回，不会在 worker 内卡在模态提示上）请求关闭，再做最多 4s 的短超时轮询：干净关闭返回 `closed:true`（同时返回 `editorStillOpen`）；若出现**本次新弹出的** `Save?`/`Save Changes?`/`Save`/`Save Changes` 提示，**不代答**任何按钮，返回 `closed:false`、`savePromptLeft:true`、`editorStillOpen` 与说明（调用前就已存在的无关 `Save` 提示不计入）；若关闭后查询窗口列表持续失败，**不会**把“查询失败”当成“已关闭”，而是返回 `closed:false` 与 `closeCheckError`。`close=False` 时窗口保持打开、`closed` 恒为 `false`。实际 CRUD 仍需通过编辑器控件或后续专用工具。

### Settings（Job Manager Settings 列可见性 + Units/Admin Center visible-only）

`get_job_manager_settings`、`update_settings`、`set_units`、`admin_center`

- `set_units(units="mm"|"in", display="fractions"|"decimals"=None, rounding="sixteenths"|"thirtyseconds"|"tenths_mm"=None)`：**visible session only**。Tools → Units… 对话框（`Millimeters_RadioButton` / `Inches_RadioButton` / `Fractions_RadioButton` / `Decimals_RadioButton` / `RoundToSixteenths_RadioButton` / `RoundToThirtySeconds_RadioButton` / `RoundToTenthsMillimeter_RadioButton` / `OK_Button`）选择并核对单选状态后 OK；隐藏返回 `requires_visible_session`。返回值含 requested/applied/before/radioStates/dialogClosed，`persistence` 为 `not_verified`（可见路径未实机验收）。
- `admin_center(enable_admin_controls=None)`：**visible session only**。Tools → Admin Center… 读取 “Enable User Admin Controls” 复选框（CheckBox name/automation_id 含 Admin）；传 bool 时按需 toggle 并回读；优先 OK_Button，否则 close_window 并标记 saved=false/note；隐藏返回 `requires_visible_session`。返回 before/after/closed/saved，persistence 为 `not_verified`。

- Home → Settings 实际打开 `Job Manager Settings`（列可见性、状态、标签等）；其中 12 个列 CheckBox 为 `Customer`、`JobAbbr`、`DateModified`、`User`、`Status`、`Tag`、`DateCreated`、`Address1`、`Address2`、`Phone`、`Email`、`Category`。
- `get_job_manager_settings` 打开对话框读取上述列布尔值并 Cancel 关闭；只读。
- `update_settings(columns={...})`：支持按列名大小写不敏感设置 True/False；先备份 `Settings` 目录文件（BackupManager kind=settings），切换后 OK，重开对话框核对，返回 updatedColumns/columnsBefore/columnsAfter/verifiedByDialogReopen/backup。重启后列设置仍保留（e2e 验证）。
- Job Manager 列更新已在隐藏会话验证；Units/Admin Center 已提供 visible-only `set_units`/`admin_center`（隐藏守卫已验证，visible 路径未实机验收）；Preferences 与其他设置仍未语义化。

### Account / License / Updates（状态 + 边界入口）

`get_account_status`、`get_update_status`、`manage_licenses`、`account_session`、`check_for_updates`、`install_update`

- `account_session(action="login"|"logout")`：**visible session only**。Help → Log in to Cyncly Account / Logout of Cyncly Account；OIDC/浏览器流程是外部的，MCP 不等待；隐藏返回 requires_visible_session。
- `check_for_updates`：**visible+online only**。Home Updates 标签 → Check for Updates；隐藏返回 requires_visible_session，离线返回 requires_online_session（本环境只验证 hidden 守卫）。
- `install_update`：始终返回 `external_boundary`；更新安装需外部更新器、UAC 与交互桌面，MCP 不自动执行。
- `manage_licenses`：**visible session only**。Help → Manage Licenses，等待 `License Computer` 窗口（LoadLicense_Button 等），返回脱敏控件清单与字段存在性（不读取/输出 License 内容），随后关闭窗口；隐藏会话返回 `requires_visible_session`（已冻结验证）；visible 路径尚未实机验收。

- `get_account_status` 只报告本地会话模式、online 开关、临时 License 文件是否存在、License 摘要（product/addons/expiration，脱敏 accountName）和 authState（offline/not_checked）；不调用网络登录，不泄露 token。
- `get_update_status` 读取 Mozaik.exe 文件版本（ctypes version.dll），返回 updateCheckPerformed=false/latestVersion=null；更新检查是 online 且服务端权威，本工具不联网。

### Order / Room 实时只读状态

`get_order`、`get_room_tab_state`

- `get_order`：切换 Order → Products，读取 `ProductsOrder_DataGrid` 行，返回 `quan/name/width/height/depth/description/fin/id` 与 rawCells。Sample Kitchen 验证 1 行：10 / 3 Drawer Bank 1-2 / 600 / 870 / 580 / 3 Drawers / Both / 1；只读不改数据。
- `get_room_tab_state`：返回当前 Room（Room Viewer 标题核对）、Heights 字段当前 UI 值（如 2,400/870...）、Save_Button/ThreeD_Button enabled 状态；适合检查未保存的界面状态。

### `ui_*` 逃生工具

`ui_windows`、`ui_tree`、`ui_find`、`ui_action`、`ui_state`、`ui_menu`、`ui_wait`、`ui_input`、`ui_window`、`ui_screenshot`

这些是受控的低层 UIA/目标窗口输入工具，覆盖尚未提供语义工具的操作。`ui_menu` 与语义菜单共用 visible 守卫：隐藏会话返回 `requires_visible_session`。Worker 已移除 `activate_window`/`switch_window` RPC 与前台激活 API；`close_app` 不自动确认 `Warning`（仅 `Notice`/`Done.`/`Success`/`Finished`）。工具结果带 `structuredContent` 和文本镜像；错误为 `isError: true` + `{error:{code,message,details}}`。`ui_find(from_descendants=true)` 用于隐藏桌面中 WPF 模板未进入普通树的面板。

## 行为与边界

- 隐藏会话不显示窗口，也不触碰当前交互桌面；`mode="visible"` 才在用户桌面显示 Mozaik，适合需要原生菜单或真实渲染窗口的操作。
- `mode="attach"`/`attach_session` 只接管已运行的可见实例，断开会话不会关闭它。
- 原生 WPF 菜单（File/Libraries/Tools/Help）在非交互隐藏桌面上打不开；需要菜单的请求会在隐藏会话返回 `requires_visible_session`，切到可见会话执行。
- 窗口截图在隐藏桌面上通常返回空白（WPF/D3D 不对非活动桌面合成）；此时 `get_screenshot` 返回 `screenshot_unavailable`，并包含窗口信息。可见会话可正常截图。
- 通过 `ui_input` 发送的是目标窗口消息（`PostMessage`/`SendMessage`），不使用系统 `SendInput`，不移动鼠标。部分 WPF 菜单和复杂画布操作仍需要 `visible` 会话。
- 未知/未建模对话框返回 `action_required`（`isError=true`），包含窗口句柄、标题、控件列表和可见时的截图；调用方可用 `ui_*` 处理后重试。
- 当前脚本/Hook 未做 Authenticode 签名；正式分发前由分发方按环境签名或加白。
- 语义工具目录将按已确认顺序扩展（Design/Room、Settings/Libraries、Reports/Exports、CNC/AutoLabel、Render、Account/System）。在未提供专门语义工具前，对应界面可通过 `ui_*` 访问。

## 环境变量

- `MOZAIK_MCP_PACKAGE_DIR`：包含 `Start-Mozaik-Unlocked.ps1`/`App\`/`Runtime\` 的分发包根目录；默认从 `mozaik-mcp.exe` 所在的 `Mcp\` 的上级目录自动识别。
- `MOZAIK_MCP_APP_DIR`、`MOZAIK_MCP_RUNTIME_ROOT`：覆盖应用/运行时目录（开发用）。
- `MOZAIK_MCP_LAUNCHER_SCRIPT`：覆盖解锁启动脚本。
- `MOZAIK_MCP_DESKTOP_NAME`：隐藏桌面名称，默认 `MozaikAppMcpHidden`。
- `MOZAIK_MCP_LOG_DIR`、`MOZAIK_MCP_BACKUP_DIR`、`MOZAIK_MCP_SCREEN_DIR`、`MOZAIK_MCP_DATA_DIR`：日志、备份、截图、数据目录。
- `MOZAIK_MCP_DISABLE_AUDIT=1`：关闭审计日志。
- `MOZAIK_MCP_AUDIT_RETENTION_DAYS`（默认 14）、`MOZAIK_MCP_BACKUP_RETENTION_DAYS`（默认 30）、`MOZAIK_MCP_BACKUP_KEEP_COUNT`（默认 20）。

## 已验证

- 源码模式与 PyInstaller 自包含 exe 均通过标准 stdio `initialize`/`tools/list`，并在隐藏桌面完成：启动 → 打开 Sample Kitchen → 读 Cutlist（27 行）→ 读 Pricing → Optimize 生成 Pattern #1–#4 → 关闭会话；退出后无 Mozaik/Optimize 进程、License 与凭据已移除。
- GCode/AutoLabel 测试使用带测试 post 的隔离副本：`gcode_start(material="16mm Painted Natural Oak Grain", create_labels=true)` 成功生成 4 个 `.TAP`、24 个 JPG 标签与 XML；使用未配置机器/材料的全新 Sample 任务时，`optimize_start` 先自动保存再排料。默认分发包不带厂商 CNC post，生成 GCode 前需安装对应机器的 `.pop`/`.AL`。
- `get_settings` 在样例 App 上读取 6 个 Settings 文件；`render_history` 读取 1 个 AI 渲染批次；`render_options` 可在隐藏桌面打开 Room Viewer Render 页并读取 Render 按钮（离线状态无可见配额标签）。
- 任务生命周期在隔离副本验证：非法名称/重名在打开对话框前被拒绝；`create_job` 创建并打开新任务；`copy_job` 生成独立副本并返回 `Job ... copied to ...` 完成消息；`rename_job` 更新磁盘目录和 Home 列表。当前 81 个工具的工具目录与调用通过隐藏桌面/stdin 测试。
- Job 导出/导入在隔离 App 副本验证：`export_job(Sample Kitchen)` 生成 39 文件目标；二次无 overwrite 返回 destination_exists；overwrite=true 时备份并确认 Warning 成功；`import_job` 通过 folder picker 导入重命名后的导出目录（`MCP Imported Job ...`），list_jobs 可见，随后 permanent delete 清理。无残留进程/License。
- Room 交互在隔离 App 副本验证：`select_room("Room 1")` 成功并经 Room Viewer 标题核对；`room_viewer(tab="3d")`/`tab="render"` 成功；`product_viewer(product="3 Drawer Bank 1-2", tab="3d")` 打开 `Product Viewer (3 Drawer Bank 1-2)` 且 tabSelected True；`rename_room("Office"→"MCP Room", save=true)` 备份、保存、重启重开并核对磁盘，随后改回 Office 恢复样例；`update_room_settings({"baseCabinetHeight": 880})` 保存后 `get_rooms` 读回 880，再恢复 870；无残留进程。
- Status 工具在隐藏离线会话验证：`get_account_status` 返回 product/addonCount 5/accountNameAvailable True、authState offline、licenseFilePresent True；`get_update_status` 返回 appVersion 15.0.7.0、onlineMode False、updateCheckPerformed False。
- Autobuild 在隔离 App 副本验证：`autobuild_tops(room="Room 1")` 备份并持久化，counts 3→3；`autobuild_molding(room="Room 1", selections={"baseboards": True})` 打开 Automatic Molding，仅 Baseboards 勾选，保存后 moldings 3→6、changed True；无残留。
- Order/Room UI status 在隐藏会话验证：`get_order` 返回 rowCount 1 与上述 8 字段；`get_room_tab_state` 返回 room Room 1、wallHeight 2,400、baseCabinetHeight 870 等字段和按钮 enabled。
- Pricing CSV 导出在隔离 App 验证：选择最新 run `MCP Pricing Test ...` 后 Export_Button enabled，SaveFileDialog 写入 648 B / 14 行 CSV，preview 为 Item/Description/QTY/Units/Amount/Total 表头；再次调用返回 output_exists；overwrite=true 备份原 CSV 并成功替换；Finished 自动确认，close 干净。
- Job Manager Settings 在隔离 App 验证：初始列状态 Customer/JobAbbr/DateModified/User/Status/Tag/DateCreated/Address1/Address2 为 True，Phone/Email/Category 为 False；`update_settings({"Phone": true})` 备份 Settings、重开对话框验证；`restart_session` 后 Phone 仍为 True；再恢复 False；关闭干净。
- Room 创建在隔离 App 验证：`create_room("MCP Scratch Room <epoch>")` 经 `+ New Room` → Enter Name → 选择新房间 → 保存重开，get_rooms 可见新房间；备份生成；关闭干净。
- Room 设置扩展在隔离 App 验证：`update_room_settings({"baseDepth": 575, "windowClearance": 55})` 保存后 get_rooms 读回 575/55，再恢复 570/50；`clear_room(room="Office", clear=["moldings"])` 备份后 Room Clear 清空，Office moldings 2→0，get_rooms 确认、保存重开持久化；关闭干净。
- Visible-only 导出在隐藏会话验证守卫：`export_cutlist`、`export_html_report`、`export_dxf_sheets`、`manage_licenses`、`paperless_configure`、`paperless_export`、`open_library_editor`、`cnc_request_post`、`check_for_updates`、`set_units`、`admin_center` 均返回 `requires_visible_session`，`install_update` 返回 `external_boundary`；visible 会话仅验证了启动、打开 Sample Kitchen、`attach_session`+`list_jobs` 与 `account_session(action="login")`（返回 `menuInvoked=true`，未弹登录页），其余 visible 工具及在线路径尚未实机验收。
- render_start 在离线隐藏会话返回 `requires_online_session`；online 渲染流程未实机验收。
- Room 保存视图在隔离 App 验证：`save_current_view("MCP Saved View <epoch>", room="Room 1")` 经 Save Current View 新建，SavedViews.xml 中 Room 1 视图数 8→9，新视图可读，备份生成；关闭干净。
- Pricing run 在隔离副本验证：`run_pricing(run_name="MCP Pricing Test ...")` 创建 `New Pricing Template Run`，穿过 `Please Wait` 估算进度，收集 3 条“parts could not be placed” Notice，保存后 `Pricing.dat` 从 6 增至 7 个 run，latestRun 为新命名 run，Pricing.dat 备份已生成。
- 只读目录在样例 App 验证：`get_rooms` 返回 Sample Kitchen 3 个房间（Order Entry/Room 1/Office）；`get_saved_views` 返回 11 条；房间模板 1+5；产品库 7 个；库计数 materials 56、material_templates 48、texture_groups 10、door_profiles 36、drawers 14、parts 53、notes 2、products 2049、inserts 29；`get_exports` 返回模板盘点。独立模块测试 136 项通过。
- 首次启动恢复：当前包已预置干净 `App\State.dat`，首次 `start_session` 直接进入主窗口；仅当 `State.dat` 缺失/无效时才会消费 `Invalid Date Codes` Notice 并在应用自行退出后受控重启自有实例一次，结果中的 `startupRecovery` 记录恢复状态。冻结 exe 的全新解压包 `e2e_categories` 已通过（包括分类移动、Trash、restore、permanent delete）。
- 分类/回收站流程验证：`move_job_to_category` 完成 Active→Completed→Lost→Active；`delete_job` 备份并移入 Trash；`restore_job` 从 Trash 恢复；`delete_job(permanent=true)` 从 Trash 永久删除并移除目录；`list_jobs(category=...)` 返回一致分类。测试完成后无残留进程/License。
- 样例数据修复：分发包的 Sample Kitchen/Sample Job 房间材料模板映射和 `Data\MachineTemplates.dat` 已设置，使默认排料能选中 CNC Router 并生成图案；`Toe Skin` 未放置会作为 Notice 返回，但不阻断 Patterns 生成。

深入设计记录见开发仓库的 `analysis\` 与 `mcp\` 文档。
