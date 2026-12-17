"""Run the Mozaik MCP hidden-session regression suites on fresh package extractions.

Examples:
  python mcp/tests/run_regression.py                         # A + B + gcode, fresh stages
  python mcp/tests/run_regression.py --groups A              # non-destructive suite
  python mcp/tests/run_regression.py --tests e2e_gcode --gcode-app-dir Mozaik-copy
  python mcp/tests/run_regression.py --exe D:\\build\\mozaik-mcp.exe --groups A,B

All suites run with mode=hidden; each test gets its own hidden desktop name and
never receives the interactive-desktop diagnostic override.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEST_DIR = Path(__file__).resolve().parent
DEFAULT_ZIP = ROOT / "dist" / "MozaikUnlock-15.0.7.0.zip"
TAR = Path(r"C:\Windows\System32\tar.exe")
POWERSHELL = "powershell.exe"
TEST_TIMEOUT_SEC = 1800

GROUPS: dict[str, list[str]] = {
    "A": [
        "e2e_catalog", "e2e_status", "e2e_visible_exports", "e2e_visible_settings",
        "e2e_render_guard", "e2e_room_settings", "e2e_order_state", "e2e_core",
        "e2e_categories", "e2e_rooms", "e2e_pricing", "e2e_pricing_export",
        "e2e_settings_update", "e2e_fileops", "e2e_aux",
    ],
    "B": [
        "e2e_jobs", "e2e_design_auto", "e2e_saved_view", "e2e_create_room",
        "e2e_clear_room",
    ],
    "gcode": ["e2e_gcode"],
}
GROUP_ORDER = ("A", "B", "gcode")
STAGE_DIRS = {"A": "stage-A", "B": "stage-B", "gcode": "stage-G"}
STAGE_DIR_NAMES = frozenset(STAGE_DIRS.values())
KNOWN_TESTS = tuple(test for group in GROUP_ORDER for test in GROUPS[group])
STATIC_TESTS = ("test_safety_contract", "test_restart_retry", "test_readonly_catalog")
KEY_LINE = re.compile(r"^(RESULT|TOOLS|START|.*_E2E_ERROR)")

KILL_STRAY_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
function Stop-TestProcesses($procs) {
    foreach ($p in $procs) {
        try { Invoke-CimMethod -InputObject $p -MethodName Terminate -ErrorAction Stop | Out-Null } catch {}
    }
}
$appNames = @('Mozaik.exe', 'Optimize.exe')
$apps = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -in $appNames })
Stop-TestProcesses $apps
Start-Sleep -Seconds 2
$left = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -in $appNames })
if ($left.Count -gt 0) {
    $launcherPattern = '-File\s+(?:"[^"]*Start-Mozaik-Unlocked\.ps1"|\S*Start-Mozaik-Unlocked\.ps1)(\s|$)'
    $launchers = @(Get-CimInstance Win32_Process | Where-Object {
        $_.Name -eq 'powershell.exe' -and $_.CommandLine -match $launcherPattern
    })
    Stop-TestProcesses $launchers
    Start-Sleep -Seconds 2
}
"""


def _powershell(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [POWERSHELL, "-NoLogo", "-NoProfile", "-Command", script],
        cwd=str(ROOT), text=True, capture_output=True, encoding="utf-8", errors="replace",
    )


def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def select_tests(groups_arg: str, tests_arg: str) -> list[str]:
    """Resolve --groups/--tests into a canonical, de-duplicated test list.

    Explicit --tests overrides --groups. Invalid names and empty selections are
    errors rather than silently running a smaller suite.
    """
    if tests_arg:
        wanted = [t.strip() for t in tests_arg.split(",") if t.strip()]
        if not wanted:
            raise ValueError("no tests selected (--tests is empty)")
        unknown = sorted(set(wanted) - set(KNOWN_TESTS))
        if unknown:
            raise ValueError(f"unknown tests: {unknown}")
        chosen = set(wanted)
        return [test for test in KNOWN_TESTS if test in chosen]

    tokens = [g.strip() for g in (groups_arg or "").split(",")]
    if not any(tokens):
        raise ValueError("no groups selected (--groups is empty)")
    if any(not g for g in tokens):
        raise ValueError(f"empty group name in --groups: {groups_arg!r}")
    unknown_groups = sorted({g for g in tokens if g not in GROUPS})
    if unknown_groups:
        raise ValueError(f"unknown groups: {unknown_groups}")
    chosen_groups = set(tokens)
    return [test for group in GROUP_ORDER if group in chosen_groups for test in GROUPS[group]]


