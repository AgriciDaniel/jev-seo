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


class ReportDataTests(unittest.TestCase):
    """Full-mode reports when DataForSEO answered only part of the calls."""

    def build(self, **changes):
        fixture = base.dfs_fixture() | changes
        case = base.RenderTests()
        self.addCleanup(case.doCleanups)
        with mock.patch.object(base, "dfs_fixture", lambda: fixture):
            tmp, out = case.build(full=True)
        return tmp, out, out["md"].read_text(encoding="utf-8"), (tmp / "report.html").read_text(encoding="utf-8")

    def test_no_rankings_renders_and_shows_na(self):
        from openpyxl import load_workbook

        _, out, md, html = self.build(overview=None, ranked=[], ranked_total=None, serps=[])
        self.assertEqual(out["pdf"].read_bytes()[:5], b"%PDF-")
        self.assertIn("| n/a | n/a | 3 | 10 | 4 |", md)
        self.assertNotIn("None", md.split("## Search visibility (DataForSEO)")[1].split("## What the crawl found")[0])
        self.assertIn('<div class="v">n/a</div><div class="l">estimated monthly visits (ETV)</div>', html)
        self.assertIsNone(load_workbook(out["xlsx"])["Competitors"]["E2"].value)

    def test_every_dataforseo_part_may_be_missing(self):
        parts = ("overview", "backlinks", "mentions", "ranked", "opportunities", "competitors", "competitors_all", "referring_domains", "serps", "ranked_total")
        _, out, md, html = self.build(**dict.fromkeys(parts))
        self.assertEqual(out["pdf"].read_bytes()[:5], b"%PDF-")
        self.assertNotIn("None", md.split("## Search visibility (DataForSEO)")[1].split("## What the crawl found")[0])
        self.assertNotRegex(html, r'<div class="v">(None)?</div>')

    def test_rows_with_missing_numbers_render(self):
        ranked = [{"keyword": "emergency plumber leeds", "position": None, "volume": None, "difficulty": None, "intent": None, "url": None}]
        _, _, md, _ = self.build(ranked=ranked)
        self.assertIn("| emergency plumber leeds | n/a | n/a |", md)

    def test_scorecard_says_why_visibility_is_missing(self):
        fixture = base.dfs_fixture() | {"overview": None}
        site = base.crawl_fixture()
        s = score.score(site, [], base.judged_fixture(site), None, fixture)
        self.assertIsNone(s["categories"]["visibility"])
        self.assertNotIn("run with --full", s["notes"]["visibility"])


class EncodingTests(unittest.TestCase):
    """Files are UTF-8 whatever the system default is (cp1252 on Windows before Python 3.15)."""

    def run_without_utf8_default(self, code, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("LC_") and k not in ("LANG", "PYTHONUTF8")}
        env |= {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "PYTHONPATH": str(REPO)}
        return subprocess.run([sys.executable, "-X", "utf8=0", "-c", code, *args], capture_output=True, text=True, encoding="utf-8", timeout=100, env=env)

    def test_reports_digest_and_rescore(self):
        case = base.RenderTests()
        self.addCleanup(case.doCleanups)
        tmp, _ = case.build()
        words = "Caf\u00e9 \u65e5\u672c\u8a9e"
        data = json.loads((tmp / "audit.json").read_text(encoding="utf-8"))
        data["pages"][0]["title"] = words
        (tmp / "audit.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        narrative = {"executive_summary": [words], "strengths": [], "risks": [], "plan": []}
        (tmp / "narrative.json").write_text(json.dumps(narrative, ensure_ascii=False), encoding="utf-8")
        out = self.run_without_utf8_default("import sys; from jevseo import cli; cli.main(['rescore', sys.argv[1]]); cli.main(['render', sys.argv[1]])", str(tmp))
        self.assertEqual(out.returncode, 0, out.stderr[-600:])
        for name in ("report.md", "report.html", "digest.md"):
            self.assertIn(words, (tmp / name).read_text(encoding="utf-8"), name)

    def test_env_file(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "keys.env").write_text("# cl\u00e9s\nJEVSEO_TEST_VALUE=\u00e9t\u00e9\n", encoding="utf-8-sig")
        code = "import os, sys; os.environ['JEVSEO_ENV_FILE'] = sys.argv[1]; from jevseo.env import secret; print(ascii(secret('JEVSEO_TEST_VALUE')))"
        out = self.run_without_utf8_default(code, str(tmp / "keys.env"))
        self.assertEqual(out.stdout.strip(), ascii("\u00e9t\u00e9"), out.stderr[-600:])


if __name__ == "__main__":
    unittest.main()
