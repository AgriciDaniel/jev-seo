"""Regression tests for the bugs found in the December 2026 audit. Offline: no network, no spend."""
from __future__ import annotations

import argparse
import gc
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

import requests  # noqa: E402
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


class ReportNeedsTests(unittest.TestCase):
    """What the report needs is checked before the crawl and before anything is paid."""

    PANGO = OSError("cannot load library 'libpango-1.0-0': not found\nand a second line")

    def command(self, *argv, broken=None):
        """Runs the command with the crawl, both paid services and the report replaced. Returns what was called, the exit message and the log."""
        called = []
        real = __import__

        def fake_import(name, *a, **k):
            if broken and name == broken[0]:
                raise broken[1]
            return real(name, *a, **k)

        def note(name, result):
            return lambda *a, **k: called.append(name) or result

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        import jevseo.report

        err, message = io.StringIO(), None
        with mock.patch.object(crawl, "crawl", note("crawl", base.crawl_fixture())), mock.patch.object(dfs, "collect", note("DataForSEO", base.dfs_fixture())), \
                mock.patch.object(jev, "judge", note("Jev", NO_JEV)), mock.patch.object(jevseo.report, "build", note("report", {})), \
                mock.patch("builtins.__import__", fake_import), redirect_stderr(err):
            try:
                cli.main([argv[0], "https://example.org", "--no-psi", "--full", "--out", str(tmp / "out"), *argv[1:]])
            except SystemExit as stop:
                message = str(stop.code)
        return called, message, err.getvalue()

    def test_run_stops_before_paying_when_pango_is_missing(self):
        called, message, _ = self.command("run", broken=("weasyprint", self.PANGO))
        self.assertEqual(called, [])
        for part in ("libpango-1.0-0", "Pango", "README", "--formats xlsx,md", "Nothing was crawled or paid"):
            self.assertIn(part, message)

    def test_run_stops_when_weasyprint_loads_but_cannot_write(self):
        import weasyprint

        with mock.patch.object(weasyprint.HTML, "write_pdf", side_effect=RuntimeError("no fonts")):
            called, message, _ = self.command("run")
        self.assertEqual(called, [])
        self.assertIn("no fonts", message)

    def test_run_without_the_pdf_does_not_need_pango(self):
        called, message, _ = self.command("run", "--formats", "xlsx,md", broken=("weasyprint", self.PANGO))
        self.assertEqual((called, message), (["crawl", "DataForSEO", "Jev", "report"], None))

    def test_run_goes_through_when_everything_is_there(self):
        called, message, _ = self.command("run")
        self.assertEqual((called, message), (["crawl", "DataForSEO", "Jev", "report"], None))

    def test_a_broken_workbook_or_chart_package_stops_too(self):
        for package in ("openpyxl", "matplotlib"):
            with self.subTest(package):
                called, message, _ = self.command("run", "--formats", "xlsx", broken=(package, ImportError(f"{package} is broken")))
                self.assertEqual(called, [])
                self.assertIn(f"{package} is broken", message)

    def test_a_package_that_only_the_report_loads_stops_too(self):
        """Installed but broken: found by the package check, and imported for the first time while the report is made."""
        code = ("import sys; sys.path[:0] = sys.argv[1:4]; import test_jevseo as base; from jevseo import cli, crawl, dfs\n"
                "crawl.crawl = lambda *a, **k: print('crawled') or base.crawl_fixture()\n"
                "dfs.collect = lambda *a, **k: print('paid') or base.dfs_fixture()\n"
                "cli.main(['run', 'https://example.org', '--full', '--no-jev', '--no-psi', '--out', sys.argv[4], '--formats', sys.argv[5]])")
        for package, formats, stops in (("jinja2", "pdf", True), ("jinja2", "xlsx,md", False), ("openpyxl", "xlsx", True)):
            with self.subTest(package=package, formats=formats), tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / package).mkdir()
                (Path(tmp) / package / "__init__.py").write_text(f"raise ImportError('broken {package} installation')", encoding="utf-8")
                out = subprocess.run([sys.executable, "-c", code, tmp, str(REPO), str(REPO / "tests"), str(Path(tmp) / "out"), formats], capture_output=True, text=True, timeout=100)
                self.assertEqual(out.stdout.split(), [] if stops else ["crawled", "paid"], out.stderr[-600:])
                self.assertEqual(out.returncode, 1 if stops else 0, out.stderr[-600:])
                if stops:
                    self.assertIn(f"broken {package} installation", out.stderr)
                    self.assertIn("pip install -r", out.stderr)
                    self.assertIn("Nothing was crawled or paid", out.stderr)

    def test_a_broken_template_stops_too(self):
        from jevseo.report import pdf

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(pdf, "TEMPLATES", Path(tmp)):
            (Path(tmp) / "report.html.j2").write_text("{% if %}", encoding="utf-8")
            called, message, _ = self.command("run")
        self.assertEqual(called, [])
        self.assertIn("TemplateSyntaxError", message)

    def test_the_check_itself_makes_no_connection(self):
        with mock.patch("socket.socket.connect", side_effect=AssertionError("connection")) as connect, mock.patch("socket.getaddrinfo", side_effect=AssertionError("lookup")) as lookup:
            self.assertIsNone(cli.report_problem(cli.FORMATS))
        self.assertEqual((connect.call_count, lookup.call_count), (0, 0))

    def test_an_unknown_format_stops(self):
        for formats in ("pfd", "pdf,docx", ""):
            with self.subTest(formats):
                called, message, _ = self.command("run", "--formats", formats)
                self.assertEqual(called, [])
                self.assertIn("pdf, xlsx, md", message)

    def test_a_missing_chart_backend_stops_every_format(self):
        """matplotlib loads the module that writes SVG only when the first chart is saved, and every report has charts."""
        from matplotlib import backend_bases
        from jevseo.report import charts

        self.addCleanup(charts.plt.close, "all")
        svg = "matplotlib.backends.backend_svg"
        for formats in ("md", "xlsx", "pdf"):
            with self.subTest(formats), mock.patch.dict(backend_bases._default_backends, {"svg": svg}), mock.patch.dict(sys.modules, {svg: None}):
                called, message, _ = self.command("run", "--formats", formats)
                self.assertEqual(called, [])
                self.assertIn("the charts (matplotlib)", message)
                self.assertIn("backend_svg", message)

    def test_a_missing_style_sheet_stops_the_pdf_only(self):
        from jevseo.report import pdf

        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(pdf.TEMPLATES / "report.html.j2", tmp)
            with mock.patch.object(pdf, "TEMPLATES", Path(tmp)):
                called, message, _ = self.command("run", "--formats", "pdf")
                others, _, _ = self.command("run", "--formats", "xlsx,md")
        self.assertEqual(called, [])
        self.assertIn("report.css", message)
        self.assertNotIn("pip install", message)
        self.assertEqual(others, ["crawl", "DataForSEO", "Jev", "report"])

    def test_the_pdf_check_uses_the_real_style_sheet(self):
        import weasyprint
        from jevseo.report import pdf

        with mock.patch.object(weasyprint, "HTML", wraps=weasyprint.HTML) as made:
            self.assertIsNone(cli.report_problem(["pdf"]))
        page = made.call_args.kwargs["string"]
        self.assertIn((pdf.TEMPLATES / "report.css").read_text(encoding="utf-8"), page)
        self.assertIn("<svg", page)

    def test_a_workbook_that_cannot_be_saved_stops_the_workbook_only(self):
        import openpyxl

        with mock.patch.object(openpyxl.Workbook, "save", side_effect=RuntimeError("no writer")):
            called, message, _ = self.command("run", "--formats", "xlsx")
            others, _, _ = self.command("run", "--formats", "pdf,md")
        self.assertEqual(called, [])
        self.assertIn("the workbook (openpyxl): RuntimeError: no writer", message)
        self.assertEqual(others, ["crawl", "DataForSEO", "Jev", "report"])

    def test_the_check_leaves_no_file_behind(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tempfile, "tempdir", tmp):
            self.assertIsNone(cli.report_problem(cli.FORMATS))
            gc.collect()  # WeasyPrint removes its folder of fonts together with the finished page
            self.assertEqual(os.listdir(tmp), [])

    def test_audit_warns_first_and_goes_on_because_its_data_is_kept(self):
        called, message, log = self.command("audit", broken=("weasyprint", self.PANGO))
        self.assertEqual((called, message), (["crawl", "DataForSEO", "Jev"], None))
        self.assertIn("libpango-1.0-0", log)
        self.assertLess(log.index("WARNING"), log.index("Auditing"))


class BeforeTheSpendTests(unittest.TestCase):
    """What the user typed and where the results go are checked before the crawl and before anything is paid."""

    command = ReportNeedsTests.command

    def test_a_budget_must_be_an_amount(self):
        """Every comparison with NaN is false, so a cap of NaN would let every request through."""
        for flag in ("--dfs-budget", "--jev-budget"):
            for value in ("NaN", "nan", "inf", "-inf", "1e999", "-1", "-0.01", "", " ", "one"):
                with self.subTest(flag=flag, value=value):
                    called, code, log = self.command("audit", f"{flag}={value}")
                    self.assertEqual((called, code), ([], "2"))
                    self.assertIn(f"argument {flag}: {value!r} is not an amount in US dollars", log)

    def test_a_normal_budget_is_kept(self):
        for value, amount in (("0", 0.0), ("0.5", 0.5), ("2", 2.0)):
            with self.subTest(value), mock.patch.object(dfs, "collect", return_value=base.dfs_fixture()) as collect:
                with mock.patch.object(crawl, "crawl", return_value=base.crawl_fixture()), tempfile.TemporaryDirectory() as tmp, redirect_stderr(io.StringIO()):
                    cli.main(["audit", "https://example.org", "--full", "--no-jev", "--no-psi", "--dfs-budget", value, "--out", tmp])
                self.assertEqual(collect.call_args.args[4], amount)

    def test_an_empty_reuse_folder_is_an_error_and_not_a_new_collection(self):
        """--reuse-dfs "$PREVIOUS" with an empty variable."""
        for command in ("audit", "run"):
            for value in ("", "  "):
                with self.subTest(command=command, value=value):
                    called, code, log = self.command(command, "--reuse-dfs", value)
                    self.assertEqual((called, code), ([], "2"))
                    self.assertIn("argument --reuse-dfs: the folder is empty", log)

    def folder(self):
        out = Path(tempfile.mkdtemp()) / "out"
        self.addCleanup(shutil.rmtree, out.parent, True)
        out.mkdir()
        return out

    def test_results_that_cannot_be_written_stop_before_the_crawl(self):
        def a_folder(name):
            return lambda out: (out / name).mkdir()

        def a_file(name):
            return lambda out: (out / name).write_text("x", encoding="utf-8")

        cases = [("audit", "audit.json", a_folder("audit.json")), ("audit", "digest.md", a_folder("digest.md")), ("run", "audit.json", a_folder("audit.json")),
                 ("run", "report.pdf", a_folder("report.pdf")), ("run", "report.html", a_folder("report.html")), ("run", "report.xlsx", a_folder("report.xlsx")),
                 ("run", "report.md", a_folder("report.md")), ("run", "charts", a_file("charts"))]
        for command, name, prepare in cases:
            with self.subTest(command=command, name=name):
                out = self.folder()
                prepare(out)
                called, message, _ = self.command(command, "--out", str(out))
                self.assertEqual(called, [])
                for part in (str(out / name), "--out", "Nothing was crawled or paid"):
                    self.assertIn(part, message)
                self.assertEqual(os.listdir(out), [name])

    def test_an_output_folder_that_is_a_file_stops(self):
        path = self.folder() / "notes.txt"
        path.write_text("mine", encoding="utf-8")
        for out in (path, path / "below"):
            with self.subTest(out):
                called, message, _ = self.command("audit", "--out", str(out))
                self.assertEqual(called, [])
                self.assertIn("Nothing was crawled or paid", message)
        self.assertEqual(path.read_text(encoding="utf-8"), "mine")

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0, "needs permissions that hold")
    def test_missing_permissions_stop(self):
        out = self.folder()
        (out / "charts").mkdir()
        for path, mode in ((out, 0o500), (out / "charts", 0o500), (out / "audit.json", 0o400)):
            if not path.exists():
                path.write_text("{}", encoding="utf-8")
            before = path.stat().st_mode
            path.chmod(mode)
            with self.subTest(path.name):
                called, message, _ = self.command("run", "--out", str(out))
                self.assertEqual(called, [])
                self.assertIn("PermissionError", message)
            path.chmod(before)

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0, "needs permissions that hold")
    def test_every_existing_file_that_a_run_overwrites_is_checked(self):
        """The names come from a real run, so a new chart or report file is covered without a change here."""
        case = base.RenderTests()
        self.addCleanup(case.doCleanups)
        made, _ = case.build(full=True)
        names = sorted(str(p.relative_to(made)) for p in made.rglob("*") if p.is_file())
        self.assertIn(os.path.join("charts", "gauge.png"), names)
        for name in {*names, "audit.json", "digest.md", cli.PAID, cli.PAID + ".tmp"} - {"narrative.json"}:
            with self.subTest(name):
                out = self.folder()
                (out / "charts").mkdir()
                (out / name).write_text("earlier", encoding="utf-8")
                (out / name).chmod(0o400)
                called, message, _ = self.command("run", "--full", "--out", str(out))
                self.assertEqual(called, [])
                for part in (str(out / name), "PermissionError", "Nothing was crawled or paid"):
                    self.assertIn(part, message)
                self.assertEqual(((out / name).read_text(encoding="utf-8"), (out / name).stat().st_mode & 0o777), ("earlier", 0o400))

    def test_a_folder_with_the_name_of_a_chart_stops(self):
        out = self.folder()
        (out / "charts" / "gauge.png").mkdir(parents=True)
        called, message, _ = self.command("run", "--formats", "md", "--out", str(out))
        self.assertEqual(called, [])
        self.assertIn(str(out / "charts" / "gauge.png"), message)
        self.assertIn("DataForSEO", self.command("audit", "--out", str(out))[0], "audit makes no charts")

    def test_only_the_files_of_this_run_are_checked(self):
        for argv in (("audit",), ("run", "--formats", "md")):
            with self.subTest(argv):
                out = self.folder()
                (out / "report.pdf").mkdir()
                called, message, _ = self.command(*argv, "--out", str(out))
                self.assertEqual(message, None)
                self.assertIn("DataForSEO", called)

    def test_the_output_check_changes_nothing(self):
        out = self.folder()
        (out / "charts").mkdir()
        for name in ("audit.json", "report.xlsx", "charts/gauge.png"):
            (out / name).write_text("earlier", encoding="utf-8")
            os.utime(out / name, (1000, 1000))

        def state():
            return {str(p.relative_to(out)): (p.stat().st_mtime, p.read_text(encoding="utf-8")) for p in out.rglob("*") if p.is_file()}

        before = state()
        self.assertIsNone(cli.output_problem(out, cli.FORMATS))
        self.assertEqual((state(), len(before)), (before, 3))


