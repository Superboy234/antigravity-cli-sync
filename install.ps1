# Installs the `cli-conversation-sync` Antigravity Sidecar Plugin into %USERPROFILE%\.gemini\config\plugins\
# Pass -PluginDir <path> (or set AGY_SYNC_PLUGIN_DIR) to install into another directory instead.
# The sidecars run with the first usable Python 3.9+ among `python`, `python3` and `py -3` on PATH.
[CmdletBinding(PositionalBinding = $false)]
param(
    [string]$PluginDir
)
$ErrorActionPreference = 'Stop'

$minPythonVersion = [version]'3.9'

function Test-PythonCommand {
    # Runs one candidate and reports whether it is a usable interpreter:
    # @{ Ok = $true; Version; Executable } or @{ Ok = $false; Reason }.
    param(
        [Parameter(Mandatory = $true)][string]$Command,
        [string[]]$PrefixArguments = @()
    )
    # Line 1 is the dotted version, line 2 the real interpreter path as hex-encoded UTF-8 so that it
    # survives every console code page. The code avoids double quotes and percent signs because the
    # candidate may be a .cmd/.bat shim that re-parses its arguments.
    $probe = "import os, sys; print('.'.join(map(str, sys.version_info[:3]))); print(os.path.realpath(sys.executable).encode('utf-8').hex())"
    $lines = @()
    $exitCode = -1
    # Windows PowerShell turns the redirected stderr of a native command into a terminating error under 'Stop'.
    $ErrorActionPreference = 'Continue'
    try {
        $lines = @(& $Command @PrefixArguments '-c' $probe 2>$null | ForEach-Object { ([string]$_).Trim() } | Where-Object { $_ })
        $exitCode = $LASTEXITCODE
    } catch {
        return @{ Ok = $false; Reason = "could not be started: $($_.Exception.Message)" }
    }
    if ($lines.Count -lt 1 -or $lines[0] -notmatch '^(\d+)\.(\d+)\.(\d+)$') {
        return @{ Ok = $false; Reason = "did not answer like a Python interpreter (exit code $exitCode)" }
    }
    $versionText = $lines[0]
    $version = New-Object System.Version ([int]$Matches[1]), ([int]$Matches[2]), ([int]$Matches[3])
    if ($version -lt $minPythonVersion) {
        return @{ Ok = $false; Reason = "is Python $versionText, but Python $minPythonVersion or newer is required" }
    }
    if ($exitCode -ne 0 -or $lines.Count -lt 2 -or $lines[1] -notmatch '^([0-9a-f]{2})+$') {
        return @{ Ok = $false; Reason = "is Python $versionText but did not report its executable (exit code $exitCode)" }
    }
    $hex = $lines[1]
    $bytes = New-Object byte[] ($hex.Length / 2)
    for ($i = 0; $i -lt $bytes.Length; $i++) {
        $bytes[$i] = [Convert]::ToByte($hex.Substring(2 * $i, 2), 16)
    }
    $executable = [System.Text.Encoding]::UTF8.GetString($bytes)
    if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) {
        return @{ Ok = $false; Reason = "reported an executable that does not exist: $executable" }
    }
    return @{ Ok = $true; Version = $versionText; Executable = $executable }
}

function Resolve-PythonInterpreter {
    # Returns the full path of the first usable interpreter on PATH, or throws with every rejection reason.
    $rejected = New-Object System.Collections.Generic.List[string]
    $candidates = @(
        @{ Name = 'python'; Arguments = @() },
        @{ Name = 'python3'; Arguments = @() },
        @{ Name = 'py'; Arguments = @('-3') }
    )
    foreach ($candidate in $candidates) {
        $label = (@($candidate.Name) + $candidate.Arguments) -join ' '
        $found = Get-Command -Name $candidate.Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $found) {
            $rejected.Add("  ${label}: not found on PATH")
            continue
        }
        $result = Test-PythonCommand -Command $found.Path -PrefixArguments $candidate.Arguments
        if ($result.Ok) {
            # sidecar.json starts the resolved interpreter, not the launcher or shim, so that one has to work too.
            $direct = Test-PythonCommand -Command $result.Executable
            if ($direct.Ok) {
                return $direct.Executable
            }
            $result = @{ Ok = $false; Reason = "resolved to $($result.Executable), which $($direct.Reason)" }
        }
        $hint = ''
        if ($found.Path -like '*\Microsoft\WindowsApps\*') {
            $hint = ' (if this is the Microsoft Store alias, install Python or turn the alias off under "App execution aliases")'
        }
        $rejected.Add("  $label [$($found.Path)] $($result.Reason)$hint")
    }
    throw ("No usable Python $minPythonVersion+ interpreter was found. Install Python $minPythonVersion or newer " +
        "and make sure it is on PATH.`n" + ($rejected -join "`n"))
}