def stage_name_for(group: str, existing_stages: set[str]) -> str:
    """Pick the stage directory for a group.

    gcode reuses stage-A when group A is already selected; a gcode-only (or
    B+gcode) run gets its own stage-G directory and matching log names.
    """
    if group == "gcode" and "stage-A" in existing_stages:
        return "stage-A"
    return STAGE_DIRS[group]


def validate_work_dir(work_dir: Path, protected_root: Path = ROOT) -> str | None:
    """Return an error when --work-dir could clobber user/repo paths."""
    wd = Path(work_dir).resolve()
    root = Path(protected_root).resolve()
    if wd == root or wd in root.parents:
        return f"--work-dir must not be the repo root or one of its ancestors: {work_dir}"
    if wd.parent == wd:
        return f"--work-dir must not be a drive root: {work_dir}"
    if wd.exists():
        if not wd.is_dir():
            return f"--work-dir is not a directory: {work_dir}"
        unexpected = sorted(p.name for p in wd.iterdir() if p.name not in STAGE_DIR_NAMES)
        if unexpected:
            shown = ", ".join(unexpected[:5])
            return f"--work-dir contains entries not owned by the runner ({shown}): {work_dir}"
    return None


def static_test_paths() -> list[Path]:
    return [TEST_DIR / f"{name}.py" for name in STATIC_TESTS]


def stray_app_count() -> int | None:
    r = _powershell("(Get-Process Mozaik,Optimize -ErrorAction SilentlyContinue | Measure-Object).Count")
    if r.returncode != 0:
        return None
    try:
        lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
        return int(lines[-1]) if lines else 0
    except Exception:
        return None


def kill_stray_apps() -> None:
    """Terminate stray test apps; a hung Mozaik process may need WMI termination.

    Only Mozaik.exe/Optimize.exe are targeted, plus (only while one of those
    remains) powershell.exe launchers running Start-Mozaik-Unlocked.ps1.
    """
    _powershell(KILL_STRAY_PS)
    time.sleep(1)