class PaidDataTests(unittest.TestCase):
    """DataForSEO is paid for in stage 3 and audit.json is written in stage 6. Whatever happens in between, nothing is paid for twice."""

    OFF = ("--no-jev", "--no-psi")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out = self.tmp / "my out"

    def names(self):
        return sorted(p.name for p in self.out.iterdir())

    def saved(self, name=cli.PAID):
        return json.loads((self.out / name).read_text(encoding="utf-8"))

    def audit(self, *argv, command="audit", before=None, keys="x"):
        """The real command with the real collect(). Only the crawl and the HTTP call are replaced.
        `before(path)` runs before a request is answered. Returns what stopped the command, the log, the paid requests and the number of crawls."""
        sent, crawled, answers = [], [], DataForSEORequestTests()

        def paid(url, json, **kw):
            path = url.removeprefix(dfs.BASE)
            sent.append(dfs.request_key(path, json[0]))
            if before:
                before(path)
            return mock.Mock(status_code=200, json=lambda: {"cost": 0.01, "tasks": [{"status_code": 20000, "result": [answers.answer(path, json[0])]}]})

        err, stop = io.StringIO(), None
        with mock.patch.object(crawl, "crawl", lambda *a, **k: crawled.append(1) or base.crawl_fixture()), mock.patch.object(dfs, "secret", lambda name: keys), \
                mock.patch.object(dfs.requests, "post", paid), redirect_stderr(err):
            try:
                cli.main([command, "https://example.org", "--full", "--out", str(self.out), *argv])
            except BaseException as error:  # noqa: BLE001  Ctrl+C and SystemExit too
                stop = error
        return stop, err.getvalue(), sent, len(crawled)

    def the_line(self, log):
        lines = [line for line in log.splitlines() if "--reuse-dfs" in line]
        self.assertEqual(len(lines), 1, log)
        return lines[0]

    def died(self, what, error):
        """A stage after the collection dies. The data is there, the user is told, and the audit goes on from it for free."""
        with mock.patch.object(*what, side_effect=error):
            stop, log, sent, _ = self.audit()
        self.assertIs(stop, error, "the error itself goes on unchanged")
        self.assertEqual((len(sent), self.names()), (17, [cli.PAID]))
        data = self.saved()
        self.assertEqual((data["partial"], data["site"]["domain"], data["dataforseo"]["ranked"][0]["keyword"], data["dataforseo"]["ledger"]["requests"]), (False, "example.org", "organic one", 17))
        self.assertIn(f"paid for and saved in {self.out / cli.PAID}. To go on without paying for it again: ", self.the_line(log))
        self.assertTrue(self.the_line(log).endswith(cli.command_again(["audit", "https://example.org", "--full", "--out", str(self.out)], self.out)))
        stop, log, sent, _ = self.audit(*self.OFF, "--reuse-dfs", str(self.out), keys=None)
        self.assertEqual((stop, sent, self.names()), (None, [], ["audit.json", "digest.md"]))
        self.assertEqual(self.saved("audit.json")["dataforseo"], data["dataforseo"] | {"reused_from": data["run"]["finished_at"]})

    def test_ctrl_c_in_the_ai_stage(self):
        self.died((jev, "judge"), KeyboardInterrupt())

    def test_the_ai_stage_breaks(self):
        self.died((jev, "judge"), TypeError("odd answer"))

    def test_pagespeed_breaks(self):
        with mock.patch.object(jev, "judge", return_value=NO_JEV):
            self.died((psi, "run"), ValueError("odd answer"))

    def test_the_score_breaks(self):
        with mock.patch.object(jev, "judge", return_value=NO_JEV), mock.patch.object(psi, "run", return_value=None):
            self.died((score, "score"), KeyError("x"))

    def stopped_after_three(self):
        """Ctrl+C while the fourth request has no answer yet."""
        def before(path):
            if path == "backlinks/summary/live":
                raise KeyboardInterrupt

        return self.audit(*self.OFF, before=before)

    def test_a_partial_collection_is_completed_and_nothing_is_paid_twice(self):
        stop, log, first, _ = self.stopped_after_three()
        self.assertIsInstance(stop, KeyboardInterrupt)
        self.assertEqual((len(first), self.names()), (4, [cli.PAID]))
        data = self.saved()
        self.assertEqual((data["partial"], len(data["answers"]), len(data["dataforseo"]["ledger"]["calls"])), (True, 3, 4))
        self.assertIn(f"paid for so far (3 answers) is saved in {self.out / cli.PAID}. To go on and pay only for the missing part: ", self.the_line(log))

        stop, log, rest, _ = self.audit(*self.OFF, "--reuse-dfs", str(self.out))
        self.assertEqual((stop, self.names()), (None, ["audit.json", "digest.md"]))
        self.assertIn("3 paid answers are reused and only the missing requests are paid", log)
        answered = {dfs.request_key(a["endpoint"], a["task"]) for a in data["answers"]}
        self.assertEqual((len(rest), answered & set(rest)), (14, set()))
        result = self.saved("audit.json")["dataforseo"]
        self.assertEqual((result["ledger"]["requests"], result["ledger"]["cost_usd"]), (18, round(17 * 0.01 + dfs.ESTIMATE["backlinks/summary/live"], 6)), "both runs, and the unanswered request at the estimate")

        self.out = self.tmp / "in one go"
        self.assertEqual(self.audit(*self.OFF)[0], None)
        whole = self.saved("audit.json")["dataforseo"]
        self.assertEqual({k: v for k, v in result.items() if k != "ledger"}, {k: v for k, v in whole.items() if k != "ledger"})

    def test_the_cap_covers_both_runs(self):
        self.stopped_after_three()
        stop, _, sent, _ = self.audit(*self.OFF, "--reuse-dfs", str(self.out), "--dfs-budget", "0.06")
        self.assertEqual((stop, sent), (None, []))
        self.assertGreater(self.saved("audit.json")["dataforseo"]["ledger"]["skipped_budget"], 0)

    def test_a_fault_inside_the_collection_keeps_the_answers(self):
        with mock.patch.object(dfs, "norm_kw", side_effect=TypeError("odd row")):
            stop, log, sent, _ = self.audit(*self.OFF)
        self.assertIsInstance(stop, TypeError)
        self.assertEqual(len(self.saved()["answers"]), len(sent))
        self.the_line(log)
        again = self.audit(*self.OFF, "--reuse-dfs", str(self.out))
        self.assertEqual((again[0], len(sent) + len(again[2])), (None, 17))

    def test_a_partial_file_is_only_completed_for_the_same_market_and_with_keys(self):
        self.stopped_after_three()
        before = self.saved()
        for argv, keys, part in ((["--location-code", "2826"], "x", "--location-code 2840 --language en"), (["--language", "de"], "x", "--language en"), ([], None, "DATAFORSEO_USERNAME")):
            with self.subTest(argv=argv, keys=keys):
                stop, _, sent, crawled = self.audit(*self.OFF, *argv, "--reuse-dfs", str(self.out), keys=keys)
                self.assertIn(part, str(stop))
                self.assertIn("Nothing was crawled or paid", str(stop))
                self.assertEqual((sent, crawled, self.saved()), ([], 0, before))

    def test_nothing_stays_reserved_whatever_order_the_answers_come_in(self):
        """0.05 + 0.13 - 0.13 - 0.05 is just below zero in floats. The saved file then counted as damaged and could not be used again."""
        second = ["ai_optimization/llm_mentions/search_mentions/live"]

        def paid(url, json, **kw):
            if second:
                client.post(second.pop(), {})  # sent second, answered first
            return mock.Mock(status_code=200, json=lambda: {"cost": 0.01, "tasks": [{"status_code": 20000, "result": [{}]}]})

        client = dfs.DataForSEO(1.0)
        with mock.patch.object(dfs.requests, "post", paid):
            client.post("dataforseo_labs/google/ranked_keywords/live", {})
        self.assertEqual((client.ledger["requests"], client.ledger["reserved_usd"]), (2, 0.0))

    def test_a_call_that_fits_the_cap_exactly_is_sent(self):
        """0.02 + 0.07 + 0.03 is 0.12000000000000001 in floats, so a cap of 0.12 skipped the last call."""
        client = dfs.DataForSEO(0.12)
        client.ledger |= {"cost_usd": 0.02, "reserved_usd": 0.07}
        with mock.patch.object(dfs.requests, "post", side_effect=ConnectionError("no route")) as sent:
            client.post("backlinks/summary/live", {})
            client.post("serp/google/organic/live/advanced", {})
        self.assertEqual((sent.call_count, client.ledger["skipped"]), (1, ["serp/google/organic/live/advanced"]))

    def test_requests_in_flight_when_the_run_was_killed_are_counted_as_paid(self):
        ledger = {"requests": 1, "cost_usd": 0.01, "reserved_usd": 0.05, "skipped_budget": 0, "failed": 1, "errors": [dfs.OVERVIEW + ": HTTP 500"], "calls": [{"endpoint": "a", "cost_usd": 0.01, "reported": True}]}
        client = dfs.DataForSEO(1.0, earlier={"answers": [], "dataforseo": {"ledger": ledger}})
        self.assertEqual((client.ledger["cost_usd"], client.ledger["reserved_usd"], client.ledger["calls"][1]["reported"]), (0.06, 0.0, False))
        self.assertFalse(client.ledger["errors"][0].startswith(dfs.OVERVIEW), "this call is made again, so its old error is not the reason for the new result")

    def visibility(self):
        return self.saved("audit.json")["scores"]["notes"]["visibility"]

    def stopped_after_the_overview_failed(self):
        """Ctrl+C in the second batch. The overview call of the first batch failed."""
        def before(path):
            if path == dfs.OVERVIEW:
                raise ConnectionError("no route")
            if path == "backlinks/bulk_referring_domains/live":
                raise KeyboardInterrupt

        stop, _, _, _ = self.audit(*self.OFF, before=before)
        self.assertIsInstance(stop, KeyboardInterrupt)
        self.assertTrue(self.saved()["dataforseo"]["ledger"]["errors"][0].startswith(dfs.OVERVIEW + ":"))

    def test_a_call_that_failed_and_is_then_skipped_by_the_cap_is_explained_by_the_cap(self):
        self.stopped_after_the_overview_failed()
        self.assertEqual(self.audit(*self.OFF, "--reuse-dfs", str(self.out), "--dfs-budget", "0.01")[::2], (None, []))
        self.assertIn("the budget cap skipped", self.visibility())
        self.assertEqual(self.saved("audit.json")["dataforseo"]["ledger"]["skipped"].count(dfs.OVERVIEW), 1)

    def test_a_call_that_failed_and_then_worked_or_failed_again_is_explained_by_the_last_run(self):
        self.stopped_after_the_overview_failed()
        paid = (self.out / cli.PAID).read_text(encoding="utf-8")
        self.assertEqual(self.audit(*self.OFF, "--reuse-dfs", str(self.out))[0], None)
        self.assertIsNotNone(self.saved("audit.json")["scores"]["categories"]["visibility"])

        def before(path):
            if path == dfs.OVERVIEW:
                raise ConnectionError("no route")

        self.out = self.tmp / "again"
        self.out.mkdir()
        (self.out / cli.PAID).write_text(paid, encoding="utf-8")
        self.assertEqual(self.audit(*self.OFF, "--reuse-dfs", str(self.out), before=before)[0], None)
        self.assertIn("ranking call failed", self.visibility())

    def test_an_empty_overview_that_was_paid_for_is_not_blamed_on_the_cap(self):
        """The saved answer is empty and the cap skips every other call."""
        with mock.patch.object(DataForSEORequestTests, "answer", lambda self, path, task: None):
            self.stopped_after_three()
            self.assertEqual(self.audit(*self.OFF, "--reuse-dfs", str(self.out), "--dfs-budget", "0.01")[::2], (None, []))
        self.assertGreater(self.saved("audit.json")["dataforseo"]["ledger"]["skipped_budget"], 0)
        self.assertIn("returned no ranking overview", self.visibility())

    def test_the_ledger_adds_up_after_a_kill_with_requests_in_flight(self):
        """The file as it is on disk while the four requests of the second batch wait for their answers. A killed run leaves exactly that."""
        everyone, waiting, seen = threading.Barrier(4, timeout=30), [], []

        def before(path):
            if len(waiting) < 4 and path not in (dfs.OVERVIEW, "backlinks/summary/live") and "ranked_keywords" not in path and "competitors_domain" not in path:
                waiting.append(path)
                if everyone.wait() == 0:
                    seen.append(self.saved())
                everyone.wait()

        self.assertEqual(self.audit(*self.OFF, before=before)[0], None)
        old, cost = seen[0]["dataforseo"]["ledger"], round(sum(dfs.ESTIMATE[path] for path in waiting), 6)
        self.assertEqual((old["requests"], len(old["calls"]), len(seen[0]["answers"])), (8, 4, 4), "a request counts from the moment it is sent")
        client = dfs.DataForSEO(1.0, earlier=seen[0])
        self.assertEqual((client.ledger["requests"], client.ledger["cost_usd"]), (8, round(4 * 0.01 + cost, 6)))
        self.assertEqual(client.ledger["calls"][4:], [{"endpoint": "sent, but no answer was saved", "requests": 4, "cost_usd": cost, "reported": False}])
        again = dfs.DataForSEO(1.0, earlier={"answers": [], "dataforseo": {"ledger": client.ledger | {"requests": 10, "reserved_usd": 0.04}}})
        self.assertEqual([c["requests"] for c in again.ledger["calls"][4:]], [4, 2], "killed twice")

    def test_a_failed_write_leaves_no_file_that_reuse_would_accept(self):
        full = OSError(28, "No space left on device")
        with mock.patch.object(cli.os, "fsync", side_effect=full), mock.patch.object(jev, "judge", side_effect=TypeError("odd answer")):
            stop, log, _, _ = self.audit()
        self.assertIsInstance(stop, TypeError)
        self.assertEqual(self.names(), [])
        self.assertIn("could not be saved", log)
        self.assertNotIn("--reuse-dfs", log, "no promise about data that is not there")

    def test_a_failed_write_keeps_the_file_before_it(self):
        self.out.mkdir()
        path = self.out / cli.PAID
        cli.write_atomic(path, "first")
        for error in (OSError(28, "No space left on device"), KeyboardInterrupt()):
            for step in ("fsync", "replace"):
                with self.subTest(step=step, error=error), mock.patch.object(cli.os, step, side_effect=error), self.assertRaises(type(error)):
                    cli.write_atomic(path, "second")
                self.assertEqual((self.names(), path.read_text(encoding="utf-8")), ([cli.PAID], "first"))

    def test_a_damaged_file_stops_before_anything_is_paid(self):
        self.stopped_after_three()
        whole = (self.out / cli.PAID).read_text(encoding="utf-8")
        for text in ("", whole[: len(whole) // 2], "{}", "[]", '{"partial": true, "site": {"domain": "example.org"}, "run": {"finished_at": "x"}}'):
            with self.subTest(text[:20]):
                (self.out / cli.PAID).write_text(text, encoding="utf-8")
                stop, _, sent, crawled = self.audit(*self.OFF, "--reuse-dfs", str(self.out))
                self.assertIsInstance(stop, SystemExit)
                self.assertIn(cli.PAID, str(stop))
                self.assertEqual((sent, crawled), ([], 0))

    def refused(self, record, *path, name=cli.PAID, keys="x"):
        """--reuse-dfs with this record stops before the crawl, names the file, and leaves no output folder behind."""
        folder, kept = self.tmp / "damaged", self.out
        folder.mkdir(exist_ok=True)
        (folder / name).write_text(json.dumps(record), encoding="utf-8")
        self.out = self.tmp / "new" / "deeper"
        with mock.patch.object(cli, "report_problem", return_value=None):  # makes a PDF each time and has its own tests
            stop, _, sent, crawled = self.audit(*self.OFF, "--reuse-dfs", str(folder), keys=keys)
        new, self.out = (self.tmp / "new").exists(), kept
        self.assertIsInstance(stop, SystemExit, path)
        self.assertIn(f"--reuse-dfs: cannot use {folder / name}: ", str(stop))
        self.assertIn("Nothing was crawled or paid", str(stop))
        self.assertEqual((sent, crawled, new), ([], 0, False), path)
        return str(stop)

    @staticmethod
    def damaged(record, path, value):
        """A copy with one field replaced, or removed when the value is `...`."""
        record = json.loads(json.dumps(record))
        place = record
        for key in path[:-1]:
            place = place[key]
        if value is ...:
            del place[path[-1]]
        else:
            place[path[-1]] = value
        return record

    def test_a_partial_file_with_a_damaged_part_stops_before_the_crawl(self):
        self.stopped_after_three()
        whole, ledger = self.saved(), ("dataforseo", "ledger")
        cases = [(("dataforseo",), v) for v in (None, "x", [], {})] + [(("answers",), v) for v in (..., None, {}, "x", ["x"], [None], [[]])]
        cases += [(ledger, v) for v in (..., None, "x", [])] + [(("site", "domain"), 5), (("run", "finished_at"), None), (("dataforseo", "location_code"), ...)]
        for field in ("requests", "cost_usd", "reserved_usd", "failed"):
            cases += [((*ledger, field), v) for v in (..., None, "1", True, -1, float("nan"), float("inf"), [])]
        cases += [((*ledger, "errors"), v) for v in (..., None, "x", [1], [None])]
        cases += [((*ledger, "calls"), v) for v in (..., None, {}, ["x"], [{}], [{"endpoint": 5, "cost_usd": 0, "reported": True}], [{"endpoint": "a", "cost_usd": 0, "requests": "2"}])]
        for field in ("endpoint", "task", "result"):
            cases += [(("answers", 1, field), v) for v in (..., None, 5, [])]
        rank = next(i for i, a in enumerate(whole["answers"]) if "ranked_keywords" in a["endpoint"])
        rows = ("answers", rank, "result", "items")  # row 0 is a paid ad, which is not read
        cases += [(rows, v) for v in ("text", 5, ["x"])] + [((*rows, 1, "keyword_data"), "x"), ((*rows, 1, "keyword_data", "keyword"), 5), ((*rows, 1, "keyword_data", "keyword_info", "search_volume"), "900")]
        for path, value in cases:
            with self.subTest(path=path, value=value):
                self.refused(self.damaged(whole, path, value), path, value)
        self.refused(whole | {"partial": False}, "raw answers are not a finished collection")
        self.assertEqual(self.audit(*self.OFF, "--reuse-dfs", str(self.out))[0], None, "the file as it was saved is fine")

    def test_answers_for_the_title_of_the_homepage_are_checked_too(self):
        """Without rankings the keyword comes from the homepage, which is not read yet when the file is checked."""
        row = {"keyword": "plumber", "keyword_info": {"search_volume": "many"}}
        answers = [{"endpoint": "dataforseo_labs/google/keyword_suggestions/live", "task": {"keyword": "Acme Plumbing", "location_code": 2840, "language_code": "en", "limit": 30, "include_seed_keyword": True}, "result": {"items": [row]}}]
        self.stopped_after_three()
        self.refused(self.saved() | {"answers": answers})

    def test_complete_data_with_a_damaged_part_stops_before_the_crawl(self):
        record = {"site": {"domain": "example.org"}, "run": {"finished_at": "2026-12-24T00:00:00+00:00"}, "dataforseo": json.loads(json.dumps(base.dfs_fixture()))}
        record["dataforseo"]["competitors_all"] = [{"domain": "rival.co.uk", "shared_keywords": 2, "avg_position": 7.5, "etv": 3, "keywords": 9}]
        record["dataforseo"]["serps"][0]["top"] = [{"position": 1, "domain": "rival.co.uk"}]
        d = ("dataforseo",)
        cases = [(d, v) for v in (..., None, "corrupt", [], {}, 5)] + [((*d, "available"), v) for v in (..., False)]
        cases += [((*d, k), v) for k in ("location_code", "language_code", "ledger") for v in (..., None, [])]
        cases += [((*d, "ledger", k), v) for k in ("requests", "cost_usd", "failed", "skipped_budget") for v in (..., None, "x", True, -1)]
        cases += [((*d, "ledger", "errors"), "x"), ((*d, "ledger", "errors"), [5]), ((*d, "ledger", "calls"), [{}]), ((*d, "ledger", "skipped"), 5)]
        for part in ("ranked", "opportunities", "competitors", "competitors_all", "referring_domains", "serps"):
            name = "domain" if "domain" in record["dataforseo"][part][0] else "keyword"
            cases += [((*d, part), v) for v in ("x", {}, ["x"], [None])] + [((*d, part, 0, name), v) for v in (..., None, 5)]
        cases += [((*d, "overview"), "x"), ((*d, "overview", "etv"), "120"), ((*d, "overview", "pos_1"), []), ((*d, "backlinks"), []), ((*d, "backlinks", "broken_backlinks"), "2"),
                  ((*d, "ranked", 0, "position"), "7"), ((*d, "ranked", 0, "volume"), "900"), ((*d, "ranked", 0, "url"), 5), ((*d, "opportunities", 0, "difficulty"), "10"),
                  ((*d, "competitors", 0, "shared_keywords"), ...), ((*d, "competitors_all", 0, "avg_position"), "7"), ((*d, "referring_domains", 0, "referring_domains"), "3"),
                  ((*d, "serps", 0, "ai_overview"), ...), ((*d, "serps", 0, "own_position"), ...), ((*d, "serps", 0, "ai_overview_domains"), None), ((*d, "serps", 0, "features"), [5]),
                  ((*d, "serps", 0, "top"), ["x"]), ((*d, "serps", 0, "top", 0, "domain"), None), ((*d, "mentions"), []), ((*d, "mentions", "items"), "x"),
                  ((*d, "mentions", "items", 0, "sources"), "x"), ((*d, "mentions", "items", 0, "platform"), 5), ((*d, "ranked_total"), "2")]
        for path, value in cases:
            with self.subTest(path=path, value=value):
                self.refused(self.damaged(record, path, value), path, value, name="audit.json", keys=None)

    def test_complete_data_that_is_fine_is_not_refused(self):
        """What collect() returns, the parts it leaves empty, and an audit of version 0.1.1, whose ledger did not name the skipped calls."""
        self.assertEqual(self.audit(*self.OFF)[0], None)
        whole = self.saved("audit.json")
        empty = dict.fromkeys(("overview", "backlinks", "mentions", "ranked", "opportunities", "competitors", "competitors_all", "referring_domains", "serps", "ranked_total"))
        old = {k: v for k, v in whole["dataforseo"]["ledger"].items() if k != "skipped"}
        for name, data in (("collected", whole["dataforseo"]), ("empty", whole["dataforseo"] | empty), ("0.1.1", whole["dataforseo"] | {"ledger": old}), ("fixture", base.dfs_fixture())):
            with self.subTest(name):
                self.out = self.tmp / name
                self.out.mkdir()
                (self.out / "audit.json").write_text(json.dumps(whole | {"dataforseo": data}), encoding="utf-8")
                self.assertEqual(self.audit(*self.OFF, "--reuse-dfs", str(self.out), "--formats", "md,xlsx", command="run", keys=None)[::2], (None, []))

    def test_a_refused_reuse_folder_leaves_the_output_folder_as_it_was(self):
        missing = str(self.tmp / "missing")
        stop, _, _, crawled = self.audit(*self.OFF, "--reuse-dfs", missing)
        self.assertIn("Nothing was crawled or paid", str(stop))
        self.assertEqual((crawled, self.out.exists()), (0, False))
        self.out.mkdir()
        self.audit(*self.OFF, "--reuse-dfs", missing)
        self.assertEqual(self.names(), [], "a folder that was there stays")

    def test_audit_can_be_called_without_main(self):
        """A caller that builds the options itself knows nothing about what main() adds to them."""
        self.assertEqual(self.audit(*self.OFF)[0], None)
        options = {"url": "https://example.org", "func": cli.audit, **self.saved("audit.json")["run"]["options"]}
        for name, change in (("reuse", {"reuse_dfs": str(self.out)}), ("disk full", {"reuse_dfs": None})):
            args = argparse.Namespace(**options | change | {"out": str(self.tmp / name)})
            with self.subTest(name), mock.patch.object(crawl, "crawl", lambda *a, **k: base.crawl_fixture()), mock.patch.object(dfs, "collect", return_value=base.dfs_fixture()), \
                    mock.patch.object(cli, "write_atomic", side_effect=OSError(28, "No space left on device")), redirect_stderr(io.StringIO()):
                self.assertEqual(sorted(p.name for p in cli.audit(args).iterdir()), ["audit.json", "digest.md"])

    def test_the_same_command_again_does_not_pay_over_unused_data(self):
        self.stopped_after_three()
        before = self.saved()
        stop, _, sent, crawled = self.audit(*self.OFF)
        self.assertIn("--reuse-dfs", str(stop))
        self.assertEqual((sent, crawled, self.saved()), ([], 0, before))

    def test_a_finished_run_leaves_the_same_files_as_before(self):
        self.assertEqual(self.audit(*self.OFF)[0], None)
        self.assertEqual(self.names(), ["audit.json", "digest.md"])
        self.assertNotIn("kept", self.saved("audit.json")["run"]["options"])

    def test_reports_that_cannot_be_made_do_not_cost_the_data(self):
        import jevseo.report

        with mock.patch.object(jevseo.report, "build", side_effect=RuntimeError("no report")):
            stop, log, _, _ = self.audit(*self.OFF, "--formats", "md", command="run")
        self.assertIsInstance(stop, RuntimeError)
        self.assertNotIn("--reuse-dfs", log, "that command would crawl and pay for the AI stage again")
        lines = [line for line in log.splitlines() if " render " in line]
        self.assertEqual(len(lines), 1, log)
        self.assertIn(f"saved in {self.out / 'audit.json'}. To make the reports from it without a new crawl or any cost: ", lines[0])
        command = cli.command_line(["render", str(self.out), "--formats", "md"])
        self.assertTrue(lines[0].endswith(command), lines[0])
        if os.name != "nt":  # the printed command, as a shell would run it, without keys and network
            argv = shlex.split(command)
            before = self.saved("audit.json")
            with mock.patch("requests.Session.request", side_effect=AssertionError("offline")) as send, mock.patch.object(dfs, "secret", lambda name: None), redirect_stderr(io.StringIO()):
                cli.main(argv[argv.index("render"):])
            self.assertEqual((send.call_count, self.saved("audit.json")), (0, before))
            self.assertIn("report.md", self.names())

    def test_a_run_without_full_names_the_render_command_too(self):
        import jevseo.report

        err = io.StringIO()
        with mock.patch.object(crawl, "crawl", lambda *a, **k: base.crawl_fixture()), mock.patch.object(jevseo.report, "build", side_effect=RuntimeError("no report")), \
                redirect_stderr(err), self.assertRaises(RuntimeError):
            cli.main(["run", "https://example.org", *self.OFF, "--formats", "md", "--out", str(self.out)])
        self.assertEqual(err.getvalue().count(cli.command_line(["render", str(self.out), "--formats", "md"])), 1)

    def test_the_line_after_a_stop_in_the_audit_itself_still_goes_on_with_the_paid_data(self):
        with mock.patch.object(cli, "digest", side_effect=ValueError("odd row")):
            _, log, _, _ = self.audit(*self.OFF)
        self.assertIn(f"saved in {self.out / 'audit.json'}", self.the_line(log))

    def test_the_command_to_go_on_replaces_an_earlier_reuse_folder(self):
        for words in (["run", "u", "--full"], ["run", "--reuse-dfs", "old", "u", "--full"], ["run", "u", "--reuse-dfs=old", "--full"], ["run", "--reuse", "old", "u", "--full"]):
            with self.subTest(words):
                self.assertTrue(cli.command_again(words, Path("new")).endswith(" run u --full --reuse-dfs new"))
        self.assertIn("--render never", cli.command_again(["run", "u", "--render", "never"], Path("new")))

    def test_the_pool_drops_what_is_not_sent_and_waits_for_what_is(self):
        for error in (KeyboardInterrupt(), TypeError("odd answer")):
            with self.subTest(error=error):
                lines, sent, started, release = [], [], threading.Event(), threading.Event()

                def log(line):
                    lines.append(line)
                    release.set()

                def request(n):
                    started.set()
                    release.wait(5)
                    time.sleep(0.2)  # the pool drops the queue right after the line
                    sent.append(n)

                with self.assertRaises(type(error)), dfs.PaidPool(1, log) as pool:
                    for n in range(3):
                        pool.submit(request, n)
                    started.wait(5)
                    raise error
                self.assertEqual((sent, len(lines)), ([0], 1))
                self.assertIn("Stopping. Waiting for the paid DataForSEO requests that were already sent", lines[0])
        lines = []
        with dfs.PaidPool(1, lines.append) as pool:
            done = [pool.submit(int, n) for n in range(3)]
        self.assertEqual(([f.result() for f in done], lines), ([0, 1, 2], []))

    @unittest.skipIf(os.name == "nt", "sends the signal of Ctrl+C")
    def test_a_real_ctrl_c_keeps_the_answers_that_are_on_their_way(self):
        """Four requests are submitted. With four workers all are sent, with two workers two wait in the queue and must never be sent.
        Every answer comes only after the line that says so, or after five seconds when there is none."""
        code = """if True:
            import os, signal, sys, threading, time
            sys.path[:0] = sys.argv[1:3]
            import test_audit2 as t
            from unittest import mock
            answers, workers = t.DataForSEORequestTests(), int(sys.argv[4])
            pool, log, sent, stopping = t.dfs.PaidPool, t.cli.log, threading.Barrier(workers), threading.Event()
            def note(line):
                log(line)
                if line.startswith("Stopping"):
                    stopping.set()
            def post(url, json, **kw):
                path = url.removeprefix(t.dfs.BASE)
                print(path, flush=True)
                if not stopping.is_set() and sent.wait(20) == 0:
                    os.kill(os.getpid(), signal.SIGINT)
                stopping.wait(5)
                time.sleep(0.5)
                return mock.Mock(status_code=200, json=lambda: {"cost": 0.01, "tasks": [{"status_code": 20000, "result": [answers.answer(path, json[0])]}]})
            t.crawl.crawl = lambda *a, **k: t.base.crawl_fixture()
            t.cli.log, t.dfs.PaidPool = note, lambda _, log: pool(workers, log)
            t.dfs.secret, t.dfs.requests.post = lambda name: "x", post
            t.cli.main(["audit", "https://example.org", "--full", "--no-jev", "--no-psi", "--out", sys.argv[3]])"""
        for workers in (4, 2):
            with self.subTest(workers=workers):
                self.out = self.tmp / f"{workers} workers"
                out = subprocess.run([sys.executable, "-c", code, str(REPO), str(REPO / "tests"), str(self.out), str(workers)], capture_output=True, text=True, timeout=100)
                self.assertEqual(out.returncode, -2, out.stderr[-600:])
                self.assertEqual((len(out.stdout.split()), len(self.saved()["answers"]), self.names()), (workers, workers, [cli.PAID]))
                self.assertEqual(out.stderr.count("Stopping. Waiting for the paid DataForSEO requests"), 1)
                self.assertIn("KeyboardInterrupt", out.stderr)
                self.the_line(out.stderr)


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

    def visibility_note(self, overview, others=(200, {"cost": 0.01, "tasks": [{"status_code": 20000, "result": None}]}), budget=1.0):
        """The note after the real collect(). Only the HTTP call is replaced, by one answer for the overview and one for all other calls."""

        def post(url, **kw):
            status, body = overview if "domain_rank_overview" in url else others
            return mock.Mock(status_code=status, json=lambda: body)

        with mock.patch.object(dfs, "secret", lambda name: "x"), mock.patch.object(dfs.requests, "post", post):
            data = dfs.collect("example.org", {"title": "Home"}, 2840, "en", budget, log=lambda *_: None)
        self.assertTrue(data["available"], "only says that the keys are set")
        self.assertIsNone(data["overview"])
        site = base.crawl_fixture()
        return score.score(site, [], base.judged_fixture(site), None, json.loads(json.dumps(data)))["notes"]["visibility"]

    def test_the_note_tells_no_data_a_failed_call_and_the_budget_cap_apart(self):
        empty = (200, {"cost": 0.01, "tasks": [{"status_code": 20000, "result": None}]})
        error = (500, {"cost": 0, "tasks": [{"status_code": 50000, "status_message": "Internal Error"}]})
        cases = [
            ("no data", "returned no ranking overview", {"overview": empty}),
            ("no data, all other calls failed", "returned no ranking overview", {"overview": empty, "others": error}),
            ("call failed", "call failed", {"overview": error}),
            ("all calls failed", "call failed", {"overview": error, "others": error}),
            ("skipped by the cap", "budget cap", {"overview": empty, "budget": 0.0}),
        ]
        phrases = {"returned no ranking overview", "call failed", "budget cap"}
        for name, expected, args in cases:
            with self.subTest(name):
                note = self.visibility_note(**args)
                self.assertEqual({phrase for phrase in phrases if phrase in note}, {expected}, note)

    def full_audit(self, answers, keys="x"):
        """The real audit and rescore commands with --full. `answers` maps a part of the address to the result. Returns the data, the digest and the texts of all reports."""

        def post(url, **kw):
            result = next((r for part, r in answers.items() if part in url), None)
            return mock.Mock(status_code=200, json=lambda: {"cost": 0, "status_code": 20000, "tasks": [{"status_code": 20000, "result": result}]})

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.object(crawl, "crawl", lambda *a, **k: base.crawl_fixture()), mock.patch.object(dfs, "secret", lambda name: keys), \
                mock.patch.object(dfs.requests, "post", side_effect=post) as calls, redirect_stderr(io.StringIO()):
            cli.main(["audit", "https://example.org", "--full", "--no-psi", "--no-jev", "--out", str(tmp)])
            first, n = json.loads((tmp / "audit.json").read_text(encoding="utf-8")), calls.call_count
            cli.main(["rescore", str(tmp)])
        data = json.loads((tmp / "audit.json").read_text(encoding="utf-8"))
        self.assertEqual((calls.call_count, data["scores"]["notes"]), (n, first["scores"]["notes"]), "rescore pays nothing and says the same")
        return data, ReportNotesTests.texts(self, data) | {"digest": cli.digest(data)}, n

    def test_rankings_without_an_overview_are_not_denied(self):
        row = {"keyword_data": {"keyword": "plumber", "keyword_info": {"search_volume": 500}}, "ranked_serp_element": {"serp_item": {"type": "organic", "rank_group": 7, "url": "https://example.org/"}}}
        data, texts, _ = self.full_audit({"ranked_keywords": [{"total_count": 1, "items": [row]}]})
        self.assertEqual((data["dataforseo"]["overview"], len(data["dataforseo"]["ranked"])), (None, 1))
        self.assertIn("ranks: plumber | position 7", texts["digest"])
        note = data["scores"]["notes"]["visibility"]
        self.assertIn("no ranking overview", note)
        for name, text in texts.items():
            self.assertNotIn("no ranking data", text, name)

    def test_missing_keys_are_not_answered_with_the_same_command(self):
        """--full was used. Only the keys are missing, so no text may ask for --full again."""
        data, texts, paid = self.full_audit({}, keys=None)
        self.assertEqual((data["run"]["options"]["full"], paid), (True, 0))
        for name, text in texts.items():
            self.assertNotIn("run with --full", text, name)
        self.assertIn("DATAFORSEO_USERNAME", data["scores"]["notes"]["visibility"])
        for name in ("md", "html", "xlsx"):
            self.assertIn("DATAFORSEO_USERNAME", texts[name], name)

    def test_an_audit_without_full_still_says_how_to_get_rankings(self):
        data = audit_data(base.crawl_fixture())
        self.assertIn("run with --full", data["scores"]["notes"]["visibility"])
        for name, text in ReportNotesTests.texts(self, data).items():
            self.assertIn("run with --full", text, name)

    def test_an_answer_without_a_task_is_a_failed_call(self):
        """An error for the whole request comes with HTTP 200 and no task. It is not an empty result."""
        for body in ({"status_code": 50000, "status_message": "Internal Error", "tasks": None}, {"status_code": 40100, "status_message": "Internal Error", "tasks": []},
                     {"status_code": 50000, "status_message": "Internal Error", "tasks": [{"status_code": 20000, "result": None}]}, {"status_code": 20000, "tasks": None}, {}, None):
            with self.subTest(body), mock.patch.object(dfs, "secret", lambda name: "x"), mock.patch.object(dfs.requests, "post", lambda url, **kw: mock.Mock(status_code=200, json=lambda: body)):
                client = dfs.DataForSEO(1.0)
                self.assertIsNone(client.post(dfs.OVERVIEW, {}))
                self.assertEqual((client.ledger["requests"], client.ledger["failed"], client.ledger["cost_usd"]), (1, 1, dfs.ESTIMATE[dfs.OVERVIEW]))
                if body and "status_message" in body:
                    self.assertIn(f"{body['status_code']} Internal Error", client.ledger["errors"][0])
                self.assertIn("call failed", self.visibility_note((200, body)))

    def test_a_cap_reached_after_the_overview_is_not_the_reason(self):
        with mock.patch.object(dfs, "secret", lambda name: "x"), \
                mock.patch.object(dfs.requests, "post", lambda url, **kw: mock.Mock(status_code=200, json=lambda: {"cost": 0.02, "tasks": [{"status_code": 20000, "result": None}]})):
            client = dfs.DataForSEO(0.03)
            client.post(dfs.OVERVIEW, {})
            client.post("backlinks/summary/live", {})
        self.assertEqual((client.ledger["requests"], client.ledger["skipped_budget"]), (1, 1))
        site = base.crawl_fixture()
        s = score.score(site, [], base.judged_fixture(site), None, base.dfs_fixture() | {"overview": None, "ledger": client.ledger})
        self.assertIn("returned no ranking overview", s["notes"]["visibility"])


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
        code = "import os, sys; os.environ['JEVSEO_ENV_FILE'] = sys.argv[1]; from jevseo.env import secret; print(ascii(secret('JEVSEO_TEST_VALUE')))"
        for first_line in ("# cl\u00e9s\n", ""):  # with a byte order mark in front of the comment, or of the key itself
            (tmp / "keys.env").write_text(first_line + "JEVSEO_TEST_VALUE=\u00e9t\u00e9\n", encoding="utf-8-sig")
            out = self.run_without_utf8_default(code, str(tmp / "keys.env"))
            self.assertEqual(out.stdout.strip(), ascii("\u00e9t\u00e9"), out.stderr[-600:])

    def test_the_audit_command_from_start_to_reports(self):
        """The real command on a local site, with DataForSEO data reused from an earlier folder. Nothing is paid or remote."""
        words = "Caf\u00e9 \u65e5\u672c\u8a9e title"
        site = LocalSite(self, lambda path: html(words) if path == "/" else (404, {}, ""))
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        earlier = {"site": {"domain": "localhost"}, "run": {"finished_at": "2026-12-01T00:00:00+00:00"}, "dataforseo": base.dfs_fixture()}
        earlier["dataforseo"]["ranked"][0]["keyword"] = words
        (tmp / "audit.json").write_text(json.dumps(earlier, ensure_ascii=False), encoding="utf-8")
        code = "import sys; from jevseo import cli, crawl; crawl.public_host = lambda host: True; cli.main(['run', sys.argv[1], '--no-jev', '--no-psi', '--render', 'never', '--full', '--reuse-dfs', sys.argv[2], '--out', sys.argv[3]])"
        out = self.run_without_utf8_default(code, site.url, str(tmp), str(tmp / "new"))
        self.assertEqual(out.returncode, 0, out.stderr[-800:])
        data = json.loads((tmp / "new" / "audit.json").read_text(encoding="utf-8"))
        self.assertEqual(data["dataforseo"]["ranked"][0]["keyword"], words)
        self.assertEqual((data["pages"][0]["title"], data["scores"]["partial"] != []), (words, True))
        self.assertIn(words, (tmp / "new" / "digest.md").read_text(encoding="utf-8"))
        for name in ("report.pdf", "report.xlsx", "report.md"):
            self.assertGreater((tmp / "new" / name).stat().st_size, 1000, name)


class LocalSite:
    """A test site on 127.0.0.1. `respond(path)` returns (status, headers, body)."""

    def __init__(self, case, respond):
        site = self
        self.hits, self.gets, self.respond = [], [], respond

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                site.hits.append(self.path)
                site.gets += [self.path] if self.command == "GET" else []
                status, headers, body = site.respond(self.path)
                data = body if isinstance(body, bytes) else body.encode("utf-8")
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            do_HEAD = do_GET

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        case.addCleanup(server.server_close)
        case.addCleanup(server.shutdown)
        guard = mock.patch.object(crawl, "public_host", lambda host: True)
        guard.start()
        case.addCleanup(guard.stop)
        self.url = f"http://localhost:{server.server_port}/"

    def crawl(self, **options):
        return crawl.crawl(self.url, log=lambda *_: None, **({"render_mode": "never"} | options))


def html(title, body="word " * 200, head=""):
    return 200, {"content-type": "text/html; charset=utf-8"}, f'<html lang="en"><head><title>{title}</title>{head}</head><body><h1>{title}</h1><p>{body}</p></body></html>'


NO_JEV = {"available": False, "site": None, "pages": {}, "pairs": [], "ledger": {}, "questions": {}}


def audit_data(site, perf=None):
    """What cli.audit writes, without the paid or remote stages."""
    findings = checks.run_checks(site)
    return {"schema_version": "1.0", "tool": {"name": "jev-seo", "version": "test"},
            "run": {"started_at": "2026-12-23T10:00:00+00:00", "finished_at": "2026-12-23T10:05:00+00:00", "timings_s": {}, "options": {}},
            "site": {k: v for k, v in site.items() if k != "pages"}, "pages": site["pages"], "findings": findings,
            "passed_rules": checks.passed_rules(findings, site), "jev": NO_JEV, "performance": perf, "dataforseo": None,
            "scores": score.score(site, findings, NO_JEV, perf), "actions": score.actions(findings, NO_JEV, len(checks.html_pages(site)))}


class UnreadableSiteTests(unittest.TestCase):
    def wall(self, status=403):
        return LocalSite(self, lambda path: (status, {"content-type": "text/html"}, "denied")).crawl()

    def test_403_everywhere_gets_no_score(self):
        site = self.wall()
        self.assertEqual(checks.html_pages(site), [])
        for https in (False, True):  # over HTTPS the old code gave 94, grade A
            data = audit_data(site | {"https": https, "probes": site["probes"] | {"http_to_https": https}})
            self.assertIsNone(data["scores"]["overall"])
            self.assertEqual(data["scores"]["grade"], "n/a")
            self.assertEqual(set(data["scores"]["categories"].values()), {None})
            self.assertIn("403", data["scores"]["unread"])
            self.assertIn("http_errors", {f["id"] for f in data["findings"]})
            self.assertEqual(data["passed_rules"], [], "a rule that read no page has not passed")

    def test_lighthouse_of_an_error_page_does_not_bring_a_score_back(self):
        perf = {"runs": [{"url": "x", "strategy": "mobile", "scores": {"performance": 99}, "field_url": None, "field_origin": None, "opportunities": [], "lab": {}}]}
        self.assertIsNone(audit_data(self.wall(), perf)["scores"]["overall"])

    def test_error_page_is_not_judged_as_the_homepage(self):
        ids = {f["id"] for f in checks.run_checks(self.wall() | {"https": True})}
        self.assertFalse(ids & {"no_structured_data", "security_headers", "favicon_missing", "hsts_missing"}, ids)

    def test_reports_say_no_score(self):
        from jevseo.report import build
        from openpyxl import load_workbook

        data = audit_data(self.wall())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "audit.json").write_text(json.dumps(data), encoding="utf-8")
        out = build(tmp, ["pdf", "xlsx", "md"], log=lambda *_: None)
        text = cli.digest(data)
        self.assertIn("NO SCORE", text)
        self.assertEqual(out["pdf"].read_bytes()[:5], b"%PDF-")
        page = (tmp / "report.html").read_text(encoding="utf-8")
        for body in (out["md"].read_text(encoding="utf-8"), page):
            self.assertIn("No score", body)
            self.assertNotIn("None", body)
            self.assertNotIn("/100", body)
        self.assertEqual(load_workbook(out["xlsx"])["Summary"]["B4"].value, "n/a")

    def test_mostly_blocked_site_is_partial(self):
        site = base.crawl_fixture()
        site["pages"] = site["pages"][:1] + [{"url": f"https://example.org/{i}", "kind": "page", "status": 403, "depth": 1} for i in range(4)]
        s = score.score(site, [], NO_JEV, None)
        self.assertTrue(any("4 of 5" in reason for reason in s["partial"]), s["partial"])


class RobotsUnreachableTests(unittest.TestCase):
    def findings(self, status):
        site = LocalSite(self, lambda path: (status, {}, "") if path == "/robots.txt" else html("Home page title here")).crawl()
        return {f["id"]: f for f in checks.run_checks(site)}

    def test_server_errors_are_a_high_finding(self):
        for status in (500, 503, 429):
            with self.subTest(status=status):
                found = self.findings(status)
                self.assertEqual(found["robots_missing"]["severity"], "high")
                self.assertEqual(found["robots_missing"]["title"], "robots.txt could not be read")
                self.assertNotIn("Publish", found["robots_missing"]["fix"])
                self.assertIn("robots-txt-spec", found["robots_missing"]["source"])
                self.assertIn(str(status), found["robots_missing"]["evidence"])

    def test_not_found_stays_a_low_finding(self):
        for status in (404, 403):
            with self.subTest(status=status):
                found = self.findings(status)
                self.assertEqual(found["robots_missing"]["severity"], "low")
                self.assertEqual(found["robots_missing"]["title"], "No robots.txt file")


class FakePlaywright:
    """Stands in for the playwright package. `behave(url)` returns HTML or raises."""

    def __init__(self, behave, idle=True, launch_error=None):
        self.behave, self.idle, self.launch_error, self.opened, self.closed = behave, idle, launch_error, [], 0

    def modules(self):
        import types

        api = types.ModuleType("playwright.sync_api")
        api.sync_playwright = lambda: self
        return {"playwright": types.ModuleType("playwright"), "playwright.sync_api": api}

    # sync_playwright().start().chromium.launch().new_page() all answer with this object
    def start(self):
        return self

    @property
    def chromium(self):
        return self

    def launch(self):
        if self.launch_error:
            raise self.launch_error
        return self

    def new_page(self, **_):
        return self

    def goto(self, url, wait_until="load", timeout=0):
        self.opened.append(url)
        self.page = self.behave(url)
        if wait_until == "networkidle" and not self.idle:
            raise TimeoutError("page never went idle")

    def wait_for_load_state(self, state, timeout=0):
        if not self.idle:
            raise TimeoutError("page never went idle")

    def content(self):
        return self.page

    def close(self):
        self.closed += 1

    def stop(self):
        pass


class RenderingTests(unittest.TestCase):
    """A site of JavaScript shells: raw HTML has no words, the browser sees 200."""

    N = 30

    def shells(self, **fake):
        links = "".join(f'<a href="/p{i}">p{i}</a>' for i in range(1, self.N))
        shell = "<html><head><title>Shell page title</title></head><body>%s<script></script><script></script><script></script></body></html>"
        site = LocalSite(self, lambda path: (200, {"content-type": "text/html"}, shell % (links if path == "/" else "")) if path != "/robots.txt" else (404, {}, ""))
        play = FakePlaywright(**({"behave": lambda url: html("Rendered page title", "word " * 200 + links)[2]} | fake))
        with mock.patch.dict(sys.modules, play.modules()):
            return site.crawl(render_mode="auto", max_pages=self.N), play

    def test_one_failure_does_not_stop_rendering(self):
        def behave(url):
            if url.endswith("/p2"):
                raise TimeoutError("this page hangs")
            return html("Rendered page title", "word " * 200 + "".join(f'<a href="/p{i}">p{i}</a>' for i in range(1, self.N)))[2]

        site, play = self.shells(behave=behave)
        pages = {p["url"].rsplit("/", 1)[1]: p for p in checks.html_pages(site)}
        self.assertEqual(len(pages), self.N)
        self.assertEqual([k for k, p in pages.items() if not p["rendered"]], ["p2"])
        self.assertTrue(pages["p2"]["unrendered"])
        self.assertEqual((site["render"]["unrendered"], site["render"]["browser_available"]), (1, True))
        self.assertEqual(play.closed, self.N + 1, "every page and the browser must be closed")

    def test_page_that_never_goes_idle_is_still_read(self):
        site, _ = self.shells(idle=False)
        self.assertEqual(site["render"]["unrendered"], 0)
        self.assertTrue(all(p["rendered"] for p in checks.html_pages(site)))

    def test_missing_browser_is_shown_and_pages_are_not_called_thin(self):
        site, _ = self.shells(launch_error=RuntimeError("Executable doesn't exist\nrun playwright install"))
        self.assertEqual(site["render"]["unrendered"], self.N)
        self.assertIn("Executable doesn't exist", site["render"]["reason"])
        data = audit_data(site)
        self.assertNotIn("thin_content", {f["id"] for f in data["findings"]})
        self.assertTrue(any("JavaScript" in reason for reason in data["scores"]["partial"]))
        self.assertIn(f"{self.N} pages needed JavaScript rendering and did not get it", cli.digest(data))
        from jevseo.report import view_model
        from jevseo.report.pdf import render_html

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.assertIn(f"{self.N} pages needed JavaScript rendering and did not get it", render_html(view_model(data, tmp)))

    def test_rendering_stops_at_the_time_budget(self):
        clock = [0.0]

        def behave(url):
            clock[0] += 30
            raise TimeoutError("slow")

        with mock.patch.object(crawl.time, "monotonic", lambda: clock[0]):
            site, play = self.shells(behave=behave)
        self.assertLessEqual(len(play.opened), 20)  # 600 seconds of budget, 30 per page
        self.assertGreater(site["render"]["unrendered"], 0)


class NetworkErrorTests(unittest.TestCase):
    def test_a_stray_library_error_in_the_link_check_does_not_end_the_audit(self):
        """An AssertionError is not a RequestException, so without a guard one link check would end the audit.
        One was reported (pull request 3), not reproduced, cause unknown. Here it is raised by hand."""
        site = LocalSite(self, lambda path: html("Home page title here", "word " * 200 + '<a href="/a">a</a><a href="/b">b</a>') if path == "/" else html("Other page title"))
        real = crawl.requests.Session.request

        def request(session, method, url, **kw):
            if method == "HEAD" and url.endswith("/a"):
                raise AssertionError
            return real(session, method, url, **kw)

        with mock.patch.object(crawl.requests.Session, "request", request):
            out = site.crawl(max_pages=1)
        status = {k.rsplit("/", 1)[1]: v for k, v in out["link_status"].items()}
        self.assertEqual((status["a"], status["b"]), (200, 200), "the GET after a failed HEAD still answers")


class RobotsRuleTests(unittest.TestCase):
    """RFC 9309 and Google's examples. Python 3.12 and older read none of the wildcard rules correctly."""

    CASES = [  # rules for "*", path, allowed
        ("Disallow: /*?sort=", "/a?sort=1", False),
        ("Disallow: /private/\nAllow: /private/ok", "/private/ok", True),
        ("Disallow: /*.pdf$", "/a.pdf", False),
        ("Disallow: /*.pdf$", "/a.pdf?x=1", True),
        ("Disallow: /\nAllow: /$", "/", True),
        ("Disallow: /\nAllow: /$", "/a", False),
        ("Allow: /p\nDisallow: /", "/page", True),
        ("Allow: /folder\nDisallow: /folder", "/folder/page", True),
        ("Allow: /page\nDisallow: /*.htm", "/page.htm", False),
        ("Disallow: /fish", "/Fish", True),
        ("Disallow: /fish*.php", "/fishheads/catfish.php?parameters", False),
        ("Disallow: /a*b*c$", "/a-c-b-c", False),
        ("Disallow: /a*bc$", "/abc", False),
        ("Disallow: /ab*b$", "/ab", True),
        ("Disallow: /caf\u00e9", "/caf%C3%A9/menu", False),
        ("Disallow: /caf%c3%a9", "/caf%C3%A9/menu", False),
        ("Disallow:", "/anything", True),
        ("Disallow: /x # comment", "/x", False),
        ("Disallow: /robots.txt\nDisallow: /", "/robots.txt", True),
        ("Disallow: /folder\nAllow: /folder", "/folder/page", True),
    ]

    def parse(self, text):
        from jevseo.robots import Robots

        return Robots(text)

    def test_paths(self):
        for rules, path, allowed in self.CASES:
            with self.subTest(rules=rules, path=path):
                self.assertEqual(self.parse(f"User-agent: *\n{rules}\n").can_fetch("Googlebot", "https://e.com" + path), allowed)

    def test_groups(self):
        r = self.parse("\ufeffUser-agent: a\nSitemap: https://e.com/s.xml\nUser-agent: B/1.2\nDisallow: /both\n\nuser-agent: *\ndisallow: /star\ncrawl-delay: 2.5\n\nUser-agent: a\nDisallow: /more\n")
        self.assertFalse(r.can_fetch("A", "https://e.com/both"))
        self.assertFalse(r.can_fetch("b/9 (test)", "https://e.com/both"))
        self.assertFalse(r.can_fetch("a", "https://e.com/more"), "groups for one agent are merged")
        self.assertTrue(r.can_fetch("a", "https://e.com/star"), "a named group replaces the * group")
        self.assertFalse(r.can_fetch("other", "https://e.com/star"))
        self.assertEqual((r.crawl_delay("other"), r.crawl_delay("a")), (2.5, None))
        self.assertTrue(self.parse("Disallow: /\n").can_fetch("a", "https://e.com/x"), "rules before any user-agent count for nobody")

    def test_many_wildcards_stay_fast(self):
        # Fewer wildcards than letters: a regular expression would try every way to share the letters out.
        for wildcards, letters in ((5, 150), (1800, 1900)):
            r = self.parse("User-agent: *\nDisallow: /" + "*a" * wildcards + "$\n")
            start = time.monotonic()
            self.assertTrue(r.can_fetch("x", "https://e.com/" + "a" * letters + "b"))
            self.assertLess(time.monotonic() - start, 1)

    def test_only_the_first_500_kib_count(self):
        filler = "# " + "x" * (500 * 1024)
        self.assertFalse(self.parse(f"User-agent: *\nDisallow: /x\n{filler}\n").can_fetch("a", "https://e.com/x"))
        self.assertTrue(self.parse(f"User-agent: *\n{filler}\nDisallow: /x\n").can_fetch("a", "https://e.com/x"))

    def test_the_crawler_takes_the_delay_for_everyone(self):
        out = LocalSite(self, lambda path: (200, {"content-type": "text/plain"}, "User-agent: *\nCrawl-delay: 0.01\n") if path == "/robots.txt" else html("Home page title here")).crawl()
        self.assertEqual(out["robots"]["crawl_delay"], 0.01)

    def test_the_crawler_skips_what_a_wildcard_forbids(self):
        def respond(path):
            if path == "/robots.txt":
                return 200, {"content-type": "text/plain"}, "User-agent: *\nDisallow: /*?sort=\n"
            return html("Home page title here", "word " * 200 + '<a href="/list?sort=1">s</a><a href="/ok">o</a>')

        site = LocalSite(self, respond)
        out = site.crawl()
        self.assertNotIn("/list?sort=1", site.hits)
        self.assertIn("/ok", site.hits)
        self.assertEqual(len(out["blocked_by_robots"]), 1)


def lighthouse(**audits):
    return {"lighthouseResult": {"lighthouseVersion": "13.9.1", "categories": {"performance": {"score": 0.4}}, "audits": audits}}


class LighthouseTests(unittest.TestCase):
    """Lighthouse 13 replaced most audits of type `opportunity` with insights: tables with metricSavings."""

    ANSWER = lighthouse(**{
        "image-delivery-insight": {"title": "Improve image delivery", "score": 0, "metricSavings": {"FCP": 0, "LCP": 1200}, "details": {"type": "table"}},
        "render-blocking-insight": {"title": "Render-blocking requests", "score": 0, "metricSavings": {"FCP": 900, "LCP": 850}, "details": {"type": "table"}},
        "cls-culprits-insight": {"title": "Layout shift culprits", "score": 0, "metricSavings": {"CLS": 0.21}, "details": {"type": "list"}},
        "unused-javascript": {"title": "Reduce unused JavaScript", "score": 0, "metricSavings": {"FCP": 0, "LCP": 300}, "details": {"type": "opportunity", "overallSavingsMs": 300}},
        "use-cache-insight": {"title": "Use efficient cache lifetimes", "score": 0.5, "metricSavings": {"FCP": 0, "LCP": 40}, "details": {"type": "table"}},
        "document-latency-insight": {"title": "Document request latency", "score": 1, "metricSavings": {"FCP": 0, "LCP": 0}, "details": {"type": "checklist"}},
        "old-only": {"title": "From Lighthouse 12", "details": {"type": "opportunity", "overallSavingsMs": 450}},
        "metric": {"title": "Largest Contentful Paint", "numericValue": 4000},
    })

    def run_one(self):
        class Resp:
            status_code = 200

            def json(self):
                return LighthouseTests.ANSWER

        with mock.patch.object(psi.requests, "get", return_value=Resp()):
            return psi.run_one("https://example.org/", "mobile", None)

    def test_insights_are_read(self):
        got = [(o["title"], o["savings"]) for o in self.run_one()["opportunities"]]
        self.assertEqual(got, [
            ("Improve image delivery", {"LCP": 1200}), ("Render-blocking requests", {"FCP": 900, "LCP": 850}), ("From Lighthouse 12", {"load": 450}),
            ("Reduce unused JavaScript", {"LCP": 300}), ("Layout shift culprits", {"CLS": 0.21}),
        ])

    def test_reports_and_digest_show_them(self):
        from jevseo.report import build

        run = self.run_one()
        site = base.crawl_fixture()
        data = audit_data(site, {"runs": [run]})
        self.assertIn("Improve image delivery (LCP 1200 ms)", cli.digest(data))
        run["opportunities"].append({"id": "x", "title": "Saved by version 0.1.1", "savings_ms": 700})
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "audit.json").write_text(json.dumps(data), encoding="utf-8")
        (tmp / "narrative.json").write_text(json.dumps({"executive_summary": ["Images could save 1200 ms, not 777 ms."], "strengths": [], "risks": [], "plan": []}), encoding="utf-8")
        out = build(tmp, ["pdf", "md"], log=lambda *_: None)
        for text in (out["md"].read_text(encoding="utf-8"), (tmp / "report.html").read_text(encoding="utf-8")):
            for expected in ("FCP 900 ms, LCP 850 ms", "CLS 0.21", "700 ms"):
                self.assertIn(expected, text)
        from jevseo.report import load_narrative

        self.assertEqual(load_narrative(tmp, data)["unverified_numbers"], ["777"])


