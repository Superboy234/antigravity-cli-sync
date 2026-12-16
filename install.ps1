# Installs the `cli-conversation-sync` Antigravity Sidecar Plugin into %USERPROFILE%\.gemini\config\plugins\
$ErrorActionPreference = 'Stop'

$repoRoot = $PSScriptRoot
$pluginDir = Join-Path $env:USERPROFILE ".gemini\config\plugins\cli-conversation-sync"
$pyExe = (python -c "import os, sys; print(os.path.realpath(sys.executable))").Trim()
if (-not (Test-Path $pyExe)) {
    throw "Failed to resolve real python executable: $pyExe"
}

foreach ($relDir in @("assets", "scripts", "ui", "sidecars\sync", "sidecars\settings", "skills\cli-conversation-sync")) {
    New-Item -ItemType Directory -Force -Path (Join-Path $pluginDir $relDir) | Out-Null
}

Copy-Item -Force (Join-Path $repoRoot "plugin.json") (Join-Path $pluginDir "plugin.json")
Copy-Item -Force (Join-Path $repoRoot "assets\logo.svg") (Join-Path $pluginDir "assets\logo.svg")
Copy-Item -Force (Join-Path $repoRoot "scripts\decode_proto_wire.py") (Join-Path $pluginDir "scripts\decode_proto_wire.py")
Copy-Item -Force (Join-Path $repoRoot "scripts\cli_to_app_sync.py") (Join-Path $pluginDir "scripts\cli_to_app_sync.py")
Copy-Item -Force (Join-Path $repoRoot "scripts\settings_ui.py") (Join-Path $pluginDir "scripts\settings_ui.py")
Copy-Item -Force (Join-Path $repoRoot "scripts\settings_modal_bridge.py") (Join-Path $pluginDir "scripts\settings_modal_bridge.py")
Copy-Item -Force (Join-Path $repoRoot "skills\cli-conversation-sync\SKILL.md") (Join-Path $pluginDir "skills\cli-conversation-sync\SKILL.md")

foreach ($uiFile in @("index.html", "app.js", "styles.css", "preload_fallback.js", "settings_modal_injector.js")) {
    Copy-Item -Force (Join-Path $repoRoot "ui\$uiFile") (Join-Path $pluginDir "ui\$uiFile")
}

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Render-SidecarTemplate {
    param(
        [string]$TemplatePath,
        [string]$OutputPath,
        [hashtable]$Replacements
    )
    $text = Get-Content $TemplatePath -Raw -Encoding UTF8
    foreach ($key in $Replacements.Keys) {
        $escapedVal = ([string]$Replacements[$key]).Replace("\", "\\").Replace('"', '\"')
        $text = $text.Replace($key, $escapedVal)
    }
    $null = $text | ConvertFrom-Json
    [System.IO.File]::WriteAllText($OutputPath, $text, $utf8NoBom)
}

$syncScript = Join-Path $pluginDir "scripts\cli_to_app_sync.py"
Render-SidecarTemplate `
    -TemplatePath (Join-Path $repoRoot "sidecars\sync\sidecar.json.template") `
    -OutputPath (Join-Path $pluginDir "sidecars\sync\sidecar.json") `
    -Replacements @{
        "__PYTHON_EXE__"  = $pyExe
        "__SYNC_SCRIPT__" = $syncScript
    }

$settingsScript = Join-Path $pluginDir "scripts\settings_ui.py"
Render-SidecarTemplate `
    -TemplatePath (Join-Path $repoRoot "sidecars\settings\sidecar.json.template") `
    -OutputPath (Join-Path $pluginDir "sidecars\settings\sidecar.json") `
    -Replacements @{
        "__PYTHON_EXE__"         = $pyExe
        "__SETTINGS_UI_SCRIPT__" = $settingsScript
    }

Write-Output "Installed plugin to: $pluginDir"
Write-Output "Python executable:   $pyExe"
Write-Output "Sidecars installed:  sync (background watcher), settings (native Settings Web UI)"
Write-Output "Settings UI (App):   sidecar://cli-conversation-sync/settings/"
Write-Output "Settings UI (Web):   python `"$settingsScript`" --open"
Write-Output "Next step: Open Antigravity App -> Plugins -> ensure 'cli-conversation-sync' (both sync & settings sidecars) is enabled."
