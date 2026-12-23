#!/usr/bin/env python3
"""Static and functional tests for install.ps1 and install.sh.

Static checks always run. Functional tests execute an installer, but only

* with an explicit target override that points inside the per-test temp dir, and
* with HOME / USERPROFILE / APPDATA / LOCALAPPDATA redirected to a throw-away
  directory in that temp dir,

so even a bug in the override handling cannot reach a real ``~/.gemini``.
The installers are never run against their default target; the default is only
checked statically.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, Union

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_PS1 = REPO_ROOT / "install.ps1"
INSTALL_SH = REPO_ROOT / "install.sh"

IS_WINDOWS = os.name == "nt"
# Shared CI boxes can take many seconds just to start a PowerShell host.
RUN_TIMEOUT = 600

SIDECARS = (
    # (sidecar name, script placeholder, script file)
    ("sync", "__SYNC_SCRIPT__", "cli_to_app_sync.py"),
    ("settings", "__SETTINGS_UI_SCRIPT__", "settings_ui.py"),
)
PLACEHOLDER_RE = re.compile(r"__[A-Z][A-Z0-9_]*__")


# --------------------------------------------------------------------------- helpers


def _read_text(path: Path) -> str:
    """Reads a repo text file with newlines normalised (Windows checkouts may be CRLF)."""
    return path.read_bytes().decode("utf-8").replace("\r\n", "\n")


def _decode(data: Optional[bytes]) -> str:
    return (data or b"").decode("utf-8", errors="replace")


def _powershell_hosts() -> List[Tuple[str, str]]:
    """Returns [(name, path)] for Windows PowerShell 5.1 and PowerShell 7+ when present."""
    hosts: List[Tuple[str, str]] = []
    for name in ("powershell", "pwsh"):
        path = shutil.which(name)
        if path:
            hosts.append((name, path))
    return hosts


def _windows_git_bash() -> Optional[str]:
    """Locates Git for Windows' bash.

    ``bash.exe`` found on PATH is deliberately ignored on Windows: System32 and
    WindowsApps carry the WSL launcher, which would run the installer inside a
    Linux distribution with that distribution's real HOME.
    """
    roots: List[Path] = []
    git = shutil.which("git")
    if git:
        parents = Path(git).resolve().parents
        roots.extend(parents[i] for i in range(1, min(4, len(parents))))
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        base = os.environ.get(var)
        if base:
            roots.append(Path(base) / "Git")
    for root in roots:
        candidate = root / "bin" / "bash.exe"
        if candidate.is_file() and (root / "usr" / "bin" / "bash.exe").is_file():
            return str(candidate)
    return None


_BASH_CACHE: List[Optional[str]] = []


def _usable_bash() -> Optional[str]:
    """Returns a POSIX bash that is safe to run install.sh with, or None."""
    if _BASH_CACHE:
        return _BASH_CACHE[0]
    found: Optional[str] = None
    if IS_WINDOWS:
        candidate = _windows_git_bash()
    elif sys.platform == "darwin" and os.access("/bin/bash", os.X_OK):
        # The system bash (3.2) is what a stock macOS user gets from `#!/usr/bin/env bash`.
        candidate = "/bin/bash"
    else:
        candidate = shutil.which("bash")
    if candidate:
        try:
            proc = subprocess.run(
                [candidate, "-c", "command -v cp mkdir mv rm >/dev/null && uname -s && echo usable"],
                capture_output=True,
                timeout=RUN_TIMEOUT,
                check=False,
            )
            out = _decode(proc.stdout)
            if proc.returncode == 0 and "usable" in out:
                if not IS_WINDOWS or out.lstrip().upper().startswith(("MINGW", "MSYS")):
                    found = candidate
        except (OSError, subprocess.SubprocessError):
            found = None
    _BASH_CACHE.append(found)
    return found


def _run_powershell_snippet(host_path: str, snippet: str, env: Dict[str, str]) -> subprocess.CompletedProcess:
    """Runs an inline PowerShell snippet (never an installer) without any quoting hazards."""
    encoded = base64.b64encode(snippet.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        [host_path, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
        capture_output=True,
        env=env,
        timeout=RUN_TIMEOUT,
        check=False,
    )


def _expected_payload(source: Path) -> List[str]:
    """Every file the installers must copy, as posix relative paths, derived from the source tree."""
    rels = ["plugin.json"]
    rels += sorted("assets/" + p.name for p in (source / "assets").iterdir() if p.is_file() and not p.name.startswith("."))
    rels += sorted("scripts/" + p.name for p in (source / "scripts").glob("*.py"))
    rels += sorted("ui/" + p.name for p in (source / "ui").iterdir() if p.is_file() and not p.name.startswith("."))
    rels += sorted(
        p.relative_to(source).as_posix() for p in (source / "skills").rglob("*") if p.is_file() and not p.name.startswith(".")
    )
    return rels


def _render_expected(template: Path, mapping: Dict[str, str]) -> Any:
    """Substitutes placeholders on the *parsed* template, so escaping mistakes show up as a diff."""

    def substitute(value: Any) -> Any:
        if isinstance(value, str):
            for key, replacement in mapping.items():
                value = value.replace(key, replacement)
            return value
        if isinstance(value, list):
            return [substitute(item) for item in value]
        if isinstance(value, dict):
            return {key: substitute(item) for key, item in value.items()}
        return value

    return substitute(json.loads(template.read_bytes().decode("utf-8-sig")))


def _snapshot(root: Path) -> Dict[str, Tuple[bytes, int]]:
    """Maps every file below root to (content, mtime_ns); directories appear with a trailing slash."""
    snap: Dict[str, Tuple[bytes, int]] = {}
    if not root.exists():
        return snap
    for dirpath, dirnames, filenames in os.walk(str(root)):
        base = Path(dirpath)
        for name in dirnames:
            snap[(base / name).relative_to(root).as_posix() + "/"] = (b"", 0)
        for name in filenames:
            path = base / name
            snap[path.relative_to(root).as_posix()] = (path.read_bytes(), path.stat().st_mtime_ns)
    return snap


def _files_only(snapshot: Dict[str, Tuple[bytes, int]]) -> Dict[str, bytes]:
    return {rel: content for rel, (content, _mtime) in snapshot.items() if not rel.endswith("/")}


def _make_tree_writable(root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(str(root)):
        for name in dirnames + filenames:
            try:
                os.chmod(os.path.join(dirpath, name), 0o700)
            except OSError:
                pass


# --------------------------------------------------------------------------- static checks


_PS_PARSE_SNIPPET = r"""
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:INSTALLER_TEST_PS1, [ref]$tokens, [ref]$errors)
$modern = @('AndAnd', 'OrOr', 'QuestionQuestion', 'QuestionQuestionEquals', 'QuestionDot', 'QuestionLBracket', 'QuestionMark')
$modernHits = @($tokens | Where-Object { $modern -contains $_.Kind.ToString() } | ForEach-Object { '{0} at line {1}' -f $_.Kind, $_.Extent.StartLineNumber })
$paramNames = @()
if ($ast.ParamBlock) {
    $paramNames = @($ast.ParamBlock.Parameters | ForEach-Object { $_.Name.VariablePath.UserPath })
}
$result = @{
    errors       = @($errors | ForEach-Object { '{0} (line {1})' -f $_.Message, $_.Extent.StartLineNumber })
    modernTokens = $modernHits
    params       = $paramNames
}
$result | ConvertTo-Json -Compress -Depth 4
"""


class InstallerStaticTests(unittest.TestCase):
    """Checks that never execute an installer."""

    maxDiff = None

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy-inst-static-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.ps1_text = _read_text(INSTALL_PS1)
        self.sh_text = _read_text(INSTALL_SH)

    def _sh_shell_lines(self) -> List[str]:
        """install.sh without comment-only lines and without here-document bodies (embedded Python)."""
        lines: List[str] = []
        terminator: Optional[str] = None
        for line in self.sh_text.split("\n"):
            if terminator is not None:
                if line.strip() == terminator:
                    terminator = None
                continue
            if line.lstrip().startswith("#"):
                continue
            lines.append(line)
            match = re.search(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1", line)
            if match:
                terminator = match.group(2)
        return lines

    def test_ps1_parses_cleanly_without_powershell7_only_syntax(self) -> None:
        hosts = _powershell_hosts()
        if not hosts:
            self.skipTest("no PowerShell host (powershell / pwsh) on PATH")
        home = self.tmp / "home"
        home.mkdir()
        env = dict(os.environ)
        env.update({"HOME": str(home), "USERPROFILE": str(home), "INSTALLER_TEST_PS1": str(INSTALL_PS1)})
        for name, path in hosts:
            with self.subTest(host=name):
                proc = _run_powershell_snippet(path, _PS_PARSE_SNIPPET, env)
                self.assertEqual(proc.returncode, 0, _decode(proc.stderr))
                result = json.loads(_decode(proc.stdout).strip().splitlines()[-1])
                self.assertEqual(result["errors"], [], "install.ps1 has parse errors")
                # `&&`, `||`, `??`, `?.` and ternaries only exist in PowerShell 7+.
                self.assertEqual(result["modernTokens"], [], "install.ps1 uses PowerShell 7-only operators")
                self.assertEqual(sorted(result["params"]), ["PluginDir"])

    def test_ps1_is_pure_ascii(self) -> None:
        # Windows PowerShell 5.1 decodes a BOM-less script with the ANSI code page,
        # so any non-ASCII byte would be read differently per machine.
        raw = INSTALL_PS1.read_bytes()
        offenders = sorted({byte for byte in raw if byte >= 0x80})
        self.assertEqual(offenders, [], "install.ps1 must stay ASCII-only")

    def test_ps1_stops_on_errors(self) -> None:
        self.assertTrue(
            re.search(r"(?m)^\$ErrorActionPreference\s*=\s*'Stop'\s*$", self.ps1_text),
            "install.ps1 must set $ErrorActionPreference = 'Stop' at script level",
        )

    def test_sh_has_valid_bash_syntax(self) -> None:
        bash = _usable_bash()
        if not bash:
            self.skipTest("no usable POSIX bash")
        # A Windows checkout may carry CRLF (core.autocrlf); bash itself needs LF.
        script = self.tmp / "install.sh"
        script.write_bytes(INSTALL_SH.read_bytes().replace(b"\r\n", b"\n"))
        proc = subprocess.run([bash, "-n", script.as_posix()], capture_output=True, timeout=RUN_TIMEOUT, check=False)
        self.assertEqual(proc.returncode, 0, _decode(proc.stderr))

    def test_sh_uses_strict_mode_and_env_shebang(self) -> None:
        lines = self.sh_text.split("\n")
        self.assertEqual(lines[0], "#!/usr/bin/env bash")
        self.assertIn("set -euo pipefail", lines)

    @unittest.skipIf(IS_WINDOWS, "a Windows checkout may legitimately be CRLF (core.autocrlf)")
    def test_sh_has_lf_line_endings(self) -> None:
        self.assertNotIn(b"\r", INSTALL_SH.read_bytes(), "install.sh must be LF-only or bash cannot run it")

    def test_sh_avoids_bash4_and_gnu_only_constructs(self) -> None:
        # macOS ships bash 3.2 and BSD userland.
        forbidden = {
            r"\b(mapfile|readarray|coproc)\b": "bash 4+ builtin",
            r"\b(declare|local|typeset)\s+-[A-Za-z]*[Ang]": "bash 4+ declare flag (-A / -n / -g)",
            r"\$\{[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?(,,?|\^\^?)": "bash 4+ case-conversion expansion",
            r"\$\{[A-Za-z_][A-Za-z0-9_]*@[A-Za-z]\}": "bash 4.4+ parameter transformation",
            r"&>>|\|&": "bash 4+ redirection shorthand",
            r"\[\[\s+-v\s": "bash 4.2+ [[ -v ]]",
            r"\breadlink\s+-f\b|(?<![\w.])realpath\s": "GNU-only path resolution",
            r"\bsed\s+(-[A-Za-z]*\s+)*-i\b": "sed -i differs between GNU and BSD",
            r"\b(cp|mv|ln)\s+(-[A-Za-z]*\s+)*-[A-Za-z]*[tT]\b": "GNU-only cp/mv/ln -t / -T",
            r"\bmktemp\s+(-[A-Za-z]*\s+)*--": "GNU-only mktemp long option",
            r"\b(grep|sed)\s+(-[A-Za-z]*\s+)*-[A-Za-z]*P\b": "GNU-only PCRE flag",
            r"\bdate\s+(-[A-Za-z]*\s+)*-d\b|\bstat\s+(-[A-Za-z]*\s+)*-c\b": "GNU-only date -d / stat -c",
        }
        for number, line in enumerate(self._sh_shell_lines(), 1):
            for pattern, why in forbidden.items():
                self.assertIsNone(re.search(pattern, line), "install.sh shell line %d uses a %s: %r" % (number, why, line))

    def test_both_installers_expose_a_target_override(self) -> None:
        checks = [
            ("install.ps1", self.ps1_text, r"\[string\]\s*\$PluginDir\b"),
            ("install.ps1", self.ps1_text, r"\$env:AGY_SYNC_PLUGIN_DIR\b"),
            ("install.sh", self.sh_text, r"--plugin-dir\)"),
            ("install.sh", self.sh_text, r"--plugin-dir=\*\)"),
            ("install.sh", self.sh_text, r"\$\{AGY_SYNC_PLUGIN_DIR:-\}"),
        ]
        for name, text, pattern in checks:
            self.assertTrue(re.search(pattern, text), "%s lacks the target override (%s)" % (name, pattern))

    def test_minimum_python_matches_the_readme_in_both_installers(self) -> None:
        readme = re.search(r"Python (\d+)\.(\d+)\+", _read_text(REPO_ROOT / "README.md"))
        self.assertIsNotNone(readme, "README.md no longer states the minimum Python version")
        promised = (int(readme.group(1)), int(readme.group(2)))
        ps1 = re.search(r"(?m)^\$minPythonVersion\s*=\s*\[version\]'(\d+)\.(\d+)'", self.ps1_text)
        self.assertIsNotNone(ps1, "install.ps1 does not declare $minPythonVersion")
        self.assertEqual((int(ps1.group(1)), int(ps1.group(2))), promised)
        sh_major = re.search(r"(?m)^PY_MIN_MAJOR=(\d+)$", self.sh_text)
        sh_minor = re.search(r"(?m)^PY_MIN_MINOR=(\d+)$", self.sh_text)
        self.assertTrue(sh_major and sh_minor, "install.sh does not declare PY_MIN_MAJOR / PY_MIN_MINOR")
        self.assertEqual((int(sh_major.group(1)), int(sh_minor.group(1))), promised)

    def test_default_target_stays_under_the_home_gemini_plugins_dir(self) -> None:
        # Never exercised functionally: the default is the user's live plugin directory.
        checks = [
            ("install.ps1", self.ps1_text, r"\$env:USERPROFILE[^\n]*\.gemini\\config\\plugins\\cli-conversation-sync"),
            ("install.sh", self.sh_text, r"\$\{?HOME\}?/\.gemini/config/plugins/cli-conversation-sync"),
        ]
        for name, text, pattern in checks:
            self.assertTrue(re.search(pattern, text), "%s default target changed (%s)" % (name, pattern))


# --------------------------------------------------------------------------- functional harness


_PathLike = Union[str, Path]


class _InstallerCase(unittest.TestCase):
    """Runs one installer flavour against throw-away directories only."""

    maxDiff = None
    kind = ""  # "ps1" or "sh"
    host_name = ""  # "powershell" / "pwsh" / "bash"
    host_path = ""

    # -- lifecycle

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="agy-inst-")
        self.tmp = Path(self._tmpdir.name)
        self.addCleanup(self._cleanup_tmp)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self._source: Optional[Path] = None

    def _cleanup_tmp(self) -> None:
        _make_tree_writable(self.tmp)
        try:
            self._tmpdir.cleanup()
        except OSError:
            pass

    # -- flavour specifics

    @property
    def script_name(self) -> str:
        return "install.ps1" if self.kind == "ps1" else "install.sh"

    @property
    def plugin_dir_flag(self) -> str:
        return "-PluginDir" if self.kind == "ps1" else "--plugin-dir"

    @property
    def cmd_shims(self) -> bool:
        """PowerShell on Windows finds commands through PATHEXT; POSIX shells need extension-less scripts."""
        return self.kind == "ps1" and IS_WINDOWS

    # -- source trees

    def stage_source(self, name: str = "repo") -> Path:
        """Copies the installable payload of the repo into the temp dir so a test may mutate it."""
        dest = self.tmp / name
        dest.mkdir(parents=True)
        shutil.copyfile(str(INSTALL_PS1), str(dest / "install.ps1"))
        # bash cannot execute a CRLF script, and a Windows checkout may be CRLF (core.autocrlf).
        (dest / "install.sh").write_bytes(INSTALL_SH.read_bytes().replace(b"\r\n", b"\n"))
        shutil.copyfile(str(REPO_ROOT / "plugin.json"), str(dest / "plugin.json"))
        for sub in ("assets", "scripts", "ui", "sidecars", "skills"):
            shutil.copytree(
                str(REPO_ROOT / sub),
                str(dest / sub),
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "sidecar.json"),
            )
        return dest

    def source(self) -> Path:
        """The tree to install from: the checkout itself, unless its install.sh is unusable as checked out."""
        if self._source is None:
            if self.kind == "sh" and b"\r" in INSTALL_SH.read_bytes():
                self._source = self.stage_source("checkout-lf")
            else:
                self._source = REPO_ROOT
        return self._source

    # -- fake python commands

    def make_python_shims(self, behaviours: Dict[str, str], name: str = "shims") -> Path:
        """Creates a directory of fake python commands to put on PATH.

        behaviours maps a command name to one of
          "good"            forwards to the interpreter running the tests
          "launcher"        like "good" but accepts a leading -3, as the Windows `py` launcher does
          "stub"            prints an install hint to stderr and fails, like the Microsoft Store alias
          "garbage"         succeeds but prints something that is not a version
          "version:X.Y.Z"   answers every call with that version line (an interpreter of that age)
        """
        directory = self.tmp / name
        directory.mkdir(parents=True, exist_ok=True)
        for command, behaviour in behaviours.items():
            if self.cmd_shims:
                python = '"%s"' % sys.executable
                if behaviour == "good":
                    lines = [python + " %*"]
                elif behaviour == "launcher":
                    lines = [
                        'if "%~1"=="-3" goto strip',
                        python + " %*",
                        "exit /b %ERRORLEVEL%",
                        ":strip",
                        python + " %2 %3 %4 %5 %6 %7 %8 %9",
                    ]
                elif behaviour == "stub":
                    lines = [
                        "echo Python was not found; run without arguments to install from the Microsoft Store. 1>&2",
                        "exit /b 9009",
                    ]
                elif behaviour == "garbage":
                    lines = ["echo hello from something that is not python"]
                else:
                    lines = ["echo " + behaviour.split(":", 1)[1]]
                text = "\r\n".join(["@echo off"] + lines) + "\r\n"
                self.python_shim_path(directory, command).write_text(text, encoding="oem", newline="")
            else:
                python = "'%s'" % Path(sys.executable).as_posix().replace("'", "'\\''")
                if behaviour == "good":
                    lines = ["exec " + python + ' "$@"']
                elif behaviour == "launcher":
                    lines = ['if [ "${1:-}" = "-3" ]; then shift; fi', "exec " + python + ' "$@"']
                elif behaviour == "stub":
                    lines = [
                        "echo 'Python was not found; run without arguments to install from the Microsoft Store.' >&2",
                        "exit 49",
                    ]
                elif behaviour == "garbage":
                    lines = ["echo hello from something that is not python"]
                else:
                    lines = ["echo " + behaviour.split(":", 1)[1]]
                shim = self.python_shim_path(directory, command)
                shim.write_bytes(("\n".join(["#!/bin/sh"] + lines) + "\n").encode("utf-8"))
                shim.chmod(0o755)
        return directory

    def python_shim_path(self, directory: Path, command: str) -> Path:
        return directory / (command + ".cmd" if self.cmd_shims else command)

    def good_python(self) -> Path:
        """PATH entry whose python commands all lead to the interpreter running the tests."""
        return self.make_python_shims({"python": "good", "python3": "good", "py": "launcher"}, name="good-python")

    def stub_dir(self) -> Path:
        """Stubs for every python command name.

        It is appended to the PATH prefix of *every* installer run, so a lookup the
        test did not provide for ends at a failing stub instead of at whatever
        `python` / `py` alias the machine really has.
        """
        return self.make_python_shims({"python": "stub", "python3": "stub", "py": "stub"}, name="path-stubs")

    def make_venv(self, name: str) -> Path:
        """Creates a venv (without pip) and returns its interpreter; skips when venv is unavailable."""
        import venv

        directory = self.tmp / name
        try:
            venv.EnvBuilder(with_pip=False, symlinks=not IS_WINDOWS).create(str(directory))
        except Exception as exc:  # pragma: no cover - depends on the host Python build
            self.skipTest("cannot create a venv with this interpreter: %r" % (exc,))
        python = directory / ("Scripts" if IS_WINDOWS else "bin") / ("python.exe" if IS_WINDOWS else "python")
        if not python.exists():  # pragma: no cover
            self.skipTest("venv did not produce %s" % python)
        return python

    # -- running

    def child_env(self, extra: Optional[Dict[str, str]] = None, path_prepend: Sequence[Path] = ()) -> Dict[str, str]:
        # Start from what a plain user shell has: no installer overrides and none of the
        # stdio-encoding tweaks a CI harness may carry (they would hide code-page bugs).
        dropped = ("PYTHONIOENCODING", "PYTHONUTF8", "PYTHONLEGACYWINDOWSSTDIO", "CDPATH")
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("AGY_") and key.upper() not in dropped
        }
        home = str(self.home)
        env["HOME"] = home
        env["USERPROFILE"] = home
        env["APPDATA"] = os.path.join(home, "AppData", "Roaming")
        env["LOCALAPPDATA"] = os.path.join(home, "AppData", "Local")
        if IS_WINDOWS:
            drive, tail = os.path.splitdrive(home)
            env["HOMEDRIVE"] = drive
            env["HOMEPATH"] = tail or "\\"
        env["PATH"] = os.pathsep.join([str(p) for p in path_prepend] + [env.get("PATH", "")])
        if extra:
            env.update(extra)
        return env

    def _assert_inside_tmp(self, path: Path) -> None:
        resolved = Path(os.path.abspath(str(path)))
        root = Path(os.path.abspath(str(self.tmp)))
        if root != resolved and root not in resolved.parents:
            self.fail("refusing to run an installer against %s (outside %s)" % (resolved, root))

    def run_installer(
        self,
        source: Path,
        target: Optional[_PathLike],
        *,
        args: Sequence[str] = (),
        env: Optional[Dict[str, str]] = None,
        path_prepend: Sequence[Path] = (),
        cwd: Optional[Path] = None,
    ) -> subprocess.CompletedProcess:
        """Runs the installer found in `source`.

        `target` is passed as the explicit override; pass None only together with
        AGY_SYNC_PLUGIN_DIR in `env` (the env-var form of the override).
        """
        script = source / self.script_name
        text = _read_text(script)
        marker = "PluginDir" if self.kind == "ps1" else "--plugin-dir"
        if marker not in text or "AGY_SYNC_PLUGIN_DIR" not in text:
            self.fail("%s has no target override; refusing to execute it" % script)
        child_env = self.child_env(env, list(path_prepend) + [self.stub_dir()])
        for var in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
            self._assert_inside_tmp(Path(child_env[var]))
        base = Path(str(cwd or self.tmp))
        self._assert_inside_tmp(base)
        if target is None:
            override = child_env.get("AGY_SYNC_PLUGIN_DIR", "")
            if not override:
                self.fail("refusing to run an installer without an explicit target override")
            self._assert_inside_tmp(base / override)
        else:
            self._assert_inside_tmp(base / str(target))
        if self.kind == "ps1":
            command = [self.host_path, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)]
        else:
            command = [self.host_path, script.as_posix()]
        if target is not None:
            command += [self.plugin_dir_flag, str(target)]
        command += list(args)
        return subprocess.run(
            command,
            capture_output=True,
            env=child_env,
            cwd=str(base),
            timeout=RUN_TIMEOUT,
            check=False,
        )

    def install(
        self,
        target: Optional[_PathLike],
        *,
        source: Optional[Path] = None,
        path_prepend: Optional[Sequence[Path]] = None,
        **kwargs: Any
    ) -> subprocess.CompletedProcess:
        """Runs the installer; path_prepend defaults to working python commands (the interpreter running the tests)."""
        if path_prepend is None:
            path_prepend = [self.good_python()]
        return self.run_installer(source or self.source(), target, path_prepend=path_prepend, **kwargs)

    # -- assertions

    def describe(self, proc: subprocess.CompletedProcess) -> str:
        return "exit=%s\n--- stdout ---\n%s\n--- stderr ---\n%s" % (proc.returncode, _decode(proc.stdout), _decode(proc.stderr))

    def output(self, proc: subprocess.CompletedProcess) -> str:
        """stdout + stderr without any whitespace.

        Windows PowerShell wraps error text at the console width, even in the middle
        of a word, so messages are compared with all whitespace removed.
        """
        return re.sub(r"\s+", "", _decode(proc.stdout) + _decode(proc.stderr))

    def assert_ok(self, proc: subprocess.CompletedProcess) -> None:
        self.assertEqual(proc.returncode, 0, self.describe(proc))

    def assert_failed(self, proc: subprocess.CompletedProcess) -> None:
        self.assertNotEqual(proc.returncode, 0, self.describe(proc))

    def assert_home_untouched(self) -> None:
        self.assertFalse((self.home / ".gemini").exists(), "the installer wrote to the default target under HOME")

    def assert_installed(
        self,
        target: Path,
        *,
        source: Optional[Path] = None,
        extras: Iterable[str] = (),
        python: Optional[Path] = None,
    ) -> None:
        """Asserts the complete installed layout, byte-identical payload and correct sidecar.json files."""
        source = source or self.source()
        payload = _expected_payload(source)
        expected_files = set(payload) | {"sidecars/%s/sidecar.json" % name for name, _key, _script in SIDECARS} | set(extras)
        actual_files = set(_files_only(_snapshot(target)))
        self.assertEqual(sorted(actual_files), sorted(expected_files))
        for rel in payload:
            self.assertEqual((target / rel).read_bytes(), (source / rel).read_bytes(), rel)
        python_exe = os.path.realpath(str(python or sys.executable))
        for name, key, script in SIDECARS:
            raw = (target / "sidecars" / name / "sidecar.json").read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "sidecar.json must not start with a BOM")
            text = raw.decode("utf-8")
            data = json.loads(text)
            self.assertTrue(os.path.isfile(data["command"]), data["command"])
            self.assertTrue(os.path.samefile(data["command"], python_exe), "%r is not %r" % (data["command"], python_exe))
            expected = _render_expected(
                source / "sidecars" / name / "sidecar.json.template",
                {"__PYTHON_EXE__": data["command"], key: str(target / "scripts" / script)},
            )
            self.assertEqual(data, expected)
            scripts = [arg for arg in data["args"] if arg.endswith(".py")]
            self.assertEqual(len(scripts), 1, data["args"])
            self.assertTrue(os.path.isfile(scripts[0]), scripts[0])
            self.assertIsNone(PLACEHOLDER_RE.search(text), "unreplaced placeholder in %s sidecar.json" % name)


class _CoreBehaviour:
    """Behaviour every installer flavour must share; runs for every available host."""

    def test_fresh_install_rerun_and_repair(self) -> None:
        target = self.tmp / "target"
        proc = self.install(target)
        self.assert_ok(proc)
        self.assertIn(str(target), _decode(proc.stdout))
        self.assert_installed(target)
        self.assert_home_untouched()
        first = _files_only(_snapshot(target))

        # Running again changes nothing.
        self.assert_ok(self.install(target))
        self.assertEqual(_files_only(_snapshot(target)), first)

        # Upgrading over a damaged / older install repairs it and keeps unrelated user files.
        (target / "scripts" / "cli_to_app_sync.py").write_text("# stale\n", encoding="utf-8")
        (target / "ui" / "app.js").unlink()
        (target / "sidecars" / "sync" / "sidecar.json").write_text("{ broken", encoding="utf-8")
        extras = {
            "notes.txt": b"keep me",
            "scripts/__pycache__/cli_to_app_sync.cpython-312.pyc": b"\x00pyc",
            "sidecars/custom/sidecar.json": b"{}",
        }
        for rel, content in extras.items():
            path = target / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.assert_ok(self.install(target))
        self.assert_installed(target, extras=extras)
        for rel, content in extras.items():
            self.assertEqual((target / rel).read_bytes(), content, rel)
        self.assert_home_untouched()

    def test_env_override_and_command_line_precedence(self) -> None:
        from_env = self.tmp / "from-env"
        from_cli = self.tmp / "from-cli"

        proc = self.install(None, env={"AGY_SYNC_PLUGIN_DIR": str(from_env)})
        self.assert_ok(proc)
        self.assert_installed(from_env)

        shutil.rmtree(str(from_env))
        proc = self.install(from_cli, env={"AGY_SYNC_PLUGIN_DIR": str(from_env)})
        self.assert_ok(proc)
        self.assert_installed(from_cli)
        self.assertFalse(from_env.exists(), "the command-line override must win over AGY_SYNC_PLUGIN_DIR")
        self.assert_home_untouched()

    def test_python_from_path_skips_stubs_and_old_interpreters(self) -> None:
        # Whatever order the installer tries them in, `python` and `python3` are unusable here
        # (a Store-style stub and a 3.8) and only the `py -3` launcher leads to a real interpreter.
        shims = self.make_python_shims({"python": "stub", "python3": "version:3.8.10", "py": "launcher"})
        target = self.tmp / "target"
        proc = self.install(target, path_prepend=[shims])
        self.assert_ok(proc)
        self.assert_installed(target)
        self.assert_home_untouched()

    def test_special_characters_in_source_and_target_paths(self) -> None:
        # Spaces, wildcard, quoting and expansion characters, a list separator and CJK / accented letters.
        awkward = "a  b [v] (p) & 'q' $HOME `id` $(id) %PATH% ;x, #! \u00e9 \u6e2c\u8a66"
        if not IS_WINDOWS:
            awkward += ' "dq" * ? \\ <>|'
        source = self.stage_source("src " + awkward)
        target = self.tmp / ("dst " + awkward) / "plugin"
        proc = self.install(target, source=source)
        self.assert_ok(proc)
        self.assert_installed(target, source=source)
        self.assert_home_untouched()

    def test_relative_target_with_trailing_separator(self) -> None:
        cwd = self.tmp / "some where"
        cwd.mkdir()
        proc = self.install(os.path.join("rel dir", "plugin") + os.sep, cwd=cwd)
        self.assert_ok(proc)
        self.assert_installed(cwd / "rel dir" / "plugin")
        self.assert_home_untouched()


class _ExtendedBehaviour:
    """More expensive behaviour checks; they run once per installer (primary host only)."""

    def test_rejects_bad_arguments(self) -> None:
        # An installer that merely ignored the bad argument would succeed here: PATH offers a
        # working python and AGY_SYNC_PLUGIN_DIR a valid target (inside the temp dir).
        fallback = self.tmp / "fallback"
        env = {"AGY_SYNC_PLUGIN_DIR": str(fallback)}
        bad_argument_lists = [
            [self.plugin_dir_flag, ""],  # an explicitly empty override must not silently pick another target
            [self.plugin_dir_flag + ("Typo" if self.kind == "ps1" else "-typo"), "x"],  # a typo must not be ignored
            ["stray-positional"],
        ]
        if self.kind == "sh":
            # PowerShell's own parameter binder covers these forms for install.ps1.
            bad_argument_lists += [[self.plugin_dir_flag], [self.plugin_dir_flag + "="]]
        for bad in bad_argument_lists:
            with self.subTest(args=bad):
                proc = self.install(None, args=bad, env=env)
                self.assert_failed(proc)
                self.assertFalse(fallback.exists(), self.describe(proc))
        self.assert_home_untouched()

    def test_unusable_python_fails_before_touching_the_target(self) -> None:
        target = self.tmp / "target"
        with self.subTest("old, stubbed and bogus commands on PATH"):
            shims = self.make_python_shims({"python": "stub", "python3": "version:3.8.10", "py": "garbage"})
            proc = self.install(target, path_prepend=[shims])
            self.assert_failed(proc)
            out = self.output(proc)
            self.assertIn("3.9", out)  # says what is required ...
            self.assertIn("3.8.10", out)  # ... and why the candidate it found was rejected
            self.assertFalse(target.exists(), self.describe(proc))

        with self.subTest("only Store-style stubs on PATH"):
            proc = self.install(target, path_prepend=[])
            self.assert_failed(proc)
            self.assertIn("usablePython3.9+interpreterwasfound", self.output(proc))
            self.assertFalse(target.exists(), self.describe(proc))
        self.assert_home_untouched()

    def test_interpreter_path_with_special_characters(self) -> None:
        # On Windows a venv interpreter is a real file inside the venv, so its path keeps every
        # character below; on POSIX it is a symlink and the base interpreter is rendered.
        python = self.make_venv("py [v] (p) & 'q' \u00e9 \u6e2c")
        target = self.tmp / "target"
        proc = self.install(target, path_prepend=[python.parent])
        self.assert_ok(proc)
        self.assert_installed(target, python=python)
        self.assert_home_untouched()

    def test_missing_sources_fail_before_touching_the_target(self) -> None:
        source = self.stage_source()
        target = self.tmp / "target"
        self.assert_ok(self.install(target, source=source))
        before = _snapshot(target)
        (source / "ui" / "styles.css").unlink()
        (source / "sidecars" / "settings" / "sidecar.json.template").unlink()
        for label, where in (("existing install", target), ("fresh target", self.tmp / "fresh")):
            with self.subTest(label):
                proc = self.install(where, source=source)
                self.assert_failed(proc)
                out = self.output(proc).replace("\\", "/")
                self.assertIn("ui/styles.css", out)
                self.assertIn("sidecars/settings/sidecar.json.template", out)
        self.assertEqual(_snapshot(target), before)
        self.assertFalse((self.tmp / "fresh").exists())
        self.assert_home_untouched()

    @contextlib.contextmanager
    def blocked_file(self, path: Path) -> Iterator[None]:
        """Makes replacing `path` fail while other files in the install stay replaceable."""
        if IS_WINDOWS:
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateFileW.restype = ctypes.c_void_p
            kernel32.CreateFileW.argtypes = [ctypes.c_wchar_p] + [ctypes.c_uint32] * 2 + [ctypes.c_void_p] + [ctypes.c_uint32] * 2 + [ctypes.c_void_p]
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            # GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING: readable, but not writable, deletable or renamable.
            handle = kernel32.CreateFileW(str(path), 0x80000000, 1, None, 3, 0, None)
            self.assertNotEqual(handle, ctypes.c_void_p(-1).value, ctypes.get_last_error())
            try:
                yield
            finally:
                kernel32.CloseHandle(handle)
        else:
            if os.geteuid() == 0:
                self.skipTest("directory permissions do not stop root")
            path.chmod(0o444)
            path.parent.chmod(0o555)
            try:
                yield
            finally:
                path.parent.chmod(0o755)
                path.chmod(0o644)

    def _changed_source(self) -> Path:
        """A source tree in which every payload file differs from the checkout, like a newer release."""
        source = self.stage_source("newer")
        for rel in _expected_payload(source):
            with open(str(source / rel), "ab") as stream:
                stream.write(b"\n")
        return source

    def test_failed_swap_restores_the_previous_install(self) -> None:
        target = self.tmp / "target"
        self.assert_ok(self.install(target))
        before = _files_only(_snapshot(target))
        source = self._changed_source()
        with self.blocked_file(target / "ui" / "styles.css"):
            proc = self.install(target, source=source)
        self.assert_failed(proc)
        self.assertEqual(_files_only(_snapshot(target)), before, "a failed upgrade left a mix of old and new files")
        # Nothing keeps the next attempt from succeeding.
        self.assert_ok(self.install(target, source=source))
        self.assert_installed(target, source=source)
        self.assert_home_untouched()

    def test_failed_rollback_keeps_the_old_file_and_says_where(self) -> None:
        target = self.tmp / "target"
        self.assert_ok(self.install(target))
        before = _files_only(_snapshot(target))
        victim = "scripts/decode_proto_wire.py"
        source = self._changed_source()
        script = source / self.script_name
        text = script.read_bytes().decode("utf-8")
        if self.kind == "ps1":
            step = "[System.IO.File]::Move($backup, $target)"
            broken = "if ($target -like '*decode_proto_wire.py') { throw 'simulated' }; " + step
        else:
            step = 'mv -f -- "$STAGE_DIR/old/$rel" "$PLUGIN_DIR/$rel"'
            broken = '{ [ "$rel" != %s ] && %s; }' % (victim, step)
        self.assertEqual(text.count(step), 1)
        script.write_bytes(text.replace(step, broken).encode("utf-8"))
        with self.blocked_file(target / "ui" / "styles.css"):
            proc = self.install(target, source=source)
        self.assert_failed(proc)
        (stage,) = target.glob(".install-tmp-*")
        self.assertEqual((stage / "old" / victim).read_bytes(), before[victim])
        self.assertIn(stage.name, self.output(proc))
        self.assertIn("decode_proto_wire.py", self.output(proc))
        for rel, content in before.items():
            if rel != victim:
                self.assertEqual((target / rel).read_bytes(), content, rel)

    def test_broken_template_leaves_the_target_untouched(self) -> None:
        target = self.tmp / "target"
        self.assert_ok(self.install(target))
        before = _snapshot(target)
        source = self._changed_source()
        (source / "sidecars" / "settings" / "sidecar.json.template").write_text('{"command": ', encoding="utf-8")
        self.assert_failed(self.install(target, source=source))
        self.assertEqual(_snapshot(target), before)
        fresh = self.tmp / "new parent" / "fresh"
        self.assert_failed(self.install(fresh, source=source))
        self.assertFalse(fresh.parent.exists(), "a failed first install left directories behind")
        self.assert_home_untouched()

    def test_read_only_files_are_replaced_and_directories_in_the_way_refused(self) -> None:
        target = self.tmp / "target"
        self.assert_ok(self.install(target))
        (target / "ui" / "app.js").chmod(0o444)
        source = self._changed_source()
        self.assert_ok(self.install(target, source=source))
        self.assert_installed(target, source=source)

        (target / "ui" / "app.js").chmod(0o644)
        (target / "ui" / "app.js").unlink()
        (target / "ui" / "app.js").mkdir()
        before = _snapshot(target)
        proc = self.install(target)
        self.assert_failed(proc)
        self.assertIn("directoryisintheway", self.output(proc))
        self.assertEqual(_snapshot(target), before)
        self.assert_home_untouched()

    def test_refuses_to_install_onto_the_source_directory(self) -> None:
        source = self.stage_source()
        alias = self.tmp / "alias"
        if IS_WINDOWS:
            import _winapi

            _winapi.CreateJunction(str(source), str(alias))
            self.addCleanup(os.rmdir, str(alias))
        else:
            alias.symlink_to(source, target_is_directory=True)
        spellings = [str(source), str(source) + os.sep, str(alias)]
        if IS_WINDOWS:
            spellings.append(str(source).upper())
        before = _snapshot(source)
        for spelling in spellings:
            with self.subTest(target=spelling):
                proc = self.install(spelling, source=source)
                self.assert_failed(proc)
                self.assertIn("thesourcedirectoryitself", self.output(proc))
                self.assertEqual(_snapshot(source), before)
        self.assert_home_untouched()


def _ps1_host(index: int) -> Tuple[str, str]:
    hosts = _powershell_hosts()
    return hosts[index] if index < len(hosts) else ("", "")


class _Ps1Case(_InstallerCase):
    kind = "ps1"
    host_index = 0

    def setUp(self) -> None:
        if not IS_WINDOWS:
            # install.ps1 is the Windows installer (macOS / Linux use install.sh); running it
            # under pwsh on other systems is not a supported or verified configuration.
            self.skipTest("install.ps1 functional tests need Windows")
        self.host_name, self.host_path = _ps1_host(self.host_index)
        if not self.host_path:
            self.skipTest("PowerShell host #%d not available" % self.host_index)
        super().setUp()


class Ps1PrimaryHostTests(_CoreBehaviour, _ExtendedBehaviour, _Ps1Case):
    """install.ps1 under the first available host (Windows PowerShell 5.1 when present)."""

    host_index = 0


class Ps1SecondaryHostTests(_CoreBehaviour, _Ps1Case):
    """install.ps1 under the other host (PowerShell 7+) when both are installed."""

    host_index = 1


class ShTests(_CoreBehaviour, _ExtendedBehaviour, _InstallerCase):
    """install.sh under bash (Git Bash on Windows, the system bash elsewhere)."""

    kind = "sh"
    host_name = "bash"

    def setUp(self) -> None:
        bash = _usable_bash()
        if not bash:
            self.skipTest("no usable POSIX bash (on Windows only Git for Windows' bash is accepted)")
        self.host_path = bash
        super().setUp()


if __name__ == "__main__":
    unittest.main()