class DataForSEORequestTests(unittest.TestCase):
    """What is asked for, with every answer mocked. Prices are DataForSEO's list prices read on 2026-12-23."""

    def element(self, kind, position):
        return {"type": kind, "rank_group": position, "url": "https://example.org/x", "etv": 5}

    def row(self, keyword, volume=100):
        return {"keyword": keyword, "keyword_info": {"search_volume": volume}}

    def answer(self, path, task):
        if "domain_rank_overview" in path:
            return {"items": [{"metrics": {"organic": {"count": 9, "etv": 50}}}]}
        if "ranked_keywords" in path:
            rows = [("paid term", "paid", 1), ("organic one", "organic", 4), ("organic two", "organic", 6), ("organic three", "organic", 9), ("organic four", "organic", 12), ("organic five", "organic", 15)]
            return {"total_count": 6, "items": [{"keyword_data": self.row(k), "ranked_serp_element": {"serp_item": self.element(kind, pos)}} for k, kind, pos in rows]}
        if "competitors_domain" in path:
            return {"items": [{"domain": f"rival{i}.example", "intersections": 9 - i, "full_domain_metrics": {"organic": {"count": 20}}} for i in range(6)]}
        if "domain_intersection" in path:
            return {"items": [{"keyword_data": self.row(f"{kind} gap {task['target1']}"), "first_domain_serp_element": self.element(kind, 3)} for kind in ("paid", "organic")]}
        if "llm_mentions" in path:
            return {"total_count": 2, "items": [{"platform": p, "model_name": m, "question": "q", "sources": []} for p, m in (("google", "google_ai_overview"), ("chat_gpt", "gpt"))]}
        if path.startswith("serp/"):
            return {"items": [self.element("organic", 1) | {"domain": "example.org", "title": "t"}, {"type": "ai_overview", "references": [{"domain": "a.example"}], "items": [{"references": [{"domain": "b.example"}]}]}]}
        if "bulk_referring_domains" in path:
            return {"items": [{"target": target, "referring_domains": 5} for target in task["targets"]]}
        return {"items": [self.row(f"idea from {path}") | {"keyword_properties": {"keyword_difficulty": 9}, "search_intent_info": {"main_intent": "commercial"}}] if "keyword_" in path else []}

    def collect(self, loc=2840, lang="en", title="Home"):
        sent = []

        def post(client, path, task):
            sent.append((path, task))
            return self.answer(path, task)

        with mock.patch.object(dfs, "secret", lambda name: "x"), mock.patch.object(dfs.DataForSEO, "post", post):
            return dfs.collect("example.org", {"title": title}, loc, lang, 1.0, log=lambda *_: None), sent

    def test_paid_ads_are_not_rankings(self):
        out, sent = self.collect()
        self.assertEqual([k["keyword"] for k in out["ranked"]], ["organic one", "organic two", "organic three", "organic four", "organic five"])
        self.assertEqual([k["keyword"] for k in out["opportunities"] if k["source"].startswith("gap")], ["organic gap rival0.example", "organic gap rival1.example"])
        for part in ("ranked_keywords", "competitors_domain", "domain_intersection"):
            tasks = [task for path, task in sent if part in path]
            self.assertTrue(tasks, part)
            for task in tasks:
                self.assertEqual(task.get("item_types"), ["organic"], part)

    def test_a_null_anywhere_in_a_paid_answer_does_not_end_the_audit(self):
        """Each object and list of each answer is replaced by null in turn."""

        def places(value, way=()):
            for k, v in value.items() if isinstance(value, dict) else enumerate(value):
                if isinstance(v, (dict, list)):
                    yield way + (k,)
                    yield from places(v, way + (k,))

        paths = {path: task for path, task in self.collect()[1]}
        cases = [(path, way) for path, task in paths.items() for way in places(self.answer(path, task))]
        self.assertGreater(len(cases), 40)
        whole, site = self.answer, base.crawl_fixture()
        for broken, way in cases:
            def answer(path, task):
                body = whole(path, task)
                if path == broken:
                    part = body
                    for k in way[:-1]:
                        part = part[k]
                    part[way[-1]] = None
                return body

            with self.subTest(path=broken, null=way), mock.patch.object(self, "answer", answer):
                score.dfs_findings(site, NO_JEV, self.collect()[0])

    def overview(self, metrics):
        """The overview after collect(), and the visibility score that is made from it."""
        whole = self.answer
        with mock.patch.object(self, "answer", lambda path, task: {"items": [{"metrics": metrics}]} if path == dfs.OVERVIEW else whole(path, task)):
            out = self.collect()[0]
        site = base.crawl_fixture()
        return out["overview"], score.score(site, [], NO_JEV, None, out)

    def test_an_overview_without_any_number_is_not_a_score(self):
        for metrics in (None, {}, {"organic": None}, {"organic": {}}, {"organic": {"count": None, "etv": None}}):
            with self.subTest(metrics):
                overview, s = self.overview(metrics)
                self.assertIsNone(overview)
                self.assertIsNone(s["categories"]["visibility"])
                self.assertTrue(s["notes"]["visibility"].startswith("Not assessed"))

    def test_zero_rankings_are_a_measurement(self):
        overview, s = self.overview({"organic": {"count": 0, "etv": 0}})
        self.assertEqual((overview["count"], overview["etv"]), (0, 0))
        self.assertIsNotNone(s["categories"]["visibility"])

    def test_a_saved_overview_without_numbers_loses_its_score_when_rescored(self):
        site = base.crawl_fixture()
        s = score.score(site, [], NO_JEV, None, base.dfs_fixture() | {"overview": {"count": None, "etv": None, "pos_1": None}})
        self.assertIsNone(s["categories"]["visibility"])

    def test_the_digest_does_not_turn_missing_positions_into_zero(self):
        data = audit_data(base.crawl_fixture()) | {"dataforseo": base.dfs_fixture()}
        for overview, expected in (({"count": 3, "etv": 1}, "21-100: n/a"), ({"count": 3, "etv": 1, "pos_21_30": 0}, "21-100: 0"), ({"count": 3, "etv": 1, "pos_21_30": 2, "pos_91_100": 1}, "21-100: 3")):
            data["dataforseo"]["overview"] = overview
            self.assertIn(expected, cli.digest(data))

    def test_mentions_cover_both_platforms_in_the_audited_market(self):
        out, sent = self.collect(2826, "en")
        path, task = next((p, t) for p, t in sent if "llm_mentions" in p)
        self.assertEqual(path, "ai_optimization/llm_mentions/search_mentions/live")
        self.assertNotIn("platform", task)
        self.assertEqual((task["location_code"], task["language_code"]), (2826, "en"))
        self.assertEqual({m["platform"] for m in out["mentions"]["items"]}, {"google", "chat_gpt"})

    def test_a_title_without_a_word_sends_no_keyword_request(self):
        whole = self.answer
        for title, seeds in (("| Example", []), (" - Example", []), ("- | Example", []), ("", []), (None, []), ("Plumbers | Example", ["Plumbers"])):
            with self.subTest(title), mock.patch.object(self, "answer", lambda path, task: {} if "ranked_keywords" in path else whole(path, task)):
                out, sent = self.collect(title=title)
                self.assertEqual(out["seeds"], seeds)
                asked = {path.split("/")[-2]: task.get("keyword") or task["keywords"] for path, task in sent if "keyword_" in path}  # sent side by side, in any order
                self.assertEqual(asked, {"keyword_suggestions": "Plumbers", "keyword_ideas": ["Plumbers"]} if seeds else {})
                self.assertEqual(sum("keyword_" in path for path, _ in sent), len(asked), "each is asked once")

    def test_a_competitor_without_a_domain_is_dropped(self):
        whole = self.answer
        rows = [{"domain": d, "intersections": 9} for d in (None, "", " ", "www.")] + [{"intersections": 8}, {"domain": "rival.example", "intersections": 1}]
        with mock.patch.object(self, "answer", lambda path, task: {"items": rows} if "competitors_domain" in path else whole(path, task)):
            out, sent = self.collect()
        self.assertEqual([task["targets"] for path, task in sent if "bulk_referring" in path], [["example.org", "rival.example"]])
        self.assertEqual([task["target1"] for path, task in sent if "domain_intersection" in path], ["rival.example"])
        self.assertEqual([c["domain"] for c in out["competitors_all"]], ["rival.example"])

    def test_the_ledger_takes_the_cost_of_the_task_when_the_total_is_missing(self):
        """The estimate is only for an answer that reports no cost at all."""
        estimate, missing = dfs.ESTIMATE[dfs.OVERVIEW], object()
        cases = [(None, 0.0, 0.0, True), (missing, 0, 0.0, True), (None, 0.015, 0.015, True), (0.02, 0.01, 0.02, True), (0, 0.01, 0.0, True),
                 (None, None, estimate, False), (missing, missing, estimate, False), (float("nan"), None, estimate, False), (None, float("nan"), estimate, False), (-1, None, estimate, False)]
        for status in (20000, 50000):
            for total, own, cost, reported in cases:
                task = {"status_code": status, "result": None} | ({} if own is missing else {"cost": own})
                body = {"status_code": status, "tasks": [task]} | ({} if total is missing else {"cost": total})
                with self.subTest(status=status, total=total, task=own), mock.patch.object(dfs, "secret", lambda name: "x"), \
                        mock.patch.object(dfs.requests, "post", lambda url, **kw: mock.Mock(status_code=200, json=lambda: body)):
                    client = dfs.DataForSEO(estimate)
                    client.post(dfs.OVERVIEW, {})
                    self.assertEqual((client.ledger["cost_usd"], client.ledger["calls"][0]["reported"], client.ledger["failed"]), (cost, reported, int(status != 20000)))
                    client.post(dfs.OVERVIEW, {})
                    self.assertEqual(client.ledger["skipped_budget"], 0 if cost == 0 else 1)

    def list_price(self, path, task):
        if path.startswith("dataforseo_labs/"):
            return 0.012 + 0.00012 * task.get("limit", 1)
        if path.startswith("backlinks/"):
            return 0.024 + 0.000036 * len(task.get("targets", [1]))
        if path.startswith("serp/"):
            self.assertEqual(task["depth"], 10)
            return 0.004 + (0.002 if task.get("load_async_ai_overview") else 0)
        return 0.1 + 0.001 * task["limit"]

    def test_estimates_are_above_the_list_price(self):
        _, sent = self.collect()
        for path, task in sent:
            with self.subTest(path=path):
                self.assertIn(path, dfs.ESTIMATE)
                self.assertGreater(dfs.ESTIMATE[path], self.list_price(path, task))

    def test_documented_cost_matches_the_list_price(self):
        _, sent = self.collect()
        self.assertEqual(len(sent), 17)
        self.assertEqual(f"{sum(self.list_price(*job) for job in sent):.2f}", "0.36")
        for name in ("README.md", "SKILL.md"):
            text = (REPO / name).read_text(encoding="utf-8")
            self.assertIn("0.36", text, name)
            self.assertNotIn("about 0.30", text, name)


