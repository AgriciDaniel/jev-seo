"""Regression tests for the bugs found in the December 2026 audit. Offline: no network, no spend."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

import test_jevseo as base  # noqa: E402
from jevseo import checks, cli, crawl, dfs, jev, parse, psi, score  # noqa: E402,F401


class FirstRunTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "the launcher is a bash script")
    def test_launcher_prefers_the_repo_venv(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "bin").mkdir()
        shutil.copy(REPO / "bin" / "jevseo", tmp / "bin" / "jevseo")
        venv = tmp / ".venv" / "bin"
        venv.mkdir(parents=True)
        (venv / "python").write_text('#!/bin/sh\necho "repo venv: $*"\n', encoding="utf-8")
        (venv / "python").chmod(0o755)
        link = tmp / "linked"
        link.symlink_to(tmp / "bin" / "jevseo")
        for launcher in (tmp / "bin" / "jevseo", link):
            out = subprocess.run([str(launcher), "doctor"], capture_output=True, text=True, timeout=30)
            self.assertEqual(out.stdout.strip(), "repo venv: -m jevseo doctor", out.stderr)

    def doctor(self, missing):
        real = __import__

        def fake(name, *a, **k):
            if name in missing:
                raise missing[name]
            return real(name, *a, **k)

        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch("builtins.__import__", fake), redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(["doctor"])
            except SystemExit as stop:
                code = stop.code
        return code, json.loads(out.getvalue()), err.getvalue()

    def test_doctor_fails_and_names_the_install_command(self):
        code, report, err = self.doctor({"lxml": ImportError("No module named 'lxml'", name="lxml")})
        self.assertEqual(code, 1)
        self.assertIn("missing", report["lxml"])
        self.assertIn("pip install -r", err)

    def test_doctor_reports_a_missing_system_library(self):
        code, report, _ = self.doctor({"weasyprint": OSError("cannot load library 'libpango-1.0-0'")})
        self.assertEqual(code, 1)
        self.assertIn("libpango", report["weasyprint"])

    def test_doctor_does_not_fail_on_the_optional_browser(self):
        code, _, _ = self.doctor({"playwright": ImportError("No module named 'playwright'", name="playwright")})
        self.assertEqual(code, 0)

    def test_commands_stop_with_a_message_when_packages_are_missing(self):
        with mock.patch("importlib.util.find_spec", lambda name, *a: None if name == "lxml" else object()):
            with self.assertRaises(SystemExit) as stop:
                cli.main(["render", "/nonexistent"])
        self.assertIn("lxml", str(stop.exception.code))
        self.assertIn("pip install -r", str(stop.exception.code))


if __name__ == "__main__":
    unittest.main()
