param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("claude", "cursor", "dsh")]
    [string]$Client,
    [string]$ServerName = "mozaik",
    [string]$ConfigPath = ""
)

$ErrorActionPreference = "Stop"
$exe = Join-Path $PSScriptRoot "mozaik-mcp.exe"
if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
    throw "mozaik-mcp.exe not found next to this script: $exe"
}
$exe = (Resolve-Path -LiteralPath $exe).Path
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"

function Backup-File([string]$path) {
    if (Test-Path -LiteralPath $path -PathType Leaf) {
        $backup = "$path.mcp-backup-$stamp"
        Copy-Item -LiteralPath $path -Destination $backup -Force
        Write-Host "Backup: $backup"
    }
}

function Update-JsonClient([string]$path) {
    $parent = Split-Path -Parent $path
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    $cfg = $null
    if (Test-Path -LiteralPath $path -PathType Leaf) {
        Backup-File $path
        $raw = Get-Content -LiteralPath $path -Raw -Encoding UTF8
        if ($raw.Trim()) { $cfg = $raw | ConvertFrom-Json } else { $cfg = New-Object psobject }
    } else {
        $cfg = New-Object psobject
    }
    if (-not ($cfg.PSObject.Properties.Name -contains "mcpServers")) {
        $cfg | Add-Member -NotePropertyName "mcpServers" -NotePropertyValue (New-Object psobject)
    }
    if (-not $cfg.mcpServers) { $cfg.mcpServers = New-Object psobject }
    $entry = [pscustomobject]@{
        command = $exe
        args = @()
        env = [pscustomobject]@{}
    }
    if ($cfg.mcpServers.PSObject.Properties.Name -contains $ServerName) {
        $cfg.mcpServers.$ServerName = $entry
    } else {
        $cfg.mcpServers | Add-Member -NotePropertyName $ServerName -NotePropertyValue $entry
    }
    $json = $cfg | ConvertTo-Json -Depth 30
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($path, $json, $utf8)
    Write-Host "Configured $ServerName in $path"
    Write-Host "Command: $exe"
}

function Update-DshProfile([string]$path) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "DSH profile not found: $path"
    }
    $raw = Get-Content -LiteralPath $path -Raw -Encoding UTF8
    if ($raw -match "(?m)^\s*serverName:\s*['`"]?$([regex]::Escape($ServerName))['`"]?\s*$") {
        throw "DSH profile already contains serverName '$ServerName'. Remove the existing block or choose another -ServerName."
    }
    Backup-File $path
    $escapedExe = $exe.Replace("'", "''")
    $block = @"

- insert:
    - id: mcp-$ServerName
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: '$ServerName'
        transport: stdio
        command: '$escapedExe'
        args: []
        env: {}
        toolCallTimeoutMs: 180000
"@
    Add-Content -LiteralPath $path -Value $block -Encoding UTF8
    Write-Host "Configured DSH serverName '$ServerName' in $path"
    Write-Host "DSH must be reloaded (or a new session started) before the new tools appear."
}

if (-not $ConfigPath) {
    switch ($Client) {
        "claude" { $ConfigPath = Join-Path $env:APPDATA "Claude\claude_desktop_config.json" }
        "cursor" { $ConfigPath = Join-Path $env:USERPROFILE ".cursor\mcp.json" }
        "dsh" { $ConfigPath = Join-Path $env:APPDATA "dsh-desktop\harness\profiles\desktop\cordis.patch.yml" }
    }
}

switch ($Client) {
    "claude" { Update-JsonClient $ConfigPath }
    "cursor" { Update-JsonClient $ConfigPath }
    "dsh" { Update-DshProfile $ConfigPath }
}