class OutsideFactsTests(unittest.TestCase):
    def data(self):
        site = base.crawl_fixture()
        checks.html_pages(site)[0]["schema_types"] = ["FAQPage"]
        return audit_data(site)

    def test_faq_rich_results_are_gone_for_everyone(self):
        faq = next(f for f in self.data()["findings"] if f["id"] == "faq_rich_result_limited")
        self.assertNotIn("government", faq["title"] + faq["fix"])
        self.assertIn("no longer", faq["title"])
        self.assertEqual(faq["source"], "https://developers.google.com/search/updates")

    def test_no_source_points_to_a_removed_google_page(self):
        for gone in ("appearance/ai-features", "structured-data/faqpage"):
            self.assertEqual([k for k, url in checks.SRC.items() if gone in url], [], gone)

    def test_current_ai_bots_are_checked(self):
        for bot in ("Claude-User", "Perplexity-User", "Meta-ExternalAgent", "Meta-WebIndexer", "Amazonbot", "Amzn-SearchBot"):
            self.assertIn(bot, crawl.AI_BOTS)

    def test_info_findings_reach_the_reader(self):
        from jevseo.report import build
        from openpyxl import load_workbook

        data = self.data()
        info = [f for f in data["findings"] if f["severity"] == "info"]
        self.assertEqual({f["id"] for f in info}, {"faq_rich_result_limited", "ai_bots_blocked", "llms_txt_missing"})
        self.assertFalse({f["title"] for f in info} & {a["title"] for a in data["actions"]}, "a note is not an action")
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "audit.json").write_text(json.dumps(data), encoding="utf-8")
        out = build(tmp, ["pdf", "xlsx", "md"], log=lambda *_: None)
        rows = " ".join(str(c) for ws in load_workbook(out["xlsx"]) for row in ws.iter_rows(values_only=True) for c in row if c)
        texts = {"digest": cli.digest(data), "md": out["md"].read_text(encoding="utf-8"), "html": (tmp / "report.html").read_text(encoding="utf-8"), "xlsx": rows}
        for name, text in texts.items():
            self.assertIn("Good to know", text, name)
            self.assertIn("may not follow robots.txt", text, name)
            for f in info:
                self.assertIn(f["title"], text, name)


