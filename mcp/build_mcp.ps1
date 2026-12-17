param(
    [string]$Python = "C:\Program Files\Python314\python.exe",
    [string]$OutputDir = ""
)
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
if (-not $OutputDir) { $OutputDir = Join-Path $repo "dist\MozaikUnlock\Mcp" }
$OutputDir = [System.IO.Path]::GetFullPath($OutputDir)
$buildRoot = Join-Path $PSScriptRoot "build\pyinstaller"
$entry = Join-Path $PSScriptRoot "server.py"
if (-not (Test-Path -LiteralPath $entry)) { throw "server.py missing" }
if (-not (Test-Path -LiteralPath $Python)) { throw "Python not found: $Python" }

& $Python -m py_compile $entry (Join-Path $PSScriptRoot "mozaik_app\server_impl.py") (Join-Path $PSScriptRoot "mozaik_app\actions.py") (Join-Path $PSScriptRoot "mozaik_app\sessions.py") (Join-Path $PSScriptRoot "mozaik_app\worker.py") (Join-Path $PSScriptRoot "mozaik_app\control.py") (Join-Path $PSScriptRoot "mozaik_app\tasks.py") (Join-Path $PSScriptRoot "mozaik_app\audit.py")
if ($LASTEXITCODE -ne 0) { throw "MCP Python sources failed compilation" }

if (Test-Path -LiteralPath $buildRoot) { Remove-Item -LiteralPath $buildRoot -Recurse -Force }
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
& $Python -m PyInstaller --noconfirm --clean --onefile --console --name mozaik-mcp `
    --distpath $OutputDir --workpath $buildRoot --specpath $buildRoot `
    --paths $PSScriptRoot --copy-metadata mcp `
    --hidden-import=comtypes.stream --hidden-import=PIL.Image --hidden-import=pywinauto `
    $entry
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }
$exe = Join-Path $OutputDir "mozaik-mcp.exe"
if (-not (Test-Path -LiteralPath $exe)) { throw "mozaik-mcp.exe was not produced" }

$release = Join-Path $PSScriptRoot "release"
foreach ($name in @("README.md", "mcp-config.json", "Register-MozaikMcp.ps1")) {
    $src = Join-Path $release $name
    if (Test-Path -LiteralPath $src) { Copy-Item -LiteralPath $src -Destination (Join-Path $OutputDir $name) -Force }
}
$info = Get-Item -LiteralPath $exe
Write-Host ("Built {0} ({1} bytes)" -f $info.FullName, $info.Length)
Write-Host ("SHA256 {0}" -f (Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash.ToLowerInvariant())
