# Installs the `cli-conversation-sync` Antigravity Sidecar Plugin into %USERPROFILE%\.gemini\config\plugins\
$ErrorActionPreference = 'Stop'

$repoRoot = $PSScriptRoot
$pluginDir = Join-Path $env:USERPROFILE ".gemini\config\plugins\cli-conversation-sync"
$pyExe = (python -c "import os, sys; print(os.path.realpath(sys.executable))").Trim()
if (-not (Test-Path $pyExe)) {
    throw "Failed to resolve real python executable: $pyExe"
}

New-Item -ItemType Directory -Force -Path (Join-Path $pluginDir "scripts") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $pluginDir "sidecars\sync") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $pluginDir "skills\cli-conversation-sync") | Out-Null

Copy-Item -Force (Join-Path $repoRoot "plugin.json") (Join-Path $pluginDir "plugin.json")
Copy-Item -Force (Join-Path $repoRoot "scripts\decode_proto_wire.py") (Join-Path $pluginDir "scripts\decode_proto_wire.py")
Copy-Item -Force (Join-Path $repoRoot "scripts\cli_to_app_sync.py") (Join-Path $pluginDir "scripts\cli_to_app_sync.py")
Copy-Item -Force (Join-Path $repoRoot "skills\cli-conversation-sync\SKILL.md") (Join-Path $pluginDir "skills\cli-conversation-sync\SKILL.md")

$syncScript = Join-Path $pluginDir "scripts\cli_to_app_sync.py"
$tmpl = Get-Content (Join-Path $repoRoot "sidecars\sync\sidecar.json.template") -Raw -Encoding UTF8
$rendered = $tmpl.Replace("__PYTHON_EXE__", $pyExe.Replace("\", "\\")).Replace("__SYNC_SCRIPT__", $syncScript.Replace("\", "\\"))
[System.IO.File]::WriteAllText((Join-Path $pluginDir "sidecars\sync\sidecar.json"), $rendered, (New-Object System.Text.UTF8Encoding($false)))

Write-Output "Installed plugin to: $pluginDir"
Write-Output "Python executable:   $pyExe"
Write-Output "Next step: Open Antigravity App -> Plugins -> ensure 'cli-conversation-sync' is enabled."