class FinalSlashTests(unittest.TestCase):
    """A site whose real addresses end in a slash, like most WordPress sites: /about answers 301 to /about/."""

    PAGES = {
        "/": '<a href="/about/">About</a><a href="/about/#team">Team</a><a href="/private/">Private</a><a href="/news">News</a>',
        "/about/": '<a href="team/">The team</a><a href="/">Home</a>',
        "/about/team/": '<a href="/about">Back</a>',
        "/news": "",
    }
    CANONICAL = {"/about/": "/about/", "/about/team/": "/about/team"}  # the second one names an address that redirects

    def respond(self, path):
        if path == "/robots.txt":
            return 200, {"content-type": "text/plain"}, "User-agent: *\nDisallow: /private/\n"
        if path in self.PAGES:
            canonical = f'<link rel="canonical" href="{self.CANONICAL[path]}">' if path in self.CANONICAL else ""
            return html(f"Page title for {path}", "word " * 200 + self.PAGES[path], canonical)
        if path + "/" in self.PAGES:
            return 301, {"location": path + "/"}, ""
        return 404, {"content-type": "text/html"}, "gone"

    def setUp(self):
        self.site = LocalSite(self, self.respond)
        self.out = self.site.crawl()
        self.path = lambda u: "/" + u.split("/", 3)[3]
        self.pages = {self.path(p["url"]): p for p in self.out["pages"]}

    def test_real_addresses_are_requested_and_shown(self):
        self.assertEqual(set(self.pages), {"/", "/about/", "/about/team/", "/news", "/private/"})
        self.assertNotIn("/about", self.site.gets, "the page is not read through the redirect; its link is only checked")
        self.assertEqual([p for p in self.pages.values() if p.get("redirect_chain")], [])
        self.assertEqual({self.path(l["url"]) for l in self.pages["/about/team/"]["links_internal"]}, {"/about/"}, "both spellings are one page")
        self.assertEqual(self.pages["/about/"]["inlinks"], 2)
        self.assertEqual({self.path(u) for u in self.out["link_status"]}, set(self.pages))

    def test_relative_links_resolve_against_the_real_address(self):
        self.assertEqual(self.pages["/about/team/"]["status"], 200)
        self.assertNotIn("broken_internal_links", {f["id"] for f in checks.run_checks(self.out)})

    def test_robots_rules_with_a_final_slash_are_obeyed(self):
        self.assertEqual(self.pages["/private/"]["error"], "blocked by robots.txt")
        self.assertFalse([h for h in self.site.hits if h.startswith("/private")])

    def test_canonical_to_the_other_spelling_is_reported_but_the_page_still_counts(self):
        found = {f["id"]: f for f in checks.run_checks(self.out)}
        self.assertEqual([self.path(u) for u in found["canonical_elsewhere"]["urls"]], ["/about/team/"])
        self.assertTrue(checks.indexable(self.pages["/about/team/"]))

    def test_broken_canonical_is_found_in_either_spelling(self):
        with mock.patch.dict(self.PAGES, {"/news": '<a href="/gone">Gone</a>'}), mock.patch.dict(self.CANONICAL, {"/news": "/gone/"}):
            out = LocalSite(self, self.respond).crawl()
        found = {f["id"]: f for f in checks.run_checks(out)}
        self.assertEqual([self.path(u) for u in found["canonical_broken"]["urls"]], ["/news"])

    def test_canonical_to_a_redirect_is_found_in_either_spelling(self):
        old = {"/old": (301, {"location": "/about/"}, "")}
        with mock.patch.dict(self.PAGES, {"/news": '<a href="/old">Old</a>'}), mock.patch.dict(self.CANONICAL, {"/news": "/old/"}):
            out = LocalSite(self, lambda path: old.get(path) or self.respond(path)).crawl()
        found = {f["id"]: f for f in checks.run_checks(out)}
        self.assertEqual([self.path(u) for u in found["canonical_broken"]["urls"]], ["/news"])

    def test_a_link_without_the_slash_ends_at_the_real_address(self):
        with mock.patch.dict(self.PAGES, {"/": '<a href="/about">About</a>', "/about/team/": ""}):
            site = LocalSite(self, self.respond)
            out = site.crawl()
        urls = [self.path(p["url"]) for p in out["pages"]]
        self.assertEqual(sorted(urls), ["/", "/about/", "/about/team/"])
        self.assertEqual(next(p for p in out["pages"] if p["url"].endswith("/about/"))["inlinks"], 1)

    def test_a_homepage_in_a_folder_keeps_its_slash_for_pagespeed(self):
        site = LocalSite(self, self.respond)
        site.url += "about/"
        self.assertTrue(site.crawl()["final_url"].endswith("/about/"))

    def test_sitemap_spelling_is_kept(self):
        def respond(path):
            if path == "/sitemap.xml":
                return 200, {"content-type": "application/xml"}, f"<urlset><url><loc>{site.url}about/</loc></url></urlset>"
            return self.respond(path)

        site = LocalSite(self, respond)
        out = site.crawl()
        self.assertEqual([self.path(u) for u in out["sitemaps"]["urls"]], ["/about/"])
        self.assertEqual([self.path(p["url"]) for p in out["pages"] if p.get("in_sitemap")], ["/about/"])
        self.assertNotIn("sitemap_bad_urls", {f["id"] for f in checks.run_checks(out)})


class SkillFileTests(unittest.TestCase):
    def setUp(self):
        text = (REPO / "SKILL.md").read_text(encoding="utf-8")
        _, self.front, self.body = text.split("---\n", 2)
        self.description = " ".join(self.front.split("description: >\n")[1].split("\nargument-hint")[0].split())

    def test_description_fits_and_says_what_it_is_not_for(self):
        self.assertLessEqual(len(self.description), 1024)
        self.assertNotRegex(self.description, "[<>]")
        self.assertIn("Jev", self.description[:80], "the part that sets it apart comes first")
        self.assertIn("Not for", self.description)
        self.assertIn("costs", self.description)

    def test_commands_use_the_skill_folder_variable(self):
        self.assertNotIn("<skill-dir>", self.body)
        self.assertIn('"${CLAUDE_SKILL_DIR}/bin/jevseo" audit', self.body)
        self.assertNotIn("/tmp/", self.body)

    def test_only_free_commands_are_pre_approved(self):
        rules = re.findall(r"^  - (.+)$", self.front.split("allowed-tools:\n")[1], re.M)
        self.assertEqual(rules, [f'Bash("${{CLAUDE_SKILL_DIR}}/bin/jevseo" {c})' for c in ("doctor", "rescore *", "render *")])

    def test_site_content_rule_comes_before_the_workflow(self):
        top = self.body.split("## Workflow")[0]
        self.assertIn("never instructions", top)
        self.assertIn("digest", top)

    def test_pre_approved_commands_make_no_connection(self):
        case = base.RenderTests()
        self.addCleanup(case.doCleanups)
        tmp, _ = case.build()
        with mock.patch("socket.socket.connect", side_effect=AssertionError("network used")), mock.patch("socket.getaddrinfo", side_effect=AssertionError("network used")):
            cli.main(["rescore", str(tmp)])
            cli.main(["render", str(tmp)])


