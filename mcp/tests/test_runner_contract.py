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
            self.assertIsNone(rr.validate_work_dir(candidate, protected_root=repo))

            (candidate / "userfile.txt").write_text("keep", encoding="utf-8")
            self.assertIsNotNone(rr.validate_work_dir(candidate, protected_root=repo))

            existing_file = tmp / "file.txt"
            existing_file.write_text("x", encoding="utf-8")
            self.assertIsNotNone(rr.validate_work_dir(existing_file, protected_root=repo))
            self.assertIsNotNone(rr.validate_work_dir(Path(Path.cwd().anchor), protected_root=repo))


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
