"""Pure unit tests for run_regression.py helpers (no Mozaik or process cleanup)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_regression as rr  # noqa: E402


class SelectionTests(unittest.TestCase):
    def test_default_groups_select_all_tests_in_canonical_order(self):
        selected = rr.select_tests("A,B,gcode", "")
        self.assertEqual(len(selected), 21)
        self.assertEqual(selected[0], "e2e_catalog")
        self.assertEqual(selected[-1], "e2e_gcode")
        self.assertEqual(len(set(selected)), len(selected))

    def test_groups_are_trimmed_and_deduplicated(self):
        selected = rr.select_tests(" A , A , B ", "")
        self.assertEqual(len(selected), 20)
        self.assertNotIn("e2e_gcode", selected)

    def test_invalid_group_mixed_with_valid_is_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            rr.select_tests("A,ZZ", "")
        self.assertIn("ZZ", str(ctx.exception))

    def test_tests_override_groups_and_are_deduplicated(self):
        selected = rr.select_tests("ZZ", "e2e_gcode, e2e_categories, e2e_categories, e2e_gcode")
        self.assertEqual(selected, ["e2e_categories", "e2e_gcode"])

    def test_unknown_test_is_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            rr.select_tests("A,B", "e2e_core,e2e_typo")
        self.assertIn("e2e_typo", str(ctx.exception))

    def test_empty_selections_are_rejected(self):
        bad_cases = [
            ("", ""),
            ("A,,B", ""),
            ("A", ","),
            ("A", "   "),
            ("A", " , "),
        ]
        for groups_arg, tests_arg in bad_cases:
            with self.subTest(groups=groups_arg, tests=tests_arg):
                with self.assertRaises(ValueError):
                    rr.select_tests(groups_arg, tests_arg)


class StageNamingTests(unittest.TestCase):
    def test_stage_names(self):
        self.assertEqual(rr.stage_name_for("A", set()), "stage-A")
        self.assertEqual(rr.stage_name_for("B", set()), "stage-B")
        self.assertEqual(rr.stage_name_for("gcode", set()), "stage-G")
        self.assertEqual(rr.stage_name_for("gcode", {"stage-A"}), "stage-A")
        self.assertEqual(rr.stage_name_for("gcode", {"stage-B"}), "stage-G")
        self.assertEqual(set(rr.STAGE_DIRS), {"A", "B", "gcode"})


class RemoveTreeTests(unittest.TestCase):
    def test_remove_tree_handles_read_only_files_and_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "stage"
            nested = base / "sub" / "deep"
            nested.mkdir(parents=True)
            top = base / "a.txt"
            top.write_text("x", encoding="utf-8")
            deep = nested / "b.bin"
            deep.write_text("y", encoding="utf-8")
            os.chmod(top, stat.S_IREAD)
            os.chmod(deep, stat.S_IREAD)
            if os.name == "nt":
                os.chmod(nested, stat.S_IREAD)
            self.assertTrue(rr.remove_tree(base))
            self.assertFalse(base.exists())

    def test_remove_tree_handles_file_and_missing_path(self):
        with tempfile.TemporaryDirectory() as td:
            single = Path(td) / "single.txt"
            single.write_text("z", encoding="utf-8")
            os.chmod(single, stat.S_IREAD)
            self.assertTrue(rr.remove_tree(single))
            self.assertFalse(single.exists())
            self.assertTrue(rr.remove_tree(Path(td) / "missing"))


class WorkDirValidationTests(unittest.TestCase):
    def test_rejects_repo_root_ancestor_and_unowned_entries(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "repo"
            self.assertIsNotNone(rr.validate_work_dir(repo, protected_root=repo))
            self.assertIsNotNone(rr.validate_work_dir(tmp, protected_root=repo))

            candidate = tmp / "work" / "run"
            self.assertIsNone(rr.validate_work_dir(candidate, protected_root=repo))
            candidate.mkdir(parents=True)
            (candidate / "stage-A").mkdir()
            # A work dir that already holds a stage is a concurrent run or a kept
            # failed stage; reusing it would remove_tree a possibly-running exe
            # and let the two runs terminate each other's processes.
            err = rr.validate_work_dir(candidate, protected_root=repo)
            self.assertIsNotNone(err)
            self.assertIn("already contains runner stage directories", err)
            self.assertIn("stage-A", err)

            (candidate / "userfile.txt").write_text("keep", encoding="utf-8")
            self.assertIsNotNone(rr.validate_work_dir(candidate, protected_root=repo))

            existing_file = tmp / "file.txt"
            existing_file.write_text("x", encoding="utf-8")
            self.assertIsNotNone(rr.validate_work_dir(existing_file, protected_root=repo))
            self.assertIsNotNone(rr.validate_work_dir(Path(Path.cwd().anchor), protected_root=repo))

    def test_default_stamp_includes_pid_so_concurrent_runs_do_not_collide(self):
        """Two runs started in the same second must not share work_dir/log_dir."""
        text = (rr.TEST_DIR / "run_regression.py").read_text(encoding="utf-8")
        self.assertRegex(text, r'stamp = dt\.datetime\.now\(\)\.strftime\("%Y%m%d-%H%M%S"\) \+ f"-\{os\.getpid\(\)\}"')


class PrewarmTests(unittest.TestCase):
    def test_prewarm_counts_readable_files_only(self):
        with tempfile.TemporaryDirectory() as td:
            app = Path(td)
            (app / "a.bin").write_bytes(b"x" * 12000)
            (app / "sub").mkdir()
            (app / "sub" / "b.txt").write_text("hello", encoding="utf-8")
            (app / "sub" / "c.empty").write_bytes(b"")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                count = rr.prewarm_app(app)
            self.assertEqual(count, 3)
            self.assertIn("3/3 files", out.getvalue())

    def test_prewarm_reports_unreadable_files_without_counting_them(self):
        with tempfile.TemporaryDirectory() as td:
            app = Path(td)
            (app / "good.bin").write_bytes(b"1")
            (app / "bad.bin").write_bytes(b"2")
            orig_open = Path.open

            def fake_open(self, *args, **kwargs):
                if self.name == "bad.bin":
                    raise PermissionError("simulated unreadable file")
                return orig_open(self, *args, **kwargs)

            out = io.StringIO()
            with mock.patch.object(Path, "open", fake_open), contextlib.redirect_stdout(out):
                count = rr.prewarm_app(app)
            self.assertEqual(count, 1)
            text = out.getvalue()
            self.assertIn("1/2 files", text)
            self.assertIn("unreadable:", text)
            self.assertIn("bad.bin", text)


class StaticAndSummaryTests(unittest.TestCase):
    def test_static_preflight_names_and_paths(self):
        self.assertEqual(rr.STATIC_TESTS, ("test_safety_contract", "test_restart_retry", "test_readonly_catalog"))
        paths = rr.static_test_paths()
        self.assertEqual(len(paths), 3)
        for name, path in zip(rr.STATIC_TESTS, paths):
            self.assertEqual(path.name, f"{name}.py")
            self.assertEqual(path.parent, rr.TEST_DIR)
            self.assertTrue(path.is_file(), path)

    def test_initialize_timeout_is_longer_for_frozen_exe(self):
        """A cold one-file exe unpacks before answering initialize (26-40s observed);
        the 30s flat timeout failed the first e2e of two regression runs (E-075, E-077)."""
        from mcp_test_client import McpTestClient
        self.assertEqual(McpTestClient.INITIALIZE_TIMEOUT_PY, 30)
        self.assertGreaterEqual(McpTestClient.INITIALIZE_TIMEOUT_EXE, 90)
        self.assertGreater(McpTestClient.INITIALIZE_TIMEOUT_EXE, McpTestClient.INITIALIZE_TIMEOUT_PY)

    def test_e2e_scratch_dirs_are_removed_on_success(self):
        """e2e_fileops / e2e_pricing_export write outside --work-dir; they must clean up when passing."""
        for name in ("e2e_fileops.py", "e2e_pricing_export.py"):
            text = (rr.TEST_DIR / name).read_text(encoding="utf-8")
            with self.subTest(script=name):
                self.assertIn("from run_regression import remove_tree", text)
                self.assertRegex(text, r"if ok:\s*\n\s*from run_regression import remove_tree")

    def test_summary_shape_and_counts(self):
        results = [
            {"group": "static", "test": "test_safety_contract.py", "ok": True, "exit": 0, "log": "s.log"},
            {"group": "A", "test": "e2e_core", "ok": False, "exit": 1, "log": "e.log"},
        ]
        summary = rr.build_summary(
            started="20261216-000000",
            package_zip=Path("pkg.zip"),
            exe_override=None,
            results=results,
            ok=False,
            log_dir=Path("logs"),
            work_dir=Path("work"),
            error="boom",
            stages_kept=True,
        )
        self.assertEqual(set(summary), {
            "started", "packageZip", "exeOverride", "results", "ok", "passed",
            "total", "error", "logDir", "workDir", "stagesKept",
        })
        self.assertEqual(summary["passed"], 1)
        self.assertEqual(summary["total"], 2)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["error"], "boom")
        self.assertTrue(summary["stagesKept"])

        with tempfile.TemporaryDirectory() as td:
            written = rr.write_summary(Path(td), summary)
            data = json.loads(written.read_text(encoding="utf-8"))
            self.assertEqual(data["passed"], 1)
            self.assertEqual(data["total"], 2)
            self.assertEqual(len(data["results"]), 2)


STAGE_A = r"D:\repo\work\run\stage-A"
STAGE_G = r"D:\repo\work\run\stage-G"
GCODE_APP = r"D:\repo\Mozaik-copy"
WORK_DIR = r"D:\repo\work\run"
LOG_DIR = r"D:\repo\mcp\tests\logs\regression-20261221-000000"


def _app(pid: int, name: str, exe: str | None) -> dict:
    return {"ProcessId": pid, "Name": name, "ExecutablePath": exe, "CommandLine": None}


def _shell(pid: int, name: str, command_line: str | None) -> dict:
    return {
        "ProcessId": pid,
        "Name": name,
        "ExecutablePath": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        "CommandLine": command_line,
    }


class ProcessOwnershipTests(unittest.TestCase):
    def test_owned_app_requires_executable_under_run_roots(self):
        records = [
            _app(10, "Mozaik.exe", STAGE_A + r"\App\Mozaik.exe"),
            _app(11, "Optimize.exe", STAGE_A.upper() + r"\APP\OPTIMIZE.EXE"),
            _app(12, "Mozaik.exe", "d:/repo/work/run/stage-a/App/Mozaik.exe"),
            _app(13, "Optimize.exe", GCODE_APP + r"\Optimize.exe"),
            _app(20, "Mozaik.exe", r"D:\repo\work\run\stage-A2\App\Mozaik.exe"),
            _app(21, "Mozaik.exe", r"C:\Mozaik\Mozaik.exe"),
            _app(22, "Optimize.exe", r"D:\repo\work\run\other\Optimize.exe"),
            _app(23, "Mozaik.exe", None),
        ]
        snap = rr.classify_processes(records, [STAGE_A, GCODE_APP], [STAGE_A, WORK_DIR])
        self.assertEqual([p["ProcessId"] for p in snap["ownedApps"]], [10, 11, 12, 13])
        self.assertEqual([p["ProcessId"] for p in snap["unrelatedApps"]], [20, 21, 22, 23])
        self.assertEqual(rr.owned_stray_count(snap), 4)
        self.assertEqual(rr.skipped_unrelated_count(snap), 4)

    def test_launcher_requires_script_and_run_bound_path(self):
        quoted = (r'powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File '
                  r'"D:\repo\work\run\stage-A\Start-Mozaik-Unlocked.ps1" '
                  r'-AppDir "D:\repo\work\run\stage-A\App" -Offline')
        records = [
            _shell(30, "powershell.exe", quoted),
            _shell(31, "pwsh.exe", quoted.replace("powershell.exe", "pwsh.exe")),
            _shell(32, "PowerShell.EXE",
                   r"powershell -File D:/repo/work/run/stage-G/Start-Mozaik-Unlocked.ps1 -AppDir D:/repo/Mozaik-copy"),
            _shell(33, "powershell.exe",
                   r'powershell.exe -File "C:\Users\me\MozaikUnlock\Start-Mozaik-Unlocked.ps1" -Offline'),
            _shell(34, "powershell.exe",
                   r'powershell.exe -File "D:\repo\work\run2\stage-A2\Start-Mozaik-Unlocked.ps1"'),
            _shell(38, "powershell.exe",
                   r'powershell.exe -File "C:\Other\Start-Mozaik-Unlocked.ps1" '
                   r'-LogDir "D:\repo\mcp\tests\logs\regression-20261221-000000-old"'),
            _shell(35, "powershell.exe", r'powershell.exe -Command "cd D:\repo\work\run\stage-A; Get-Process"'),
            _shell(36, "powershell.exe", None),
            _shell(37, "pwsh.exe",
                   r'pwsh.exe -File "C:\Other\Start-Mozaik-Unlocked.ps1" '
                   r'-LogDir "D:\repo\mcp\tests\logs\regression-20261221-000000"'),
        ]
        roots = [STAGE_A, STAGE_G, GCODE_APP, WORK_DIR, LOG_DIR]
        snap = rr.classify_processes(records, [STAGE_A, STAGE_G, GCODE_APP], roots)
        self.assertEqual([p["ProcessId"] for p in snap["ownedLaunchers"]], [30, 31, 32, 37])
        self.assertEqual([p["ProcessId"] for p in snap["unrelatedLaunchers"]], [33, 34, 38])
        self.assertEqual([p["ProcessId"] for p in snap["other"]], [35, 36])
        self.assertEqual(snap["ownedApps"], [])

    def test_stage_roots_are_scoped_to_selected_groups(self):
        self.assertEqual(rr.stage_dirs_for({"e2e_catalog"}), ["stage-A"])
        self.assertEqual(rr.stage_dirs_for({"e2e_gcode"}), ["stage-G"])
        self.assertEqual(rr.stage_dirs_for({"e2e_catalog", "e2e_gcode"}), ["stage-A"])
        self.assertEqual(rr.stage_dirs_for({"e2e_jobs", "e2e_gcode"}), ["stage-B", "stage-G"])

        wd = Path(WORK_DIR)
        self.assertEqual(rr.owned_app_roots_for(wd, {"e2e_catalog"}, Path(GCODE_APP)), [wd / "stage-A"])
        roots = rr.owned_app_roots_for(wd, {"e2e_gcode"}, Path(GCODE_APP))
        self.assertEqual(roots, [wd / "stage-G", Path(GCODE_APP)])
        self.assertEqual(
            rr.launcher_roots_for(wd, Path(LOG_DIR), roots),
            [wd / "stage-G", Path(GCODE_APP), Path(LOG_DIR)],
        )

    def test_work_dir_is_not_a_launcher_root(self):
        """A user launcher only needs one argument mentioning the work_dir to be
        misclassified; the stage/gcode/log roots already identify our own."""
        wd = Path(WORK_DIR)
        roots = [wd / "stage-A"]
        self.assertNotIn(wd, rr.launcher_roots_for(wd, Path(LOG_DIR), roots))
        for cmd in (
            r'powershell.exe -File "C:\Other\Start-Mozaik-Unlocked.ps1" -AppDir "D:\repo\work\run\\"',
            r'powershell.exe -File "C:\Other\Start-Mozaik-Unlocked.ps1" -LogDir C:\Other -Distribution "D:\repo\work\run"',
            r'powershell.exe -File "C:\Other\Start-Mozaik-Unlocked.ps1" -AppDir "D:\repo\work\run\STAGE-A~1\App"',
        ):
            with self.subTest(cmd=cmd):
                snap = rr.classify_processes([_shell(1, "powershell.exe", cmd)], roots,
                                             rr.launcher_roots_for(wd, Path(LOG_DIR), roots))
                self.assertEqual(snap["ownedLaunchers"], [])
                self.assertEqual(len(snap["unrelatedLaunchers"]), 1)

    def test_gcode_app_dir_must_not_be_a_broad_root(self):
        wd = Path(WORK_DIR)
        with self.assertRaises(ValueError):
            rr.owned_app_roots_for(wd, {"e2e_gcode"}, Path(wd.anchor))
        with self.assertRaises(ValueError):
            rr.owned_app_roots_for(wd, {"e2e_gcode"}, wd.parent)
        self.assertEqual(rr.owned_app_roots_for(wd, {"e2e_gcode"}, Path(GCODE_APP)),
                         [wd / "stage-G", Path(GCODE_APP)])

    def test_unverifiable_stray_check_is_an_error(self):
        """A stray check that cannot run must not read as a pass (code-standards 1.3 / 2)."""
        roots = [STAGE_A]
        with mock.patch.object(rr, "inspect_owned_processes", return_value=None):
            err = rr.check_stray_after_test("e2e_catalog", roots, roots, cleanup=False)
            self.assertIn("stray check unverified", err)
            self.assertFalse(rr.kill_stray_apps(roots, roots))
        clean = rr.classify_processes([], roots, roots)
        with mock.patch.object(rr, "inspect_owned_processes", return_value=clean):
            self.assertTrue(rr.kill_stray_apps(roots, roots, wait_sec=0))
        owned = rr.classify_processes([_app(10, "Mozaik.exe", STAGE_A + r"\App\Mozaik.exe")], roots, roots)
        with mock.patch.object(rr, "inspect_owned_processes", side_effect=[owned, None]), \
             mock.patch.object(rr, "terminate_process_records"), mock.patch.object(rr.time, "sleep"):
            self.assertFalse(rr.kill_stray_apps(roots, roots, wait_sec=0))
        with mock.patch.object(rr, "inspect_owned_processes", side_effect=[owned, clean]), \
             mock.patch.object(rr, "kill_stray_apps", return_value=False):
            err = rr.check_stray_after_test("e2e_catalog", roots, roots, cleanup=True)
            self.assertIn("stray check unverified", err)

    def test_process_query_fails_loudly(self):
        """Get-CimInstance errors are non-terminating by default; the query must turn
        them into a non-zero exit so query_process_records returns None, not []."""
        self.assertIn("$ErrorActionPreference = 'Stop'", rr.QUERY_PROCESSES_PS)
        self.assertIn("Get-CimInstance Win32_Process -ErrorAction Stop", rr.QUERY_PROCESSES_PS)

    def test_terminate_reverifies_identity_before_kill(self):
        """PID reuse between classification and Terminate must not kill a stranger."""
        rec = _app(10, "Mozaik.exe", STAGE_A + r"\App\Mozaik.exe")
        with mock.patch.object(rr, "_powershell") as ps:
            rr.terminate_process_records([rec])
        script = ps.call_args.args[0]
        self.assertIn('-Filter "ProcessId=10"', script)
        self.assertIn("$p.Name -eq 'Mozaik.exe'", script)
        self.assertIn("$p.ExecutablePath -eq 'D:\\repo\\work\\run\\stage-A\\App\\Mozaik.exe'", script)
        bare = _shell(30, "powershell.exe", None)
        bare["ExecutablePath"] = None
        with mock.patch.object(rr, "_powershell") as ps:
            rr.terminate_process_records([bare])
        self.assertNotIn("ExecutablePath -eq", ps.call_args.args[0])

    def test_inspect_owned_processes_handles_records_and_query_failure(self):
        records = [
            _app(10, "Mozaik.exe", STAGE_A + r"\App\Mozaik.exe"),
            _app(20, "Mozaik.exe", r"C:\Mozaik\Mozaik.exe"),
            _shell(30, "powershell.exe",
                   r'powershell.exe -File "D:\repo\work\run\stage-A\Start-Mozaik-Unlocked.ps1" -Offline'),
            _shell(31, "powershell.exe",
                   r'powershell.exe -File "C:\Users\me\MozaikUnlock\Start-Mozaik-Unlocked.ps1"'),
        ]
        with mock.patch.object(rr, "query_process_records", return_value=records):
            snap = rr.inspect_owned_processes([STAGE_A], [STAGE_A, WORK_DIR])
        self.assertEqual(rr.owned_stray_count(snap), 2)
        self.assertEqual(rr.skipped_unrelated_count(snap), 2)
        with mock.patch.object(rr, "query_process_records", return_value=None):
            self.assertIsNone(rr.inspect_owned_processes([STAGE_A], [STAGE_A, WORK_DIR]))

    def test_query_process_records_parses_json_shapes(self):
        record = _app(10, "Mozaik.exe", STAGE_A + r"\App\Mozaik.exe")
        cases = [
            (mock.Mock(returncode=0, stdout=json.dumps(record)), [record]),
            (mock.Mock(returncode=0, stdout=json.dumps([record, record])), [record, record]),
            (mock.Mock(returncode=0, stdout=""), []),
            (mock.Mock(returncode=0, stdout="null"), []),
            (mock.Mock(returncode=0, stdout="not json"), None),
            (mock.Mock(returncode=1, stdout="boom"), None),
        ]
        for result, expected in cases:
            with self.subTest(stdout=result.stdout, rc=result.returncode):
                with mock.patch.object(rr, "_powershell", return_value=result):
                    self.assertEqual(rr.query_process_records(), expected)

    def test_kill_stray_apps_targets_only_owned_pids(self):
        owned_app = _app(10, "Mozaik.exe", STAGE_A + r"\App\Mozaik.exe")
        owned_launcher = _shell(30, "powershell.exe",
                                r'powershell.exe -File "D:\repo\work\run\stage-A\Start-Mozaik-Unlocked.ps1"')
        user_app = _app(20, "Mozaik.exe", r"C:\Mozaik\Mozaik.exe")
        first = rr.classify_processes([owned_app, user_app, owned_launcher], [STAGE_A], [STAGE_A, WORK_DIR])
        second = rr.classify_processes([owned_launcher], [STAGE_A], [STAGE_A, WORK_DIR])
        with mock.patch.object(rr, "inspect_owned_processes", side_effect=[first, second]), \
             mock.patch.object(rr, "terminate_process_records") as terminate, \
             mock.patch.object(rr.time, "sleep"):
            rr.kill_stray_apps([STAGE_A], [STAGE_A, WORK_DIR], wait_sec=0)
        self.assertEqual(terminate.call_args_list, [mock.call([owned_app]), mock.call([owned_launcher])])
        terminated_pids = [p["ProcessId"] for call in terminate.call_args_list for p in call.args[0]]
        self.assertNotIn(20, terminated_pids)

    def test_unrelated_processes_are_skipped_and_owned_strays_fail(self):
        user_app = _app(20, "Mozaik.exe", r"C:\Mozaik\Mozaik.exe")
        owned_app = _app(10, "Mozaik.exe", STAGE_A + r"\App\Mozaik.exe")
        only_unrelated = rr.classify_processes([user_app], [STAGE_A], [STAGE_A, WORK_DIR])
        out = io.StringIO()
        with mock.patch.object(rr, "inspect_owned_processes", return_value=only_unrelated), \
             contextlib.redirect_stdout(out):
            err = rr.check_stray_after_test("e2e_catalog", [STAGE_A], [STAGE_A, WORK_DIR], cleanup=False)
        self.assertIsNone(err)
        self.assertIn("skipped 1 unrelated", out.getvalue())

        with_owned = rr.classify_processes([owned_app, user_app], [STAGE_A], [STAGE_A, WORK_DIR])
        out = io.StringIO()
        with mock.patch.object(rr, "inspect_owned_processes", return_value=with_owned), \
             contextlib.redirect_stdout(out):
            err = rr.check_stray_after_test("e2e_catalog", [STAGE_A], [STAGE_A, WORK_DIR], cleanup=False)
        self.assertEqual(err, "stray Mozaik/Optimize processes after e2e_catalog: 1")
        self.assertIn("skipped 1 unrelated", out.getvalue())

        out = io.StringIO()
        with mock.patch.object(rr, "inspect_owned_processes", side_effect=[with_owned, only_unrelated]), \
             mock.patch.object(rr, "kill_stray_apps", return_value=True) as kill, \
             contextlib.redirect_stdout(out):
            err = rr.check_stray_after_test("e2e_catalog", [STAGE_A], [STAGE_A, WORK_DIR], cleanup=True)
        self.assertIsNone(err)
        kill.assert_called_once_with([STAGE_A], [STAGE_A, WORK_DIR])

    def test_runner_has_no_global_name_based_cleanup(self):
        text = (rr.TEST_DIR / "run_regression.py").read_text(encoding="utf-8")
        self.assertIn("def classify_processes(", text)
        self.assertNotIn("Get-Process Mozaik,Optimize", text)
        self.assertNotIn("Where-Object { $_.Name -in $appNames }", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