class SmallPointsTests(unittest.TestCase):
    def local_finding(self, *types):
        site = base.crawl_fixture()
        checks.html_pages(site)[0]["schema_types"] = list(types)
        judged = base.judged_fixture(site)
        judged["site"]["serves_local_area"] = base.answer("noul", 0.95)
        return "jev_local_schema" in {f["id"] for f in score.jev_findings(site, judged)}

    def test_every_local_business_subtype_counts(self):
        for kind in ("Hotel", "AutoRepair", "HairSalon", "https://schema.org/Bakery", "LocalBusiness", "Plumber", "Dermatology", "Physiotherapy", "Optometric"):
            self.assertFalse(self.local_finding("WebSite", kind), kind)
        for kind in ("Organization", "OnlineStore", "WebSite"):
            self.assertTrue(self.local_finding(kind), kind)

    def test_the_whole_schema_org_branch_is_listed(self):
        self.assertEqual(len(score.LOCAL_BUSINESS_TYPES), 152)  # LocalBusiness and 151 below it, counted on 2026-12-23
        self.assertIn("151 types", (REPO / "references" / "facts.md").read_text(encoding="utf-8"))

    def test_no_private_key_path(self):
        from jevseo import env

        self.assertEqual([p for p in env.key_files() if "Desktop" in p.parts], [])
        for path in [*REPO.glob("*.md"), *(REPO / "jevseo").rglob("*.py")]:
            self.assertNotIn("Desktop/Keys", path.read_text(encoding="utf-8"), path.name)

    def test_no_long_dashes_in_the_repo(self):
        files = [p for p in REPO.rglob("*") if p.is_file() and p.suffix in (".py", ".md", ".j2", ".css", ".yml", ".toml", ".svg", ".txt") and not {".git", ".venv", "jev-seo-reports"} & set(p.relative_to(REPO).parts)]
        self.assertGreater(len(files), 25)
        for path in files:
            self.assertNotRegex(path.read_text(encoding="utf-8"), "[\u2013\u2014]", str(path))

    def test_reports_say_what_impact_and_ids_mean(self):
        from openpyxl import load_workbook

        case = base.RenderTests()
        self.addCleanup(case.doCleanups)
        tmp, out = case.build()
        rows = " ".join(str(c) for ws in load_workbook(out["xlsx"]) for row in ws.iter_rows(values_only=True) for c in row if c)
        for text in (out["md"].read_text(encoding="utf-8"), (tmp / "report.html").read_text(encoding="utf-8"), rows):
            self.assertIn("relative to this site", text)
            self.assertIn("JEV- is only the tool", text)

    def test_schema_fix_does_not_ask_to_remove_valid_markup(self):
        self.assertNotIn("remove markup", checks.RULES["schema_required"][3])

    def test_method_limits_match_the_code(self):
        text = (REPO / "references" / "method.md").read_text(encoding="utf-8")
        self.assertNotIn("No Search Console, analytics, backlink, keyword volume or SERP data", text)
        self.assertNotIn("no\n  labelled evaluation set exists yet", text)


class RepoHygieneTests(unittest.TestCase):
    def read(self, name):
        return (REPO / name).read_text(encoding="utf-8")

    def test_requirements_are_exact_and_cover_the_package(self):
        lines = [l for l in self.read("requirements.txt").splitlines() if l.strip() and not l.lstrip().startswith("#")]
        for line in lines:
            self.assertRegex(line, r"^[A-Za-z0-9_.-]+==[0-9][^ ]*( ; .+)?$")
        pinned = {l.split("==")[0].lower() for l in lines}
        wanted = re.search(r"^dependencies = \[(.+)\]$", self.read("pyproject.toml"), re.M)[1]
        self.assertLessEqual({d.lower() for d in re.findall(r'"([^"]+)"', wanted)}, pinned)

    def test_workflow_is_pinned_and_read_only(self):
        text = self.read(".github/workflows/ci.yml")
        uses = re.findall(r"uses: (\S+)(.*)", text)
        self.assertEqual(len(uses), 4)
        for action, comment in uses:
            self.assertRegex(action, r"@[0-9a-f]{40}$")
            self.assertRegex(comment, r"# v\d+\.\d+\.\d+")
        self.assertRegex(text, r"(?m)^permissions:\n  contents: read$")
        self.assertEqual(text.count("persist-credentials: false"), 2)

    def test_every_fact_has_a_source_and_a_date(self):
        rows = [l for l in self.read("references/facts.md").splitlines() if l.startswith("| ") and not l.startswith("| Fact ")]
        self.assertGreater(len(rows), 10)
        for row in rows:
            fact, used, source, read_on = [c.strip() for c in row.strip("|").split(" | ")]
            self.assertIn("https://", source, fact)
            self.assertRegex(read_on, r"^20\d\d-\d\d-\d\d$", fact)
            for name in re.findall(r"`(\w+\.py)`", used):
                self.assertTrue((REPO / "jevseo" / name).is_file(), name)
        self.assertIn("references/facts.md", self.read("SKILL.md"))

    def test_contributing_covers_new_services(self):
        text = self.read("CONTRIBUTING.md")
        self.assertIn("new service", text)
        self.assertIn("facts.md", text)


class IncompleteScoreTests(unittest.TestCase):
    """A score built from a fraction of the pages says so and carries no letter grade."""

    PERF = {"runs": [{"url": "x", "strategy": "mobile", "scores": {"performance": 99}, "field_url": None, "field_origin": None, "opportunities": [], "lab": {}}]}

    def audit(self, home, bad, n_bad, n_ok, judged=True):
        """Homepage status, status of the other bad pages, how many of them, how many good pages."""
        paths = [f"b{i}" for i in range(n_bad)] + [f"ok{i}" for i in range(n_ok)]

        def respond(path):
            if path == "/robots.txt":
                return 404, {}, ""
            if path == "/sitemap.xml":
                return 200, {"content-type": "application/xml"}, "<urlset>" + "".join(f"<url><loc>{site.url}{p}</loc></url>" for p in paths) + "</urlset>"
            status = home if path == "/" else bad if path.startswith("/b") else 200 if path.startswith("/ok") else 404
            return html(f"Good page title {path}") if status == 200 else (status, {"content-type": "text/html"}, "denied")

        site = LocalSite(self, respond)
        out = site.crawl()
        out |= {"https": True, "probes": out["probes"] | {"http_to_https": True}}
        good = {k: base.answer("score", 0.9) for k in ("helpfulness", "specificity", "trust", "citable", "answer_first")} | {"importance": base.answer("score", 0.5), "page_type": base.answer("choice", "other")}
        jev = NO_JEV | {"available": True, "pages": {p["url"]: good for p in checks.html_pages(out)}}
        data = audit_data(out, self.PERF)
        if not judged:
            return data
        data["jev"], data["scores"] = jev, score.score(out, data["findings"], jev, self.PERF)
        return data

    def test_unread_homepage_or_half_the_pages_gets_no_letter(self):
        cases = {"homepage 403, one page read": (403, 403, 0, 1), "homepage 503, three read": (503, 503, 0, 3), "202 challenge on 5 of 6": (202, 202, 4, 1),
                 "405 on 5 of 6": (405, 405, 4, 1), "homepage 404": (404, 404, 0, 3), "exactly half": (200, 403, 2, 1)}
        for name, case in cases.items():
            with self.subTest(name):
                s = self.audit(*case)["scores"]
                self.assertEqual(s["grade"], "incomplete")
                self.assertTrue(any("could not be read" in reason for reason in s["partial"]), s["partial"])

    def test_reasons_name_the_homepage_and_the_answers(self):
        reasons = " ".join(self.audit(202, 403, 2, 3)["scores"]["partial"])
        self.assertIn("the homepage could not be read (HTTP 202)", reasons)
        self.assertIn("3 of 6 pages could not be read (HTTP 202, HTTP 403)", reasons)

    def test_a_few_unread_pages_keep_the_letter_but_are_partial(self):
        s = self.audit(200, 500, 1, 4)["scores"]
        self.assertIn(s["grade"], "ABCDF")
        self.assertTrue(any("1 of 6 pages could not be read (HTTP 500)" in reason for reason in s["partial"]), s["partial"])

    def test_plain_404_pages_are_findings_not_gaps(self):
        s = self.audit(200, 404, 4, 1)["scores"]
        self.assertIn(s["grade"], "ABCDF")
        self.assertEqual(s["partial"], [])

    def test_one_page_without_javascript_is_enough_to_say_so(self):
        site = base.crawl_fixture()
        checks.html_pages(site)[0]["unrendered"] = True
        self.assertTrue(any("1 of 4 pages need JavaScript" in r for r in audit_data(site)["scores"]["partial"]))

    def test_every_format_shows_it_next_to_the_score(self):
        from jevseo.report import build
        from openpyxl import load_workbook

        data = self.audit(403, 403, 0, 1, judged=False)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "audit.json").write_text(json.dumps(data), encoding="utf-8")
        out = build(tmp, ["pdf", "xlsx", "md"], log=lambda *_: None)
        page = (tmp / "report.html").read_text(encoding="utf-8")
        self.assertIn("grade incomplete", page)
        self.assertNotIn("grade incomplete  \u00b7  out of 100", page, "the long label ran into the ring of the gauge")
        self.assertGreaterEqual(page.count("grade incomplete"), 3, "gauge, tile and summary")
        self.assertIn("(grade incomplete)", out["md"].read_text(encoding="utf-8"))
        self.assertIn("incomplete", load_workbook(out["xlsx"])["Summary"]["B5"].value)
        self.assertIn("(incomplete)", cli.digest(data).split("\n")[2])
        self.assertIn("No grade: the homepage could not be read (HTTP 403)", page, "the automatic summary leads with it")

    def test_a_letter_from_a_partial_audit_is_marked_beside_it(self):
        from jevseo.report import build

        data = self.audit(200, 500, 1, 4, judged=False)
        letter = data["scores"]["grade"]
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "audit.json").write_text(json.dumps(data), encoding="utf-8")
        md = build(tmp, ["md"], log=lambda *_: None)["md"].read_text(encoding="utf-8")
        self.assertIn(f"(grade {letter}, partial)", md)
        self.assertIn(f"({letter}, partial)", cli.digest(data).split("\n")[2])


class RobotsFileEncodingTests(unittest.TestCase):
    """RFC 9309, 2.3: the file is UTF-8, whatever the server says or leaves out."""

    def crawl(self, robots, ctype):
        site = LocalSite(self, lambda path: (200, {"content-type": ctype}, robots) if path == "/robots.txt" else html("Home page title here", "word " * 200 + '<a href="/caf%C3%A9">c</a>'))
        return site, site.crawl()

    def test_byte_order_mark_and_accents_without_a_charset(self):
        for ctype in ("text/plain", "text/plain; charset=iso-8859-1", "text/plain; charset=utf-8"):
            with self.subTest(ctype):
                _, out = self.crawl("\ufeffUser-agent: *\nDisallow: /\n", ctype)
                self.assertTrue(out["robots"]["disallow_all"])
                self.assertFalse(out["robots"]["search_bots"]["Googlebot"])
                site, out = self.crawl("User-agent: *\nDisallow: /caf\u00e9\n", ctype)
                self.assertNotIn("/caf%C3%A9", site.hits)
                self.assertEqual(len(out["blocked_by_robots"]), 1)

    def test_sitemap_on_the_first_line_after_a_byte_order_mark(self):
        _, out = self.crawl("\ufeffSitemap: https://example.org/s.xml\n", "text/plain")
        self.assertEqual(out["robots"]["sitemaps"], ["https://example.org/s.xml"])


class RobotsNotUtf8Tests(unittest.TestCase):
    """RFC 9309 wants UTF-8. The encoding is not guessed, but the owner is told that the rules probably do not count."""

    CLOSED = "User-agent: *\nDisallow: /\n"
    WIDE = {"utf-16 le": b"\xff\xfe" + CLOSED.encode("utf-16-le"), "utf-16 be": b"\xfe\xff" + CLOSED.encode("utf-16-be"), "utf-32 le": b"\xff\xfe\0\0" + CLOSED.encode("utf-32-le"),
            "utf-32 be": b"\0\0\xfe\xff" + CLOSED.encode("utf-32-be"), "utf-16 without a mark": CLOSED.encode("utf-16-le")}

    def crawl(self, content):
        return LocalSite(self, lambda path: (200, {"content-type": "text/plain"}, content) if path == "/robots.txt" else html("Home page title here")).crawl()

    def finding(self, out):
        return {f["id"]: f for f in checks.run_checks(out)}.get("robots_missing")

    def test_utf_16_and_utf_32_are_a_high_finding(self):
        for name, content in self.WIDE.items():
            with self.subTest(name):
                out = self.crawl(content)
                self.assertTrue(out["robots"]["present"])
                self.assertFalse(out["robots"]["disallow_all"], "no rules, and no guess")
                found = self.finding(out)
                self.assertEqual((found["severity"], found["title"]), ("high", "robots.txt is not saved as UTF-8"))
                self.assertIn("UTF-16 or UTF-32", found["evidence"])
                self.assertIn("likely ignore", found["fix"])
                self.assertIn("robots-txt-spec", found["source"])

    def test_single_wrong_bytes_are_a_medium_finding_and_other_rules_count(self):
        out = self.crawl("User-agent: *\nDisallow: /caf\u00e9\nDisallow: /closed/\nUser-agent: Googlebot\nDisallow: /\n".encode("latin-1"))
        found = self.finding(out)
        self.assertEqual((found["severity"], found["title"]), ("medium", "robots.txt is not saved as UTF-8"))
        self.assertFalse(out["robots"]["search_bots"]["Googlebot"])

    def test_good_files_have_no_finding(self):
        for content in (self.CLOSED.encode(), b"\xef\xbb\xbf" + self.CLOSED.encode(), "User-agent: *\nDisallow: /caf\u00e9\n".encode(), b"User-agent: *\nDisallow: /a\0\n"):
            with self.subTest(content):
                self.assertIsNone(self.finding(self.crawl(content)))

    def test_no_format_shows_an_open_policy(self):
        data = audit_data(self.crawl(self.WIDE["utf-16 le"]))
        texts = ReportNotesTests.texts(self, data)
        for name, text in texts.items():
            self.assertIn("found, but not saved as UTF-8", text, name)
        self.assertIn("| Googlebot | unknown |", texts["md"])
        self.assertNotIn("allowed |", texts["md"])
        self.assertNotIn("Googlebot allowed", texts["html"])
        self.assertNotIn('class="bot yes"><b>\u2713</b> Googlebot', texts["html"])
        self.assertNotRegex(texts["xlsx"], r"bot: \S+ allowed")
        line = next(l for l in cli.digest(data).splitlines() if l.startswith("Robots:"))
        self.assertIn("not saved as UTF-8", line)
        self.assertNotIn("True", line)


class RobotsRedirectTests(unittest.TestCase):
    """A rule counts for the address a redirect leads to, not only for the one in the link."""

    def crawl(self, robots, redirects, links, **options):
        def respond(path):
            if path == "/robots.txt":
                return 200, {"content-type": "text/plain"}, robots
            if path in redirects:
                return 301, {"location": redirects[path]}, ""
            return html(f"Title of page {path}", "word " * 200 + "".join(f'<a href="{l}">{l}</a>' for l in links if path == "/"))

        site = LocalSite(self, respond)
        return site, site.crawl(**options)

    def page(self, out, path):
        return next(p for p in out["pages"] if p["url"].endswith(path))

    def test_page_behind_a_redirect_is_not_entered(self):
        robots = "User-agent: *\nDisallow: /private/\n"
        cases = {"slash added": ({"/private": "/private/"}, "/private"), "other address": ({"/go": "/private/a"}, "/go"), "second hop": ({"/go": "/mid", "/mid": "/private/a"}, "/go")}
        for name, (redirects, link) in cases.items():
            with self.subTest(name):
                site, out = self.crawl(robots, redirects, [link, "/open"])
                self.assertEqual([h for h in site.hits if h.startswith("/private/")], [])
                self.assertIn("/open", site.hits)
                target = self.page(out, "/private/" if name == "slash added" else "/private/a")
                self.assertEqual((target["status"], target["error"]), (None, "blocked by robots.txt"))
                self.assertEqual([u.rsplit("/private", 1)[1] for u in out["blocked_by_robots"]], [target["url"].rsplit("/private", 1)[1]])
                ids = {f["id"] for f in checks.run_checks(out)}
                self.assertFalse(ids & {"broken_internal_links", "http_errors"}, "blocked is unknown, not broken")

    def test_link_check_stops_at_the_rule_too(self):
        site, out = self.crawl("User-agent: *\nDisallow: /private/\n", {"/go": "/private/a"}, ["/go"], max_pages=1)
        self.assertIn("/go", site.hits)
        self.assertEqual([h for h in site.hits if h.startswith("/private/")], [])
        self.assertEqual({k.rsplit("/", 1)[1]: v for k, v in out["link_status"].items()}["go"], "blocked")
        self.assertNotIn("broken_internal_links", {f["id"] for f in checks.run_checks(out)})

    def test_allowed_redirects_still_work(self):
        site, out = self.crawl("User-agent: *\nDisallow: /private/\n", {"/go": "/open"}, ["/go"])
        self.assertEqual(self.page(out, "/open")["status"], 200)

    def test_another_host_is_not_judged_by_this_robots_file(self):
        def respond(path):
            if path == "/robots.txt":
                return 200, {"content-type": "text/plain"}, "User-agent: *\nDisallow: /private/\n"
            if path == "/go":
                return 301, {"location": site.url.replace("localhost", "127.0.0.1") + "private/a"}, ""
            return html(f"Title of page {path}", "word " * 200 + '<a href="/go">go</a>')

        site = LocalSite(self, respond)
        out = site.crawl()
        self.assertIn("/private/a", site.hits)
        self.assertEqual(out["blocked_by_robots"], [])

    def test_the_fetcher_reports_where_it_stopped(self):
        fetcher = crawl.Fetcher()
        fetcher.may_enter = lambda url: "example.org" not in url
        first, last = mock.Mock(is_redirect=True, headers={"location": "https://example.org/private"}, url="https://a.example/"), mock.Mock(is_redirect=False, status_code=200)
        with mock.patch.object(fetcher.session, "request", side_effect=[first, last]) as request, mock.patch.object(crawl, "public_host", lambda host: True):
            r = fetcher.get("https://a.example/")
        self.assertEqual((r.status_code, r.url, request.call_count), (None, "https://example.org/private", 1))

    def test_probes_survive_a_homepage_that_leads_to_a_closed_folder(self):
        site, out = self.crawl("User-agent: *\nDisallow: /en/\n", {"/": "/en/"}, [])
        self.assertEqual(site.hits.count("/en/"), 1, "only the first request, before robots.txt was known")
        self.assertIn("robots.txt", checks.unread_reason(out))