def remove_tree(path: Path) -> bool:
    """Remove a file or directory tree, including read-only entries.

    Returns True when the path no longer exists.
    """
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        return True

    def make_writable(p: Path) -> None:
        try:
            st = os.stat(p, follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                mode = st.st_mode | stat.S_IRWXU
            else:
                mode = st.st_mode | stat.S_IWRITE | stat.S_IREAD
            os.chmod(p, mode)
        except OSError:
            pass

    if path.is_symlink() or path.is_file():
        make_writable(path)
        try:
            path.unlink()
        except OSError:
            pass
        return not path.exists() and not path.is_symlink()

    make_writable(path)
    for p in sorted(path.rglob("*"), reverse=True):
        make_writable(p)
    shutil.rmtree(path, ignore_errors=True)
    if path.exists():
        for p in sorted(path.rglob("*"), reverse=True):
            make_writable(p)
        shutil.rmtree(path, ignore_errors=True)
    return not path.exists()


def extract_package(zip_path: Path, stage: Path, log_dir: Path, exe_override: Path | None) -> Path:
    if stage.exists() and not remove_tree(stage):
        raise RuntimeError(f"could not remove existing stage: {stage}")
    stage.mkdir(parents=True)
    r = subprocess.run([str(TAR), "-xf", str(zip_path), "-C", str(stage)], text=True,
                       capture_output=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"extract failed: {r.stderr[-1000:]}")
    verify = subprocess.run(
        [POWERSHELL, "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(stage / "Verify-Package.ps1")],
        cwd=str(stage), text=True, capture_output=True, encoding="utf-8", errors="replace",
    )
    verify_log = log_dir / f"{stage.name}-verify.log"
    verify_log.write_text((verify.stdout or "") + (verify.stderr or ""), encoding="utf-8")
    if verify.returncode != 0:
        raise RuntimeError(f"Verify-Package.ps1 failed; see {verify_log}")
    exe = stage / "Mcp" / "mozaik-mcp.exe"
    if exe_override is not None:
        if not exe_override.is_file():
            raise RuntimeError(f"--exe not found: {exe_override}")
        shutil.copy2(exe_override, exe)
    return stage


def prewarm_app(app_dir: Path) -> int:
    """Touch every file so cold-disk startup does not exceed the MCP startup timeout.

    Returns the number of files read successfully; unreadable entries are
    reported and not counted.
    """
    total = 0
    warmed = 0
    failed: list[str] = []
    for p in app_dir.rglob("*"):
        if not p.is_file():
            continue
        total += 1
        try:
            with p.open("rb") as fh:
                fh.read(8192)
        except OSError as ex:
            failed.append(f"{p}: {ex}")
            continue
        warmed += 1
    print(f"[prewarm] {warmed}/{total} files under {app_dir}", flush=True)
    for item in failed[:5]:
        print(f"[prewarm] unreadable: {item}", flush=True)
    if len(failed) > 5:
        print(f"[prewarm] ... and {len(failed) - 5} more unreadable files", flush=True)
    return warmed


def run_test(stage: Path, stage_name: str, test: str, desktop: str, log_dir: Path,
             gcode_app_dir: Path | None) -> tuple[bool, int, Path]:
    log_path = log_dir / f"{stage_name}-{test}.log"
    if test == "e2e_gcode" and gcode_app_dir is None:
        log_path.write_text("SKIPPED: no --gcode-app-dir fixture\n", encoding="utf-8")
        print(f"[{stage_name}/{test}] skipped: no --gcode-app-dir", flush=True)
        return False, -1, log_path
    env = os.environ.copy()
    env["MOZAIK_MCP_EXE"] = str(stage / "Mcp" / "mozaik-mcp.exe")
    env["MOZAIK_MCP_DESKTOP_NAME"] = desktop
    # Temporary workers must stay on hidden desktops; do not inherit a diagnostic
    # opt-in that would let the launcher run on the interactive Default desktop.
    env.pop("MOZAIK_ALLOW_INTERACTIVE_DESKTOP", None)
    for key in ("MOZAIK_MCP_PACKAGE_DIR", "MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT",
                "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        env.pop(key, None)
    if test == "e2e_gcode":
        assert gcode_app_dir is not None
        env["MOZAIK_MCP_APP_DIR"] = str(gcode_app_dir)
        env["MOZAIK_MCP_RUNTIME_ROOT"] = str(stage / "Runtime")
        env["MOZAIK_MCP_LAUNCHER_SCRIPT"] = str(stage / "Start-Mozaik-Unlocked.ps1")
    started = time.time()
    try:
        r = subprocess.run([sys.executable, str(TEST_DIR / f"{test}.py")], cwd=str(ROOT), env=env,
                           text=True, capture_output=True, encoding="utf-8", errors="replace",
                           timeout=TEST_TIMEOUT_SEC)
        output = (r.stdout or "") + (r.stderr or "")
        code = r.returncode
    except subprocess.TimeoutExpired as ex:
        output = f"TIMEOUT after {TEST_TIMEOUT_SEC}s\n{_as_text(ex.stdout)}{_as_text(ex.stderr)}"
        code = 124
    log_path.write_text(output, encoding="utf-8")
    lines = [ln for ln in output.splitlines() if KEY_LINE.match(ln)]
    tail = " | ".join(lines[-3:])
    print(f"[{stage_name}/{test}] exit={code} {int(time.time() - started)}s {tail}", flush=True)
    return code == 0, code, log_path


def run_static_checks(log_dir: Path) -> tuple[list[dict], bool]:
    results: list[dict] = []
    ok = True
    for name, path in zip(STATIC_TESTS, static_test_paths()):
        log_path = log_dir / f"static-{name}.log"
        if not path.is_file():
            output = f"missing static preflight script: {path}\n"
            code = 2
        else:
            r = subprocess.run([sys.executable, str(path)], cwd=str(ROOT),
                               text=True, capture_output=True, encoding="utf-8", errors="replace")
            output = (r.stdout or "") + (r.stderr or "")
            code = r.returncode
        log_path.write_text(output, encoding="utf-8")
        tail = " | ".join(output.splitlines()[-2:])
        print(f"[static/{name}] exit={code} {tail}", flush=True)
        results.append({"group": "static", "test": f"{name}.py", "ok": code == 0,
                        "exit": code, "log": str(log_path)})
        ok = ok and code == 0
    return results, ok


def build_summary(*, started: str, package_zip: Path, exe_override: Path | None,
                  results: list[dict], ok: bool, log_dir: Path, work_dir: Path,
                  error: str | None = None, stages_kept: bool = False) -> dict:
    passed = sum(1 for r in results if r.get("ok"))
    return {
        "started": started,
        "packageZip": str(package_zip),
        "exeOverride": str(exe_override) if exe_override else None,
        "results": results,
        "ok": bool(ok),
        "passed": passed,
        "total": len(results),
        "error": error,
        "logDir": str(log_dir),
        "workDir": str(work_dir),
        "stagesKept": bool(stages_kept),
    }


def write_summary(log_dir: Path, summary: dict) -> Path:
    path = log_dir / "summary.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--package-zip", type=Path, default=DEFAULT_ZIP)
    ap.add_argument("--exe", type=Path, default=None, help="override Mcp\\mozaik-mcp.exe in fresh stages")
    ap.add_argument("--groups", default="A,B,gcode", help="comma-separated subset of A,B,gcode")
    ap.add_argument("--tests", default="", help="comma-separated explicit test names (overrides groups)")
    ap.add_argument("--gcode-app-dir", type=Path, default=ROOT / "Mozaik-copy",
                    help="App fixture for e2e_gcode (needs test .pop/.AL in Data\\CNC\\Posts)")
    ap.add_argument("--work-dir", type=Path, default=None)
    ap.add_argument("--cleanup-stray", action="store_true", help="kill stray Mozaik/Optimize processes between tests")
    ap.add_argument("--keep-stages", action="store_true")
    args = ap.parse_args(argv)

    package_zip = args.package_zip.resolve()
    if not package_zip.is_file():
        print(f"package zip not found: {args.package_zip}")
        return 2
    try:
        selected = select_tests(args.groups, args.tests)
    except ValueError as ex:
        print(f"invalid test selection: {ex}")
        return 2
    selected_set = set(selected)

    exe_override = args.exe.resolve() if args.exe else None
    if exe_override is not None and not exe_override.is_file():
        print(f"--exe not found: {args.exe}")
        return 2
    gcode_app_dir = (args.gcode_app_dir.resolve()
                     if args.gcode_app_dir and args.gcode_app_dir.is_dir() else None)
    if "e2e_gcode" in selected_set:
        fixture = gcode_app_dir / "Data" / "CNC" / "Posts" if gcode_app_dir else None
        if not fixture or not list(fixture.glob("*.pop")):
            print(f"e2e_gcode: missing post fixture under {fixture}; cannot run")
            return 2

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    work_dir = (args.work_dir or (ROOT / "work" / f"regression-{stamp}")).resolve()
    work_error = validate_work_dir(work_dir)
    if work_error:
        print(work_error)
        return 2

    stray = stray_app_count()
    if stray:
        if args.cleanup_stray:
            print(f"stray Mozaik/Optimize processes: {stray}; cleaning up")
            kill_stray_apps()
            stray = stray_app_count()
            if stray:
                print(f"stray Mozaik/Optimize processes remain after cleanup: {stray}")
                return 2
        else:
            print(f"stray Mozaik/Optimize processes: {stray}; close them or pass --cleanup-stray")
            return 2
    elif stray is None:
        print("warning: could not query running Mozaik/Optimize processes")

    log_dir = TEST_DIR / "logs" / f"regression-{stamp}"
    log_dir.mkdir(parents=True, exist_ok=True)

    results, static_ok = run_static_checks(log_dir)
    if not static_ok:
        summary = build_summary(started=stamp, package_zip=package_zip, exe_override=exe_override,
                                results=results, ok=False, log_dir=log_dir, work_dir=work_dir,
                                error="static preflight failed", stages_kept=False)
        write_summary(log_dir, summary)
        print("static checks failed; aborting")
        print(f"REGRESSION_RESULT FAIL {summary['passed']}/{summary['total']} logs={log_dir}")
        return 1

    work_dir_preexisted = work_dir.exists()
    work_dir.mkdir(parents=True, exist_ok=True)

    stages: dict[str, Path] = {}
    ok = True
    error: str | None = None
    try:
        for group in GROUP_ORDER:
            tests = [test for test in GROUPS[group] if test in selected_set]
            if not tests:
                continue
            stage_name = stage_name_for(group, set(stages))
            if stage_name not in stages:
                stages[stage_name] = extract_package(package_zip, work_dir / stage_name, log_dir, exe_override)
            stage = stages[stage_name]
            for test in tests:
                if test == "e2e_gcode":
                    if gcode_app_dir is None:
                        raise RuntimeError("e2e_gcode requires a --gcode-app-dir fixture")
                    prewarm_app(gcode_app_dir)
                ok_test, code, log_path = run_test(
                    stage, stage_name, test, f"MozaikReg-{stamp}-{group}-{test}",
                    log_dir, gcode_app_dir)
                results.append({"group": group, "test": test, "ok": ok_test,
                                "exit": code, "log": str(log_path)})
                ok = ok and ok_test
                time.sleep(1.0)
                stray = stray_app_count()
                if stray:
                    print(f"[{test}] stray Mozaik/Optimize processes: {stray}")
                    if args.cleanup_stray:
                        kill_stray_apps()
                        stray = stray_app_count()
                    if stray:
                        error = f"stray Mozaik/Optimize processes after {test}: {stray}"
                        print(f"[{test}] {error}")
                        ok = False
                        raise RuntimeError(error)
    except Exception as ex:
        if error is None:
            error = f"{type(ex).__name__}: {ex}"
        print(f"REGRESSION_ERROR {error}", flush=True)
        ok = False

    stages_kept = bool(not ok or args.keep_stages)
    if ok and not args.keep_stages:
        cleanup_ok = True
        for stage in stages.values():
            if not remove_tree(stage):
                cleanup_ok = False
        if cleanup_ok and not work_dir_preexisted:
            try:
                work_dir.rmdir()
            except OSError:
                cleanup_ok = False
        if cleanup_ok:
            print(f"[cleanup] removed stages under {work_dir}", flush=True)
        else:
            ok = False
            stages_kept = True
            error = error or f"failed to remove stage directories under {work_dir}"
            print(f"REGRESSION_ERROR {error}", flush=True)
    else:
        print(f"stages kept: {work_dir}", flush=True)

    summary = build_summary(started=stamp, package_zip=package_zip, exe_override=exe_override,
                            results=results, ok=ok, log_dir=log_dir, work_dir=work_dir,
                            error=error, stages_kept=stages_kept)
    write_summary(log_dir, summary)
    print(f"REGRESSION_RESULT {'PASS' if ok else 'FAIL'} {summary['passed']}/{summary['total']} logs={log_dir}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