$repoRoot = $PSScriptRoot
if ($PSBoundParameters.ContainsKey('PluginDir')) {
    if ([string]::IsNullOrWhiteSpace($PluginDir)) {
        throw "-PluginDir requires a non-empty path."
    }
} elseif (-not [string]::IsNullOrWhiteSpace($env:AGY_SYNC_PLUGIN_DIR)) {
    $PluginDir = $env:AGY_SYNC_PLUGIN_DIR
} else {
    $PluginDir = Join-Path $env:USERPROFILE ".gemini\config\plugins\cli-conversation-sync"
}
# Absolute path, no wildcard expansion; the directory does not have to exist yet.
# (PowerShell variable names are case-insensitive: $pluginDir below is this same variable.)
$pluginDir = [System.IO.Path]::GetFullPath($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($PluginDir))
if ($pluginDir -ne [System.IO.Path]::GetPathRoot($pluginDir)) {
    $pluginDir = $pluginDir.TrimEnd('\', '/')
}

# Every file that is copied as is, relative to both the repository and the plugin directory.
$payload = @(
    "scripts\decode_proto_wire.py",
    "scripts\cli_to_app_sync.py",
    "scripts\settings_ui.py",
    "scripts\settings_modal_bridge.py",
    "ui\index.html",
    "ui\app.js",
    "ui\styles.css",
    "ui\preload_fallback.js",
    "ui\settings_modal_injector.js",
    "assets\logo.svg",
    "skills\cli-conversation-sync\SKILL.md",
    "plugin.json"
)
$syncTemplate = "sidecars\sync\sidecar.json.template"
$settingsTemplate = "sidecars\settings\sidecar.json.template"

# Everything that can be refused is refused here, before the target is touched.
$missing = @($payload + $syncTemplate + $settingsTemplate |
    Where-Object { -not (Test-Path -LiteralPath (Join-Path $repoRoot $_) -PathType Leaf) })
if ($missing.Count -gt 0) {
    throw ("Nothing was installed: the source tree is incomplete. Missing in ${repoRoot}:`n  " + ($missing -join "`n  "))
}
$pyExe = Resolve-PythonInterpreter
# Python compares the directories by identity, which also sees through junctions, 8.3 names and letter case.
# (The trailing "\." keeps a final backslash away from the closing quote PowerShell puts around the argument.)
$sameDirProbe = "import os, sys; a, b = sys.argv[1:]; sys.exit(3 if os.path.isdir(b) and os.path.samefile(a, b) else 0)"
& $pyExe -c $sameDirProbe (Join-Path $repoRoot '.') (Join-Path $pluginDir '.')
if ($LASTEXITCODE -eq 3) {
    throw "Nothing was installed: the target is the source directory itself ($pluginDir). Choose another -PluginDir."
} elseif ($LASTEXITCODE -ne 0) {
    throw "Nothing was installed: could not compare $repoRoot with $pluginDir (exit code $LASTEXITCODE)."
}

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Render-SidecarTemplate {
    param(
        [string]$TemplatePath,
        [string]$OutputPath,
        [hashtable]$Replacements
    )
    $text = Get-Content -LiteralPath $TemplatePath -Raw -Encoding UTF8
    foreach ($key in $Replacements.Keys) {
        $escapedVal = ([string]$Replacements[$key]).Replace("\", "\\").Replace('"', '\"')
        $text = $text.Replace($key, $escapedVal)
    }
    $null = $text | ConvertFrom-Json
    [System.IO.File]::WriteAllText($OutputPath, $text, $utf8NoBom)
}

$sidecars = @("sidecars\sync\sidecar.json", "sidecars\settings\sidecar.json")
# plugin.json comes last: on a first install the App must not find a plugin whose files are still missing.
$installFiles = @($payload | Where-Object { $_ -ne "plugin.json" }) + $sidecars + "plugin.json"
$syncScript = Join-Path $pluginDir "scripts\cli_to_app_sync.py"
$settingsScript = Join-Path $pluginDir "scripts\settings_ui.py"

# All files are prepared in a staging directory first and then moved into place one by one. The staging
# directory lives inside the target, so that every move is a rename on one volume and the App, which looks
# at the direct children of its plugins directory, never sees it as a plugin of its own.
$stageDir = Join-Path $pluginDir (".install-tmp-" + [guid]::NewGuid().ToString("N"))
$stageNew = Join-Path $stageDir "new"
$stageOld = Join-Path $stageDir "old"
$createdDirs = New-Object System.Collections.Generic.List[string]

function New-InstallDirectory {
    # Creates a directory and its missing parents and remembers them for a rollback.
    param([string]$Path)
    $missingDirs = New-Object System.Collections.Generic.Stack[string]
    while ($Path -and -not [System.IO.Directory]::Exists($Path)) {
        $missingDirs.Push($Path)
        $Path = [System.IO.Path]::GetDirectoryName($Path)
    }
    foreach ($dir in $missingDirs) {
        $null = [System.IO.Directory]::CreateDirectory($dir)
        $createdDirs.Add($dir)
    }
}

function Undo-Install {
    # Puts the target back into its previous state. Returns the files that could not be restored.
    $failed = @()
    for ($i = $installFiles.Count - 1; $i -ge 0; $i--) {
        $target = Join-Path $pluginDir $installFiles[$i]
        $backup = Join-Path $stageOld $installFiles[$i]
        try {
            if ([System.IO.File]::Exists($backup)) {
                [System.IO.File]::Delete($target)
                [System.IO.File]::Move($backup, $target)
            } elseif (-not [System.IO.File]::Exists((Join-Path $stageNew $installFiles[$i]))) {
                [System.IO.File]::Delete($target)
            }
        } catch {
            $failed += "$target ($($_.Exception.Message))"
        }
    }
    return $failed
}

$swapping = $false
$installed = $false
try {
    foreach ($relFile in $installFiles) {
        New-InstallDirectory (Split-Path -Parent (Join-Path $stageNew $relFile))
        New-InstallDirectory (Split-Path -Parent (Join-Path $stageOld $relFile))
    }
    foreach ($relFile in $payload) {
        $staged = Join-Path $stageNew $relFile
        Copy-Item -Force -LiteralPath (Join-Path $repoRoot $relFile) -Destination $staged
        [System.IO.File]::SetAttributes($staged, [System.IO.FileAttributes]::Normal)
    }
    Render-SidecarTemplate `
        -TemplatePath (Join-Path $repoRoot $syncTemplate) `
        -OutputPath (Join-Path $stageNew $sidecars[0]) `
        -Replacements @{
            "__PYTHON_EXE__"  = $pyExe
            "__SYNC_SCRIPT__" = $syncScript
        }
    Render-SidecarTemplate `
        -TemplatePath (Join-Path $repoRoot $settingsTemplate) `
        -OutputPath (Join-Path $stageNew $sidecars[1]) `
        -Replacements @{
            "__PYTHON_EXE__"         = $pyExe
            "__SETTINGS_UI_SCRIPT__" = $settingsScript
        }
    foreach ($relFile in $installFiles) {
        $target = Join-Path $pluginDir $relFile
        if ([System.IO.Directory]::Exists($target)) {
            throw "A directory is in the way of a plugin file: $target"
        }
        New-InstallDirectory (Split-Path -Parent $target)
    }

    $swapping = $true
    foreach ($relFile in $installFiles) {
        $target = Join-Path $pluginDir $relFile
        $staged = Join-Path $stageNew $relFile
        if ([System.IO.File]::Exists($target)) {
            [System.IO.File]::SetAttributes($target, [System.IO.FileAttributes]::Normal)
            [System.IO.File]::Replace($staged, $target, (Join-Path $stageOld $relFile), $true)
        } else {
            [System.IO.File]::Move($staged, $target)
        }
    }
    $installed = $true
} finally {
    $unrestored = @()
    if ($swapping -and -not $installed) {
        $unrestored = @(Undo-Install)
    }
    if ($unrestored.Count -gt 0) {
        Write-Warning ("The previous install could not be restored completely. The old files are kept in ${stageOld}:`n  " +
            ($unrestored -join "`n  "))
    } else {
        try {
            if ([System.IO.Directory]::Exists($stageDir)) {
                [System.IO.Directory]::Delete($stageDir, $true)
            }
        } catch {
            Write-Warning "Could not remove the temporary directory ${stageDir}: $($_.Exception.Message)"
        }
        if (-not $installed) {
            for ($i = $createdDirs.Count - 1; $i -ge 0; $i--) {
                try { [System.IO.Directory]::Delete($createdDirs[$i]) } catch { $null = $_ }
            }
        }
    }
}

Write-Output "Installed plugin to: $pluginDir"
Write-Output "Python executable:   $pyExe"
Write-Output "Sidecars installed:  sync (background watcher), settings (native Settings Web UI)"
Write-Output "Settings UI (App):   sidecar://cli-conversation-sync/settings/"
Write-Output "Settings UI (Web):   python `"$settingsScript`" --open"
Write-Output "Next step: Open Antigravity App -> Plugins -> ensure 'cli-conversation-sync' (both sync & settings sidecars) is enabled."