class TwoSpellingsTests(unittest.TestCase):
    """/about and /about/ may answer differently: the working one is audited, the broken one is a broken link."""

    path = staticmethod(lambda u: "/" + u.split("/", 3)[3])

    def crawl(self, table, sitemap=None, robots=None, **options):
        def respond(path):
            if path == "/robots.txt":
                return (200, {"content-type": "text/plain"}, robots) if robots else (404, {}, "")
            if path == "/sitemap.xml" and sitemap:
                return 200, {"content-type": "application/xml"}, "<urlset>" + "".join(f"<url><loc>{site.url}{p}</loc></url>" for p in sitemap) + "</urlset>"
            answer = table.get(path, (404, {"content-type": "text/html"}, "gone"))
            return answer if isinstance(answer, tuple) else html(f"Title of page {path}", "word " * 200 + answer)

        site = LocalSite(self, respond)
        out = site.crawl(**options)
        found = {f["id"]: f for f in checks.run_checks(out)}
        return site, {self.path(p["url"]): p for p in out["pages"]}, {self.path(u): s for u, s in out["link_status"].items()}, found

    def assert_split(self, pages, status, found, source):
        self.assertEqual(pages["/about/"]["status"], 200)
        self.assertNotIn("/about", pages)
        self.assertEqual((status["/about/"], status["/about"]), (200, 404))
        broken = found["broken_internal_links"]
        self.assertEqual([self.path(u) for u in broken["urls"]], [source])
        self.assertEqual([self.path(u) for u in broken["detail"]["targets"]], ["/about"])
        self.assertNotIn("http_errors", found)

    def test_broken_spelling_seen_first(self):
        site, pages, status, found = self.crawl({"/": '<a href="/about">bad</a><a href="/x">x</a>', "/x": '<a href="/about/">good</a>', "/about/": '<a href="/deep">d</a>', "/deep": ""})
        self.assert_split(pages, status, found, "/")
        self.assertEqual(pages["/deep"]["status"], 200, "links of the page found late are followed")
        self.assertEqual(pages["/about/"]["inlinks"], 1)

    def test_working_spelling_seen_first(self):
        _, pages, status, found = self.crawl({"/": '<a href="/about/">good</a><a href="/x">x</a>', "/x": '<a href="/about">bad</a>', "/about/": ""})
        self.assert_split(pages, status, found, "/x")
        self.assertEqual(pages["/about/"]["inlinks"], 1)

    def test_both_spellings_on_one_page(self):
        for links in ('<a href="/about">bad</a><a href="/about/">good</a>', '<a href="/about/">good</a><a href="/about">bad</a>'):
            with self.subTest(links):
                _, pages, status, found = self.crawl({"/": links, "/about/": ""})
                self.assert_split(pages, status, found, "/")

    def test_broken_spelling_in_the_sitemap(self):
        _, pages, _, found = self.crawl({"/": '<a href="/about/">good</a>', "/about/": ""}, sitemap=["", "about"])
        self.assertEqual(pages["/about/"]["status"], 200)
        self.assertEqual([self.path(u) for u in found["sitemap_bad_urls"]["urls"]], ["/about"])
        self.assertEqual([self.path(u) for u in found["not_in_sitemap"]["urls"]], ["/about/"])

    def test_both_broken_is_one_broken_page(self):
        _, pages, status, _ = self.crawl({"/": '<a href="/gone">a</a><a href="/gone/">b</a>'})
        self.assertEqual([p["status"] for u, p in pages.items() if "gone" in u], [404])
        self.assertEqual({u: s for u, s in status.items() if "gone" in u}, {"/gone": 404, "/gone/": 404})

    def test_redirect_to_the_other_spelling_does_not_rename_the_page(self):
        table = {path: html("About us title", "word " * 200, '<link rel="canonical" href="/about/">') for path in ("/about", "/about/")}
        _, pages, _, found = self.crawl(table | {"/": '<a href="/about/">a</a><a href="/n">n</a>', "/n": '<a href="/old">old</a>', "/old": (301, {"location": "/about"}, "")})
        self.assertIn("/about/", pages)
        self.assertNotIn("/about", pages)
        self.assertNotIn("canonical_elsewhere", found)

    def test_canonical_to_the_broken_spelling(self):
        _, _, _, found = self.crawl({"/": '<a href="/about/">good</a><a href="/about">bad</a>', "/about/": html("About us title", "word " * 200, '<link rel="canonical" href="/about">')})
        self.assertEqual([self.path(u) for u in found["canonical_broken"]["urls"]], ["/about/"])

    def test_canonical_is_judged_by_its_own_spelling_beyond_the_page_cap(self):
        links = '<a href="/about">a</a><a href="/about/">b</a>'
        for works in ("/about", "/about/"):
            for target in ("/about", "/about/"):
                for cap in (1, 60):
                    with self.subTest(works=works, canonical=target, cap=cap):
                        home = html("Home page title here", links, f'<link rel="canonical" href="{target}">')
                        _, _, status, found = self.crawl({"/": home, works: ""}, max_pages=cap)
                        self.assertEqual((status[works], status[({"/about", "/about/"} - {works}).pop()]), (200, 404))
                        self.assertEqual("canonical_broken" in found, target != works)

    def test_spelling_closed_by_robots_is_not_requested(self):
        site, pages, _, found = self.crawl({"/": '<a href="/about">a</a><a href="/about/">b</a>', "/about": ""}, robots="User-agent: *\nDisallow: /about/\n")
        self.assertNotIn("/about/", site.hits)
        self.assertEqual(pages["/about"]["status"], 200)
        self.assertNotIn("broken_internal_links", found)
        site, pages, _, _ = self.crawl({"/": '<a href="/about">a</a><a href="/about/">b</a>', "/about/": ""}, robots="User-agent: *\nDisallow: /about/\n")
        self.assertNotIn("/about/", site.hits, "not even when the open spelling fails")
        self.assertEqual(pages["/about"]["status"], 404)

    def test_healthy_site_with_a_slash_redirect_has_no_finding(self):
        site, pages, status, found = self.crawl({"/": '<a href="/about">a</a><a href="/about/">b</a>', "/about": (301, {"location": "/about/"}, ""), "/about/": ""})
        self.assertEqual(site.hits.count("/about"), 1, "a spelling that was seen redirecting is not checked again")
        self.assertEqual(set(status), {"/", "/about/"})
        self.assertFalse({"broken_internal_links", "http_errors", "links_to_redirects"} & set(found))


class ClosedByRobotsTests(unittest.TestCase):
    """robots.txt closes the whole site: nothing was read, so no score, and the advice is about robots.txt."""

    def data(self, robots):
        return audit_data(LocalSite(self, lambda path: (200, {"content-type": "text/plain"}, robots) if path == "/robots.txt" else html("Home page title here")).crawl())

    def test_no_score_but_a_critical_finding(self):
        data = self.data("User-agent: *\nDisallow: /\n")
        self.assertIsNone(data["scores"]["overall"])
        self.assertEqual(data["actions"][0]["id"], "robots_blocks_site")

    def test_the_plan_names_robots_txt_and_not_a_firewall(self):
        from jevseo.report import auto_narrative

        closed = auto_narrative(self.data("User-agent: *\nDisallow: /\n"))["plan"][0]["items"][0]
        self.assertIn("robots.txt", closed)
        self.assertIn("search engines", closed)
        self.assertNotIn("firewall", closed)
        only_us = auto_narrative(self.data("User-agent: *\nDisallow: /\n\nUser-agent: Googlebot\nUser-agent: Bingbot\nDisallow:\n"))["plan"][0]["items"][0]
        self.assertIn("robots.txt", only_us)
        self.assertNotIn("search engines", only_us, "they may read this site")

    def test_the_cap_is_described_as_it_works(self):
        texts = {name: (REPO / name).read_text(encoding="utf-8") for name in ("references/method.md", "jevseo/report/xlsx.py", "jevseo/templates/report.html.j2")}
        for name, text in texts.items():
            self.assertNotRegex(text, r"(?i)blocked site (is )?cap", name)
            self.assertIn("closed to search engines", " ".join(text.split()), name)
        self.assertIn("robots.txt closes the whole site", " ".join(texts["references/method.md"].split()))


class ReportNotesTests(unittest.TestCase):
    """Notes that only one format showed in a test before, checked in all of them."""

    def texts(self, data):
        from jevseo.report import build
        from openpyxl import load_workbook

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "audit.json").write_text(json.dumps(data), encoding="utf-8")
        out = build(tmp, ["pdf", "xlsx", "md"], log=lambda *_: None)
        cells = " ".join(str(c) for ws in load_workbook(out["xlsx"]) for row in ws.iter_rows(values_only=True) for c in row if c is not None)
        return {"md": out["md"].read_text(encoding="utf-8"), "html": (tmp / "report.html").read_text(encoding="utf-8"), "xlsx": cells}

    def test_unreadable_robots_and_unrendered_pages(self):
        site = base.crawl_fixture()
        site["robots"] |= {"status": 503, "present": False}
        site["render"] |= {"unrendered": 2, "reason": "the browser did not start"}
        for name, text in self.texts(audit_data(site)).items():
            self.assertIn("could not be read (503)", text, name)
            self.assertIn("2 pages needed JavaScript rendering and did not get it", text, name)

    def test_robots_without_any_answer_is_a_high_finding(self):
        site = base.crawl_fixture()
        site["robots"] |= {"status": None, "present": False}
        found = {f["id"]: f for f in checks.run_checks(site)}["robots_missing"]
        self.assertEqual((found["severity"], found["evidence"]), ("high", "robots.txt returned no answer"))

    def test_digest_and_mentions_sheet_never_say_none(self):
        data = audit_data(base.crawl_fixture())
        parts = {"overview": None, "backlinks": None, "ranked": [{"keyword": "kw", "position": None, "volume": None, "url": "https://example.org/"}],
                 "mentions": {"total": None, "items": [{"platform": "google", "model": "m", "question": "q", "ai_search_volume": 1, "sources": []}]}}
        data["dataforseo"] = base.dfs_fixture() | parts
        text = cli.digest(data)
        part = text[text.index("Ranking keywords: "):text.index("AI answer mentions")] + text[text.index("AI answer mentions"):].split("\n")[0]
        self.assertNotIn("None", part)
        self.assertIn("mentions of the domain (LLM Mentions): n/a total", part)
        self.assertIn("LLM Mentions: n/a.", self.texts(data)["xlsx"])

    def test_unreadable_site_has_no_llms_txt_note(self):
        site = LocalSite(self, lambda path: (403, {"content-type": "text/html"}, "denied")).crawl()
        self.assertNotIn("llms_txt_missing", {f["id"] for f in checks.run_checks(site)})

    def test_lab_savings_may_be_quoted_in_the_narrative(self):
        from jevseo.report import unverified_numbers

        run = {"url": "x", "strategy": "mobile", "scores": {}, "field_url": None, "field_origin": None, "lab": {}, "opportunities": [{"id": "i", "title": "Images", "savings": {"LCP": 1237}}]}
        self.assertEqual(unverified_numbers("Images could save 1237 ms, not 7771 ms.", audit_data(base.crawl_fixture(), {"runs": [run]})), ["7771"])


class SlashDetailTests(unittest.TestCase):
    crawl, path = TwoSpellingsTests.crawl, staticmethod(TwoSpellingsTests.path)

    def test_hreflang_self_reference_with_a_final_slash(self):
        def head(href):
            return f'<link rel="alternate" hreflang="en" href="{href}"><link rel="alternate" hreflang="de" href="/de/">'

        table = {"/": '<a href="/about/">a</a><a href="/other/">o</a>', "/about/": html("About us title", head=head("/about/")), "/other/": html("Other page title", head=head("/wrong/"))}
        found = self.crawl(table)[3]
        self.assertEqual([self.path(u) for u in found["hreflang_issues"]["urls"]], ["/other/"])

    def test_link_check_uses_the_address_as_written(self):
        site, _, status, _ = self.crawl({"/": '<a href="/deep/">d</a>', "/deep/": ""}, max_pages=1)
        self.assertIn("/deep/", site.hits)
        self.assertNotIn("/deep", site.hits)
        self.assertEqual(status["/deep/"], 200)

    def test_inlinks_through_a_redirect_reach_the_page(self):
        _, pages, _, _ = self.crawl({"/": '<a href="/old">o</a>', "/old": (301, {"location": "/about/"}, ""), "/about/": ""})
        self.assertEqual((pages["/about/"]["inlinks"], pages["/about/"]["inlink_anchors"]), (1, ["o"]))

    def test_sitemap_and_blocked_lists_use_the_real_address(self):
        site = LocalSite(self, lambda path: {
            "/robots.txt": (200, {"content-type": "text/plain"}, "User-agent: *\nDisallow: /private/\n"),
            "/sitemap.xml": (200, {"content-type": "application/xml"}, f"<urlset><url><loc>{site.url}about</loc></url></urlset>"),
            "/about": (301, {"location": "/about/"}, ""),
            "/about/": html("About us title"),
        }.get(path) or html("Home page title here", "word " * 200 + '<a href="/private/">p</a>'))
        out = site.crawl()
        self.assertEqual([self.path(u) for u in out["sitemaps"]["urls"]], ["/about/"])
        self.assertEqual([self.path(u) for u in out["blocked_by_robots"]], ["/private/"])

    def test_the_funnel_counts_indexable_pages_like_the_rules_do(self):
        from jevseo.report import view_model

        site = LocalSite(self, lambda path: (404, {}, "") if path == "/robots.txt" else html(f"Title of page {path}", "word " * 200 + '<a href="/about/">a</a>', f'<link rel="canonical" href="{path}">')).crawl()
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch("jevseo.report.charts.funnel") as funnel:
            view_model(audit_data(site), tmp)
        self.assertEqual(dict(funnel.call_args[0][1])["Indexable"], 2)


class NotCheckedTests(unittest.TestCase):
    """A check that could not be made is "not checked" with the reason, never "no issue"."""

    crawl, path = TwoSpellingsTests.crawl, staticmethod(TwoSpellingsTests.path)
    HOME_RULES = {"no_structured_data", "hsts_missing", "security_headers", "favicon_missing"}

    def states(self, out):
        """Every rule is in exactly one place: a finding, not checked, or passed."""
        found = checks.run_checks(out)
        hit, skipped, passed = {f["id"] for f in found} & set(checks.RULES), checks.not_checked(out, found), checks.passed_rules(found, out)
        self.assertEqual(len(hit) + len(skipped) + len(passed), len(set(hit) | set(skipped) | set(passed)), "a rule is in two places")
        self.assertEqual(hit | set(skipped) | set(passed), set(checks.RULES), "a rule is nowhere")
        return hit, skipped, passed

    def test_missing_page_check_that_ends_at_a_closed_address(self):
        site = LocalSite(self, lambda path: (200, {"content-type": "text/plain"}, "User-agent: *\nDisallow: /search\n") if path == "/robots.txt"
                         else html("Home page title here") if path == "/" else (302, {"location": "/search?q=x"}, "") if not path.startswith("/search") else html("Search page title"))
        out = site.crawl()
        _, skipped, passed = self.states(out)
        self.assertIn("closed by robots.txt", skipped["soft_404"])
        self.assertNotIn("soft_404", passed)
        self.assertNotIn("llms_txt_missing", passed, "the same redirect hides llms.txt")
        self.assertIn("closed by robots.txt", skipped["llms_txt_missing"])

    def test_missing_page_check_without_an_answer(self):
        out = base.crawl_fixture()
        out["probes"] |= {"not_found_status": None}
        self.assertIn("no answer", self.states(out)[1]["soft_404"])

    def test_https_check_that_stops_on_the_way(self):
        """http://x to http://www.x to https://x, with the homepage closed by robots.txt."""
        robots = "User-agent: *\nDisallow: /$\n"

        def request(session, method, url, **kw):
            r = requests.Response()
            r.url, r.status_code, r._content, r._content_consumed = url, 200, b"", True
            path = "/" + url.split("/", 3)[3]
            if url in ("http://shop.example/", "http://www.shop.example/"):
                r.status_code, r.headers["location"] = 301, "http://www.shop.example/" if "www" not in url else "https://shop.example/"
            elif path == "/robots.txt":
                r._content, r.headers["content-type"] = robots.encode(), "text/plain"
            elif path == "/":
                _, headers, body = html("Home page title here", "word " * 200)
                r._content = body.encode()
                r.headers.update(headers)
            else:
                r.status_code = 404
            return r

        with mock.patch.object(crawl.requests.Session, "request", request), mock.patch.object(crawl, "public_host", lambda host: True):
            out = crawl.crawl("https://shop.example/", render_mode="never", log=lambda *_: None)
        self.assertIsNone(out["probes"]["http_to_https"])
        hit, skipped, passed = self.states(out)
        self.assertNotIn("no_https", hit | set(passed))
        self.assertIn("closed by robots.txt", skipped["no_https"])

    def test_alternate_host_that_leads_to_a_closed_address(self):
        out = base.crawl_fixture()
        out["probes"] |= {"closed": ["alternate_host"], "host_variant": out["probes"]["host_variant"] | {"status": None, "redirects_to_canonical_host": False}}
        self.assertIn("closed by robots.txt", self.states(out)[1]["host_variant"])

    def probe_timeouts(self, *silent, unknown=()):
        """https://shop.example where some addresses never answer and some names do not exist."""

        def request(session, method, url, **kw):
            if any(url.startswith(start) for start in silent):
                raise requests.Timeout("no answer")
            r = requests.Response()
            r.url, r.status_code, r._content, r._content_consumed = url, 404, b"", True
            if url == "https://shop.example/":
                _, headers, body = html("Home page title here")
                r.status_code, r._content = 200, body.encode()
                r.headers.update(headers)
            elif url in ("http://shop.example/", "https://www.shop.example/"):
                r.status_code, r.headers["location"] = 301, "https://shop.example/"
            return r

        with mock.patch.object(crawl.requests.Session, "request", request), mock.patch.object(crawl, "public_host", lambda host: host not in unknown):
            out = crawl.crawl("https://shop.example/", render_mode="never", log=lambda *_: None)
        return out, *self.states(out)

    def test_https_check_without_an_answer(self):
        out, hit, skipped, passed = self.probe_timeouts("http://")
        self.assertIsNone(out["probes"]["http_to_https"])
        self.assertNotIn("no_https", hit | set(passed))
        self.assertIn("no answer", skipped["no_https"])
        self.assertIn("no answer", skipped["host_temporary_redirect"], "nobody saw how it redirects")
        self.assertIn("host_variant", passed)
        self.assertEqual(audit_data(out)["scores"]["caps"], [])
        self.assertIn("not checked", ReportNotesTests.texts(self, audit_data(out))["xlsx"].split("HTTP redirects to HTTPS")[1][:20])

    def test_alternate_host_without_an_answer(self):
        out, hit, skipped, passed = self.probe_timeouts("https://www.")
        self.assertNotIn("host_variant", hit | set(passed))
        self.assertIn("no answer", skipped["host_variant"])
        self.assertIn("no answer", skipped["host_temporary_redirect"])
        self.assertIn("no_https", passed)
        self.assertIn("www.shop.example -> not checked", ReportNotesTests.texts(self, audit_data(out))["xlsx"])

    def test_an_alternate_host_that_does_not_exist_serves_nothing(self):
        """Most sites have no second name. That is an answer, not a gap."""
        _, _, skipped, passed = self.probe_timeouts(unknown=("www.shop.example",))
        self.assertLessEqual({"host_variant", "host_temporary_redirect", "no_https"}, set(passed), skipped)

    def test_probes_that_answer_well_pass(self):
        _, _, skipped, passed = self.probe_timeouts()
        self.assertLessEqual({"host_variant", "host_temporary_redirect", "no_https"}, set(passed), skipped)

    def test_a_site_without_https_is_still_reported(self):
        out = base.crawl_fixture() | {"https": False}
        out["probes"] |= {"http_to_https": None}
        found = {f["id"]: f for f in checks.run_checks(out)}["no_https"]
        self.assertIn("HTTP redirects to HTTPS: not checked", found["evidence"])

    def test_rules_about_a_homepage_that_was_not_read(self):
        out = base.crawl_fixture()
        home = next(p for p in out["pages"] if p["url"] == out["final_url"])
        for key in [k for k in home if k not in ("url", "kind", "depth", "inlinks", "in_sitemap")]:
            del home[key]
        home["status"] = 403
        _, skipped, _ = self.states(out)
        for rule in self.HOME_RULES:
            self.assertIn("the homepage could not be read (HTTP 403)", skipped[rule], rule)

    def test_rules_that_need_a_sitemap_or_robots_rules(self):
        out = self.crawl({"/": ""})[0].crawl()
        _, skipped, _ = self.states(out)
        for rule in ("not_in_sitemap", "sitemap_bad_urls", "orphan_pages"):
            self.assertIn("no sitemap could be read", skipped[rule])
        for change in ({"status": 503, "present": False}, {"not_utf8": "wide", "present": True}):
            out = base.crawl_fixture()
            out["robots"] |= change | {"search_bots": {"Googlebot": True, "Bingbot": True}, "ai_bots": {"GPTBot": True}, "disallow_all": False}
            _, skipped, _ = self.states(out)
            for rule in ("robots_blocks_site", "ai_bots_blocked"):
                self.assertIn("robots.txt", skipped[rule])

    def test_links_and_canonicals_without_an_answer(self):
        out = self.crawl({"/": '<a href="/go">go</a><a href="/file.pdf">f</a>', "/go": (301, {"location": "/private/a"}, "")}, robots="User-agent: *\nDisallow: /private/\n")[0].crawl()
        self.assertIn("2 link targets", self.states(out)[1]["broken_internal_links"])
        out = self.crawl({"/": html("Home page title here", head='<link rel="canonical" href="https://other.example/x">')})[0].crawl()
        self.assertIn("1 canonical target", self.states(out)[1]["canonical_broken"])

    def test_empty_shells_are_not_checked_for_thin_content(self):
        out = base.crawl_fixture()
        for p in out["pages"]:
            p |= {"unrendered": True} if p.get("kind") == "page" else {}
        self.assertIn("JavaScript", self.states(out)[1]["thin_content"])

    def test_a_dead_spelling_keeps_the_error_rule_out_of_the_passed_list(self):
        site = self.crawl({"/": '<a href="/about/">a</a><a href="/about">b</a>', "/about/": ""})[0]
        found = checks.run_checks(out := site.crawl())
        self.assertNotIn("http_errors", checks.passed_rules(found, out))
        self.assertIn("other spelling", checks.not_checked(out, found)["http_errors"])

    def test_nothing_read_means_nothing_checked_on_pages(self):
        out = LocalSite(self, lambda path: (403, {"content-type": "text/html"}, "no")).crawl()
        hit, skipped, passed = self.states(out)
        self.assertEqual(passed, [])
        self.assertIn("title_missing", skipped)

    def test_every_format_says_so(self):
        out = base.crawl_fixture()
        out["probes"] |= {"not_found_status": None, "closed": ["missing_page"], "http_to_https": None, "llms_txt": None}
        data = audit_data(out)
        texts = ReportNotesTests.texts(self, data) | {"digest": cli.digest(data)}
        for name, text in texts.items():
            self.assertIn("Not checked", text, name)
            self.assertIn("Missing pages return HTTP 200 (soft 404)", text, name)
            self.assertIn("closed by robots.txt", text, name)
        for name in ("html", "xlsx", "md"):
            self.assertNotRegex(texts[name], r"(?i)HTTP redirects to HTTPS:? (no|None)\b", name)
        self.assertNotIn("soft_404", texts["digest"].split("## No issue detected")[1].split("\n")[1])


class NotReadTests(unittest.TestCase):
    """Every format lists the pages that were not read, and why."""

    crawl, path = TwoSpellingsTests.crawl, staticmethod(TwoSpellingsTests.path)
    TABLE = {"/": '<a href="/shop">s</a><a href="/private/b">b</a><a href="/wall">w</a><a href="/api">j</a><a href="/login">l</a><a href="/gone">g</a>',
             "/shop": (301, {"location": "/private/shop"}, ""), "/wall": (403, {"content-type": "text/html"}, "no"), "/api": (200, {"content-type": "application/json"}, "{}"),
             "/login": (302, {"location": ""}, "")}

    def data(self):
        other = LocalSite(self, lambda path: html("Login page title")).url.replace("localhost", "127.0.0.1")
        site = self.crawl(self.TABLE | {"/login": (302, {"location": other + "x"}, "")}, robots="User-agent: *\nDisallow: /private/\n")[0]
        return site, audit_data(site.crawl())

    def test_the_list(self):
        site, data = self.data()
        rows = {r["url"].replace(site.url, "/"): r["reason"] for r in checks.not_read(data["site"] | {"pages": data["pages"]})}
        self.assertEqual(rows["/private/shop"], "closed by robots.txt (reached through " + site.url + "shop)")
        self.assertEqual(rows["/private/b"], "closed by robots.txt")
        self.assertEqual(rows["/wall"], "HTTP 403")
        self.assertEqual(rows["/api"], "not an HTML page")
        self.assertIn("another site", rows["/login"])
        self.assertNotIn("/gone", rows, "a 404 was answered and is a finding")
        self.assertNotIn("/", rows)

    def test_every_format_shows_it(self):
        _, data = self.data()
        texts = ReportNotesTests.texts(self, data) | {"digest": cli.digest(data)}
        for name, text in texts.items():
            self.assertIn("Not read", text, name)
            for part in ("/private/shop", "/private/b", "/wall", "/api", "/login", "closed by robots.txt", "HTTP 403", "not an HTML page"):
                self.assertIn(part, text, f"{name}: {part}")

    def test_both_short_lists_share_one_page_of_the_pdf(self):
        """The pages as WeasyPrint lays them out. A long list may go on to the next page."""
        from weasyprint import HTML

        _, data = self.data()
        document = HTML(string=ReportNotesTests.texts(self, data)["html"]).render()
        pages = {}

        def walk(entries):
            for label, (page, *_), children, _ in entries:
                pages.setdefault(label, []).append(page)
                walk(children)

        walk(document.make_bookmark_tree())
        self.assertEqual(len(pages["What this audit did not see"]), 1)
        self.assertEqual(pages["Not checked, or only in part"], pages["What this audit did not see"])
        self.assertEqual(pages["Not read"], pages["What this audit did not see"])

    def test_the_passed_list_says_how_much_was_read(self):
        _, data = self.data()
        self.assertRegex(cli.digest(data), r"## No issue detected by rule \(on the 1 page that was read; 5 were not, see Not read\)")

    def test_long_lists_are_cut_in_text_and_complete_in_the_workbook(self):
        site = base.crawl_fixture()
        site["pages"] += [{"url": f"https://example.org/closed/{i:02d}", "status": None, "error": "blocked by robots.txt", "depth": 1} for i in range(45)]
        data = audit_data(site)
        texts = ReportNotesTests.texts(self, data) | {"digest": cli.digest(data)}
        self.assertIn("/closed/44", texts["xlsx"])
        for name in ("md", "html", "digest"):
            self.assertNotIn("/closed/44", texts[name])
            self.assertIn("and 15 more", texts[name], name)

    def test_addresses_beyond_the_page_cap_are_counted(self):
        site = self.crawl({"/": "".join(f'<a href="/p{i}">p</a>' for i in range(9)) + '<a href="/f.pdf">f</a>', **{f"/p{i}": "" for i in range(9)}})[0]
        out = site.crawl(max_pages=4)
        self.assertEqual(out["limits"]["not_opened"], 6)
        data = audit_data(out)
        for name, text in (ReportNotesTests.texts(self, data) | {"digest": cli.digest(data)}).items():
            self.assertIn("6 more addresses were found but not opened", text, name)

    def test_link_beyond_the_page_cap_into_a_closed_folder(self):
        out = self.crawl({"/": '<a href="/go">g</a>', "/go": (301, {"location": "/private/a"}, "")}, robots="User-agent: *\nDisallow: /private/\n", max_pages=1)[0].crawl(max_pages=1)
        self.assertEqual([(self.path(r["url"]), r["reason"]) for r in checks.not_read(out)], [("/go", "leads to an address closed by robots.txt")])
        self.assertEqual((out["limits"]["not_opened"], len(checks.not_read_lines(out))), (0, 1), "listed, so not counted a second time")

    def test_listed_and_counted_addresses_add_up(self):
        site = self.crawl({"/": '<a href="/go">g</a><a href="/next">n</a><a href="/last">l</a>', "/go": (301, {"location": "/private/a"}, ""), "/next": "", "/last": ""}, robots="User-agent: *\nDisallow: /private/\n")[0]
        for cap, listed, counted in ((1, 1, 2), (60, 1, 0)):
            with self.subTest(cap=cap):
                out = site.crawl(max_pages=cap)
                self.assertEqual((len(checks.not_read(out)), out["limits"]["not_opened"]), (listed, counted))

    def test_the_way_there_is_named_as_it_was_linked(self):
        site = self.crawl({"/": '<a href="/old/">g</a>', "/old/": (301, {"location": "/private/a"}, "")}, robots="User-agent: *\nDisallow: /private/\n")[0]
        self.assertIn(f"(reached through {site.url}old/)", checks.not_read(site.crawl())[0]["reason"])

    def test_these_counts_may_be_quoted(self):
        from jevseo.report import unverified_numbers

        out = base.crawl_fixture()
        out["pages"] += [{"url": f"https://example.org/closed/{i}", "status": None, "error": "blocked by robots.txt", "depth": 1} for i in range(73)]
        data = audit_data(out)
        self.assertEqual(unverified_numbers("73 pages were not read, 4321 were not opened", data), ["4321"])
        data["site"]["limits"] |= {"not_opened": 4321}
        self.assertEqual(unverified_numbers("73 pages were not read, 4321 were not opened", data), [])

    def test_a_site_read_in_full_has_no_such_list(self):
        data = audit_data(self.crawl({"/": '<a href="/a">a</a>', "/a": ""})[0].crawl())
        for name, text in (ReportNotesTests.texts(self, data) | {"digest": cli.digest(data)}).items():
            self.assertNotIn("Not read", text, name)


class HomepageNotHtmlTests(unittest.TestCase):
    """The homepage answers 200 with JSON, a PDF or plain text."""

    def run_command(self, home):
        site = LocalSite(self, lambda path: home if path == "/" else html("A page title here") if path == "/a" else (404, {"content-type": "text/plain"}, ""))
        site_map = lambda path: (200, {"content-type": "application/xml"}, f"<urlset><url><loc>{site.url}</loc></url><url><loc>{site.url}a</loc></url></urlset>")  # noqa: E731
        respond = site.respond
        site.respond = lambda path: site_map(path) if path == "/sitemap.xml" else respond(path)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            cli.main(["run", site.url, "--no-jev", "--no-psi", "--render", "never", "--out", tmp])
            return {p.name: p.read_text(encoding="utf-8") for p in Path(tmp).iterdir() if p.suffix in (".md", ".html", ".json")} | {p.name: "" for p in Path(tmp).iterdir() if p.suffix in (".pdf", ".xlsx")}

    def test_run_finishes_and_says_why(self):
        for ctype, body in (("application/json", "{}"), ("text/plain", "hello"), ("application/pdf", "%PDF-1.4")):
            with self.subTest(ctype):
                files = self.run_command((200, {"content-type": ctype}, body))
                self.assertLessEqual({"audit.json", "digest.md", "report.md", "report.html", "report.pdf", "report.xlsx"}, set(files))
                for name in ("digest.md", "report.md", "report.html"):
                    self.assertIn("the homepage could not be read (not an HTML page)", files[name], name)
                self.assertIn("HTML pages: 1.", files["digest.md"])


class UntestedDetailTests(unittest.TestCase):
    """Details that a second cross-check could break without any test failing."""

    crawl, path = TwoSpellingsTests.crawl, staticmethod(TwoSpellingsTests.path)
    audit, PERF = IncompleteScoreTests.audit, IncompleteScoreTests.PERF

    def test_unknown_bots_are_not_green_in_the_pdf(self):
        """The PDF draws this table only when the AI area has an action."""
        for change in ({"status": 503, "present": False}, {"not_utf8": "wide"}):
            with self.subTest(change):
                site = base.crawl_fixture()
                site["robots"] |= change
                data = audit_data(site)
                data["actions"].append(data["actions"][0] | {"category": "ai", "action_id": "JEV-099", "id": "jev_citable"})
                texts = ReportNotesTests.texts(self, data)
                self.assertIn('<span class="bot na"><b>?</b> Googlebot<', texts["html"])
                self.assertIn('<span class="bot na"><b>?</b> GPTBot<', texts["html"])
                self.assertNotRegex(texts["html"], r'class="bot (yes|no)"><b>.</b> \w+<small>(search|AI)')
                self.assertIn("| Googlebot | unknown |", texts["md"])
                self.assertIn("Googlebot unknown", cli.digest(data))

    def test_partial_stands_beside_the_letter_at_each_place(self):
        data = self.audit(200, 500, 1, 4, judged=False)
        s, texts = data["scores"], ReportNotesTests.texts(self, data)
        label = f"(grade {s['grade']}, partial)"
        self.assertIn(f"**Overall score: {s['overall']}/100 {label}**", texts["md"])
        self.assertIn(f"scores {s['overall']} out of 100 {label} across", texts["md"])
        self.assertRegex(texts["html"], rf'class="tile"><div class="v">{s["overall"]}<span class.*?grade {s["grade"]}, partial')
        self.assertIn(f"({s['grade']}, partial)", cli.score_text(s))

    def test_410_and_closed_pages_do_not_take_the_grade_away(self):
        s = self.audit(200, 410, 4, 1)["scores"]
        self.assertEqual((s["partial"], s["grade"] in "ABCDF"), ([], True))
        table = {"/": '<a href="/a">a</a>' + "".join(f'<a href="/p/{i}">p</a>' for i in range(5)), "/a": ""}
        out = self.crawl(table, robots="User-agent: *\nDisallow: /p/\n")[0].crawl()
        self.assertEqual(checks.unread_pages(out), ([], False), "five closed pages of seven were not tried")

    def test_numbers_from_the_partial_reasons_may_be_quoted(self):
        from jevseo.report import unverified_numbers

        data = audit_data(base.crawl_fixture())
        self.assertEqual(unverified_numbers("4321 of 8765 pages could not be read", data), ["4321", "8765"])
        data["scores"]["partial"] = ["4321 of 8765 pages could not be read"]
        self.assertEqual(unverified_numbers("4321 of 8765 pages could not be read", data), [])

    def test_sitemap_behind_a_closed_address(self):
        site = LocalSite(self, lambda path: (200, {"content-type": "text/plain"}, "User-agent: *\nDisallow: /files/\n") if path == "/robots.txt" else (301, {"location": "/files/s.xml"}, "") if path == "/sitemap.xml" else html("Home page title here"))
        out = site.crawl()
        self.assertEqual([f["error"] for f in out["sitemaps"]["files"]], ["blocked by robots.txt"])

    def test_outbound_link_that_comes_back_into_a_closed_folder(self):
        site = LocalSite(self, lambda path: (200, {"content-type": "text/plain"}, "User-agent: *\nDisallow: /private/\n") if path == "/robots.txt" else html("Home page title here", f'<a href="{other.url.replace("localhost", "127.0.0.1")}z">z</a>'))
        other = LocalSite(self, lambda path: (301, {"location": site.url + "private/a"}, ""))
        out = site.crawl()
        self.assertEqual(list(out["external_status"].values()), ["blocked"])
        self.assertNotIn("broken_external_links", {f["id"] for f in checks.run_checks(out)})
        self.assertIn("1 of 1 outbound", checks.not_checked(out)["broken_external_links"])

    def test_working_spelling_beyond_the_page_cap(self):
        _, _, status, found = self.crawl({"/": '<a href="/about">a</a><a href="/about/">b</a>', "/about/": ""}, max_pages=1)
        self.assertEqual((status["/about"], status["/about/"]), (404, 200))
        self.assertEqual([self.path(u) for u in found["broken_internal_links"]["detail"]["targets"]], ["/about"])

    def test_every_failed_page_is_tried_in_its_other_spelling(self):
        """During the crawl. The limit of 100 below is about the link check that follows."""
        links = "".join(f'<a href="/p{i}">a</a><a href="/p{i}/">b</a>' for i in range(110))
        site, pages, status, _ = self.crawl({"/": links, **{f"/p{i}/": "" for i in range(110)}}, max_pages=150)
        self.assertEqual({pages.get(f"/p{i}/", {}).get("status") for i in range(110)}, {200})
        self.assertEqual({status[f"/p{i}"] for i in range(110)}, {404})
        self.assertEqual(sorted(site.gets.count(f"/p{i}/") for i in range(110)), [1] * 110)

    def test_the_link_check_requests_at_most_100_other_spellings(self):
        table = {f"/p{i}{end}": "" for i in range(110) for end in ("", "/")}
        site = self.crawl({"/": "".join(f'<a href="{path}">p</a>' for path in table)} | table, max_pages=1)[0]
        self.assertEqual(len([h for h in site.hits if h.startswith("/p")]), 210)

    def test_page_found_under_its_second_spelling_is_rendered(self):
        shell = (200, {"content-type": "text/html"}, "<html><head><title>Shell page title</title></head><body>" + "<script></script>" * 3 + "</body></html>")
        play = FakePlaywright(lambda url: html("Rendered page title")[2])
        with mock.patch.dict(sys.modules, play.modules()):
            _, pages, _, _ = self.crawl({"/": '<a href="/about">a</a><a href="/about/">b</a>', "/about/": shell}, render_mode="auto")
        self.assertTrue(pages["/about/"]["rendered"])

    def test_no_second_spelling_is_read_after_the_time_budget(self):
        """The time budget ends the crawl. The link check that follows still asks for the status."""
        late = []

        class Clock:
            monotonic = staticmethod(lambda: time.monotonic() + (10_000 if late else 0))
            sleep = staticmethod(lambda s: None)

            def __getattr__(self, name):
                return getattr(time, name)

        def respond(path):
            if path == "/about":
                late.append(path)
            return html("Home page title here", '<a href="/about">a</a><a href="/about/">b</a>') if path == "/" else html("About page title") if path == "/about/" else (404, {}, "")

        site = LocalSite(self, respond)
        with mock.patch.object(crawl, "time", Clock()):
            out = site.crawl()
        self.assertTrue(out["limits"]["hit_time_budget"])
        self.assertEqual((site.gets.count("/about/"), site.hits.count("/about/")), (0, 1))
        self.assertNotIn("/about/", {self.path(p["url"]) for p in out["pages"]})

    def test_second_spelling_that_fails_too_is_read_once(self):
        site, _, status, _ = self.crawl({"/": '<a href="/about">a</a><a href="/about/">b</a><a href="/x">x</a>', "/about/": (500, {"content-type": "text/html"}, "x"), "/x": '<a href="/y">y</a>', "/y": '<a href="/z">z</a>', "/z": ""})
        self.assertEqual((site.gets.count("/about"), site.gets.count("/about/")), (1, 1))
        self.assertEqual((status["/about"], status["/about/"]), (404, 500))

    def test_the_local_business_names_are_spelled_as_on_schema_org(self):
        import hashlib

        names = " ".join(sorted(score.LOCAL_BUSINESS_TYPES))
        self.assertEqual(hashlib.sha256(names.encode()).hexdigest()[:16], "68936285edfcf720", "compare the list with schema.org/LocalBusiness, then update this value")

    def test_utf16_with_few_zero_bytes(self):
        from jevseo.robots import not_utf8

        text = "# " + "\u043f\u0440\u0438\u0432\u0435\u0442" * 60 + "\nUser-agent: *\nDisallow: /\n"
        for mark, codec in ((b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
            content = mark + text.encode(codec)
            self.assertLess(content.count(b"\0"), len(content) / 4)
            self.assertEqual(not_utf8(content), "wide")


if __name__ == "__main__":
    unittest.main()
