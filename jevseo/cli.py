"""jevseo command line.

  audit  <url>        crawl, check, measure, judge, score -> audit.json + digest.md
  render <dir>        audit.json (+ narrative.json) -> report.pdf, report.xlsx, report.md
  run    <url>        audit then render in one step
  rescore <dir>       rebuild findings and scores from a saved audit (no network, no spend)
  doctor              check dependencies and credentials without printing secrets
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from jevseo import VERSION

PAID = "dataforseo.json"  # paid DataForSEO data of a run whose audit.json is not written yet

STAGES = ["Crawl", "Rule checks", "DataForSEO", "Jev judgments", "PageSpeed", "Scoring", "Render"]
T0 = time.monotonic()


def log(msg: str) -> None:
    """Progress line with elapsed time, flushed immediately so callers see it live."""
    e = int(time.monotonic() - T0)
    print(f"[jevseo {e // 60:02d}:{e % 60:02d}] {msg}", file=sys.stderr, flush=True)


def stage(n: int, detail: str = "") -> None:
    log(f"== {n}/{len(STAGES)} {STAGES[n - 1]}" + (f": {detail}" if detail else ""))


def default_out(url: str) -> Path:
    host = urlparse(url if "://" in url else "https://" + url).netloc.lower().removeprefix("www.")
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
    return Path.cwd() / "jev-seo-reports" / f"{re.sub(r'[^a-z0-9.-]', '-', host)}-{stamp}"


def write_atomic(path: Path, text: str) -> None:
    """All or nothing: the file appears under its name only when it is complete."""
    trial = path.with_name(path.name + ".tmp")
    try:
        with open(trial, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(trial, path)
    except BaseException:
        trial.unlink(missing_ok=True)
        raise


def save_paid(args, out: Path, domain: str, data: dict, answers: list | None = None) -> None:
    """Keep the DataForSEO data in the output folder until audit.json holds it. The parts --reuse-dfs reads are the same as in audit.json.
    `answers` are the raw answers so far, given while the collection is still running."""
    path = out.absolute() / PAID
    record = {
        "schema_version": "1.0",
        "tool": {"name": "jev-seo", "version": VERSION},
        "run": {"finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
        "site": {"domain": domain},
        "partial": answers is not None,
        "dataforseo": data,
    } | ({} if answers is None else {"answers": answers})
    try:
        write_atomic(path, json.dumps(record, indent=1, default=str))
    except OSError as err:
        log(f"WARNING the paid DataForSEO data could not be saved in {path}: {type(err).__name__}: {err.strerror or err}")
        return
    if answers is None:
        args.kept = f"The DataForSEO data is paid for and saved in {path}. To go on without paying for it again:", again_from(path.parent)
    else:
        args.kept = f"The DataForSEO data that is paid for so far ({len(answers)} answers) is saved in {path}. To go on and pay only for the missing part:", again_from(path.parent)


def earlier_data(args) -> dict:
    """What --reuse-dfs points to: the saved data of a run that died, or else a finished audit. Read and checked before the crawl."""
    from jevseo.dfs import DataForSEO, check_saved

    folder = Path(args.reuse_dfs)
    path = folder / PAID if (folder / PAID).exists() else folder / "audit.json"
    stop = "Nothing was crawled or paid."
    try:
        prev = json.loads(path.read_text(encoding="utf-8"))
        for part, field in (("site", "domain"), ("run", "finished_at")):
            if not isinstance(prev[part][field], str):
                raise ValueError(f"{part}.{field} is damaged")
        check_saved(prev)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        raise SystemExit(f"--reuse-dfs: cannot use {path}: {type(err).__name__}: {err}\n{stop}") from None
    if not prev.get("partial"):
        return prev
    market = (prev["dataforseo"]["location_code"], prev["dataforseo"]["language_code"])
    if market != (args.location_code, args.language):
        raise SystemExit(f"--reuse-dfs: {path} is partial and was collected for location {market[0]}, language {market[1]}. Use --location-code {market[0]} --language {market[1]} to complete it.\n{stop}")
    if not DataForSEO(0).available:
        raise SystemExit(f"--reuse-dfs: {path} is partial, and the missing part needs DATAFORSEO_USERNAME and DATAFORSEO_PASSWORD.\n{stop}")
    return prev


def command_line(words: list[str]) -> str:
    """A jevseo command as it can be pasted into a shell."""
    from jevseo.env import REPO

    launcher = REPO / "bin" / "jevseo"
    words = ([str(launcher)] if launcher.exists() and os.name != "nt" else [sys.executable, "-m", "jevseo"]) + words
    return subprocess.list2cmdline(words) if os.name == "nt" else shlex.join(words)


def command_again(words: list[str], folder: Path) -> str:
    """The command that was typed, with --reuse-dfs pointing to this folder."""
    kept, skip = [], False
    for word in words:
        name = word.split("=", 1)[0]
        is_reuse = len(name) > 4 and "--reuse-dfs".startswith(name)  # argparse takes short forms from --reu on
        if not skip and not is_reuse:
            kept.append(word)
        skip = is_reuse and "=" not in word
    return command_line(kept + ["--reuse-dfs", str(folder)])


def again_from(folder: Path):
    return lambda words: command_again(words, folder)


def audit(args) -> Path:
    from jevseo import checks, crawl, dfs as dfs_mod, jev, psi, score

    problem = report_problem(FORMATS) if args.func is audit else None  # run has checked its own formats and stops
    if problem:
        log(f"WARNING {problem} The audit goes on, because its data is kept and can be rendered later without a new crawl or cost.")
    earlier = earlier_data(args) if args.full and args.reuse_dfs is not None else None  # before output_problem, which creates the folder
    out = Path(args.out) if args.out else default_out(args.url)
    problem = output_problem(out, [] if args.func is audit else args.formats.split(","), args.full)
    if problem:
        raise SystemExit(f"{problem}\nNothing was crawled or paid.")
    if args.full and (out / PAID).exists() and not (earlier and (Path(args.reuse_dfs) / PAID).resolve() == (out / PAID).resolve()):
        raise SystemExit(f"{out / PAID} holds paid DataForSEO data that no finished audit has used yet. Add --reuse-dfs {shlex.quote(str(out))} to use it, or move the file away to pay for new data.\nNothing was crawled or paid.")
    started = datetime.now(timezone.utc)
    timings = {}

    log(f"Auditing {args.url}: up to {args.max_pages} pages{', full mode with DataForSEO' if args.full else ''}. Typical run {'2 to 5' if args.full else '1 to 4'} minutes; progress follows.")
    stage(1, "robots.txt, sitemaps, then pages")
    t = time.monotonic()
    site = crawl.crawl(args.url, max_pages=args.max_pages, max_depth=args.max_depth, render_mode=args.render, time_budget=args.time_budget, log=log)
    timings["crawl"] = round(time.monotonic() - t, 1)

    stage(2)
    t = time.monotonic()
    findings = checks.run_checks(site)
    timings["checks"] = round(time.monotonic() - t, 1)
    log(f"{len(findings)} rule findings from {len(checks.RULES)} rules")

    pages = [p for p in checks.html_pages(site) if checks.indexable(p) or p["url"] == site["final_url"]]
    pages.sort(key=lambda p: (p.get("depth", 99), -p.get("inlinks", 0)))

    dfs = None
    stage(3, f"location {args.location_code}, language {args.language}, budget ${args.dfs_budget:.2f}" if args.full else "skipped (add --full for rankings, keywords and backlinks)")
    t = time.monotonic()
    if earlier and earlier["site"]["domain"] != site["domain"]:  # known only now, because the homepage may redirect to another domain
        raise SystemExit(f"--reuse-dfs: {args.reuse_dfs} holds no DataForSEO data for {site['domain']}")
    if earlier and not earlier.get("partial"):
        dfs = earlier["dataforseo"] | {"reused_from": earlier["run"]["finished_at"]}
        log(f"reusing DataForSEO data collected {earlier['run']['finished_at']} (no new spend)")
    elif args.full:
        if earlier:
            log(f"The saved DataForSEO data is partial: {len(earlier['answers'])} paid answers are reused and only the missing requests are paid. The cap of ${args.dfs_budget:.2f} covers both.")
        home = next((p for p in pages if p["url"] == site["final_url"]), {})
        market = {"available": True, "location_code": args.location_code, "language_code": args.language}
        dfs = dfs_mod.collect(site["domain"], home, args.location_code, args.language, args.dfs_budget, log=log, earlier=earlier,
                              save=lambda ledger, answers: save_paid(args, out, site["domain"], market | {"ledger": ledger}, answers))
        if dfs.get("available"):
            save_paid(args, out, site["domain"], dfs)
    timings["dataforseo"] = round(time.monotonic() - t, 1)

    stage(4, "skipped (--no-jev)" if args.no_jev else f"{min(len(pages), args.jev_pages)} pages, budget ${args.jev_budget:.2f}")
    t = time.monotonic()
    if args.no_jev:
        judged = {"available": False, "skipped": "disabled with --no-jev", "site": None, "pages": {}, "pairs": [], "ledger": {}, "questions": {}}
    else:
        judged = jev.judge(site, pages[: args.jev_pages], args.jev_budget, log=log, dfs=dfs)
    timings["jev"] = round(time.monotonic() - t, 1)
    findings += score.jev_findings(site, judged) + score.dfs_findings(site, judged, dfs)

    stage(5, "skipped (--no-psi)" if args.no_psi else f"{args.psi_pages} pages x mobile and desktop, about 30 to 60 seconds")
    t = time.monotonic()
    perf = None
    if not args.no_psi:
        ranked = sorted(pages[1:], key=lambda p: -(score.importance_of(p["url"], judged) or 0))
        perf = psi.run([site["final_url"]] + [p["url"] for p in ranked[: args.psi_pages - 1]], log=log)
        findings += perf_findings(perf)
    timings["pagespeed"] = round(time.monotonic() - t, 1)

    stage(6)
    scores = score.score(site, findings, judged, perf, dfs)
    acts = score.actions(findings, judged, len(checks.html_pages(site)))
    data = {
        "schema_version": "1.0",
        "tool": {"name": "jev-seo", "version": VERSION},
        "run": {
            "started_at": started.isoformat(timespec="seconds"),
            "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "timings_s": timings,
            "options": {k: v for k, v in vars(args).items() if k not in ("func", "out", "kept")},
        },
        "site": {k: v for k, v in site.items() if k != "pages"},
        "pages": site["pages"],
        "findings": findings,
        "passed_rules": checks.passed_rules(findings, site),
        "jev": judged,
        "performance": perf,
        "dataforseo": dfs,
        "scores": scores,
        "actions": acts,
    }
    (out / "audit.json").write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
    done = out.absolute() / "audit.json"
    if args.func is run:  # only the reports are missing, and they need nothing but this file
        words = ["render", str(done.parent), "--formats", args.formats]
        args.kept = f"The audit is finished and saved in {done}. To make the reports from it without a new crawl or any cost:", lambda _: command_line(words)
    elif getattr(args, "kept", None):  # a caller other than main() may not have set it
        args.kept = f"The audit with the paid DataForSEO data is saved in {done}. To run again without paying for that data:", again_from(done.parent)
    if dfs and dfs.get("available"):  # audit.json is the complete record now, a second copy could only become outdated
        (out / PAID).unlink(missing_ok=True)
    (out / "digest.md").write_text(digest(data), encoding="utf-8")
    log(f"audit written: {out / 'audit.json'}")
    log(f"{score_text(scores)}, {len(acts)} actions, Jev ${judged.get('ledger', {}).get('cost_usd', 0):.4f}" + (f", DataForSEO ${dfs['ledger']['cost_usd']:.4f}" if dfs else ""))
    return out


def score_text(s: dict) -> str:
    if s["overall"] is None:
        return f"no score: {s['unread']}"
    from jevseo.score import grade_text

    return f"score {s['overall']} ({grade_text(s)})"


def perf_findings(perf: dict | None) -> list[dict]:
    """Findings from PageSpeed results: real-user Core Web Vitals and the Lighthouse lab score."""
    from jevseo import checks

    findings: list[dict] = []
    if not perf:
        return findings
    for run in perf["runs"]:
        field = (run.get("field_url") or run.get("field_origin") or {})
        poor = [m for m, v in field.get("metrics", {}).items() if m in ("LCP", "INP", "CLS") and v["rating"] != "good"]
        if run["strategy"] == "mobile" and poor and not any(f["id"] == "cwv_field" for f in findings):
            findings.append({
                "id": "cwv_field", "origin": "rule", "category": "performance",
                "severity": "high" if any(field["metrics"][m]["rating"] == "poor" for m in poor) else "medium",
                "title": "Core Web Vitals not in the good range for real mobile users",
                "fix": "Work through the PageSpeed opportunities for " + ", ".join(poor) + ", starting with the largest savings.",
                "source": checks.SRC["cwv"], "effort": 3, "heuristic": False, "urls": [run["url"]], "count": 1,
                "evidence": "; ".join(f"{m} p75 {field['metrics'][m]['p75']}{field['metrics'][m]['unit']} ({field['metrics'][m]['rating']})" for m in poor) + (" (origin-level field data)" if not run.get("field_url") else ""),
                "detail": {},
            })
        lab = run.get("scores", {}).get("performance")
        if run["strategy"] == "mobile" and lab is not None and lab < 50 and not any(f["id"] == "lab_performance" for f in findings):
            findings.append({
                "id": "lab_performance", "origin": "rule", "category": "performance", "severity": "medium",
                "title": "Low Lighthouse mobile performance score", "fix": "Reduce render-blocking resources, image weight and JavaScript; see the PageSpeed opportunities.",
                "source": checks.SRC["cwv"], "effort": 3, "heuristic": False, "urls": [run["url"]], "count": 1,
                "evidence": f"Lighthouse mobile performance {lab}/100 (one synthetic load)", "detail": {},
            })
    return findings


def digest(d: dict) -> str:
    """Compact, evidence-only brief for the lead agent writing the narrative."""
    from jevseo import checks
    from jevseo.psi import savings_text
    from jevseo.score import grade_text

    s, j = d["scores"], d["jev"]
    pages = checks.html_pages(d)
    lines = [
        f"# Digest: {d['site']['domain']}",
        f"Audited {d['run']['finished_at']}. Pages fetched: {len(d['pages'])}; HTML pages: {len(pages)}.",
        (f"NO SCORE: {s['unread']}. Say so first in the narrative and call no area good: nothing was assessed. " if s["overall"] is None else f"Overall {s['overall']} ({grade_text(s)}). ") + ", ".join(f"{s['category_names'][c]} {v if v is not None else 'n/a'}" for c, v in s["categories"].items()),
        f"Caps: {'; '.join(s['caps']) or 'none'}. Completeness: {s['completeness']}",
        f"PARTIAL AUDIT: {'; '.join(s['partial'])}. Say so in the narrative." if s.get("partial") else "Full assessment: Jev and PageSpeed both available.",
    ]
    note = checks.unrendered_note(d["site"].get("render") or {})
    if note:
        lines.append(f"RENDERING: {note}. Say so in the narrative.")
    if j.get("site"):
        site = j["site"]
        lines.append("Jev site view (copy these numbers exactly):")
        for key, a in site.items():
            conf = f", confidence {a['confidence']:.2f}" if "confidence" in a else ""
            val = a["value"] if isinstance(a["value"], str) else f"{a['value']:.2f}"
            lines.append(f"- {key}: {val}{conf}, band {a['band']}")
    home = next((p for p in pages if p["url"] == d["site"]["final_url"]), None)
    if home:
        lines.append(f"Homepage: title={home.get('title')!r}; h1={home.get('h1')[:2]!r}; meta={home.get('meta_description')!r}")
    lines.append("\n## Actions (id, priority, impact, effort, count, title, evidence, review flags)")
    for a in d["actions"]:
        lines.append(f"- {a['action_id']} {a['priority']} impact {a['impact']} effort {a['effort']} [{a['origin']}/{a['category']}/{a['severity']}] {a['title']} x{a['count']}: {a['evidence']}" + (f" (needs review: {a['needs_review']})" if a["needs_review"] else ""))
        site_host = urlparse(d["site"]["final_url"]).netloc
        rel = lambda u: (urlparse(u).path or "/") if urlparse(u).netloc == site_host else urlparse(u).netloc + (urlparse(u).path or "/")  # noqa: E731
        lines.append("  URLs: " + ", ".join(rel(u) for u in a["urls"][:8]) + (f" +{a['count'] - 8} more" if a["count"] > 8 else ""))
    robots = d["site"]["robots"]
    access = checks.robots_access(robots)
    lines.append(f"\nRobots: robots.txt {checks.robots_state(robots)}; search bots: {', '.join(f'{b} {access[b]}' for b in robots['search_bots'])}; "
                 f"AI bots checked ({len(robots['ai_bots'])}): {', '.join(f'{b} {access[b]}' for b in robots['ai_bots'])}")
    notes = checks.good_to_know(d["findings"])
    if notes:
        lines.append("\n## Good to know (no action, no deduction)")
        lines += [f"- {f['title']}: {f['evidence']}. {f['fix']}" for f in notes]
    skipped = checks.not_checked_lines(d["site"] | {"pages": d["pages"]}, d["findings"])
    if skipped:
        lines.append("\n## Not checked, or only in part (never call these fine)")
        lines += [f"- {titles}: {reason}" for titles, reason in skipped]
    site_pages = d["site"] | {"pages": d["pages"]}
    unread, n = checks.not_read(site_pages), len(checks.html_pages(site_pages))
    note = checks.not_read_lines(site_pages)
    if note:
        lines.append("\n## Not read (nothing here was checked, so earlier findings on these pages may be missing)")
        lines += [f"- {line}" for line in note]
    lines.append("\n## No issue detected by rule" + (f" (on the {n} page{'s that were' if n != 1 else ' that was'} read; {len(unread)} {'were' if len(unread) != 1 else 'was'} not, see Not read)" if unread else ""))
    lines.append(", ".join(d["passed_rules"]))
    perf = d.get("performance") or {}
    for r in perf.get("runs", []):
        if "error" in r:
            lines.append(f"- PSI {r['strategy']} {r['url']}: {r['error']}")
        else:
            f = r.get("field_url") or r.get("field_origin") or {}
            level = "URL-level" if r.get("field_url") else "origin-level" if r.get("field_origin") else "no field data"
            metrics = "; ".join(f"{m} {v['p75']}{v['unit']} {v['rating']}" for m, v in f.get("metrics", {}).items()) or "none"
            lines.append(f"- PSI {r['strategy']} {r['url']}: scores {r['scores']}; field ({level}) {metrics}")
            if r["strategy"] == "mobile" and r.get("opportunities"):
                lines.append("  Largest estimated lab savings: " + "; ".join(f"{o['title']} ({savings_text(o)})" for o in r["opportunities"][:5]))
    x = d.get("dataforseo")
    if x and x.get("available"):
        ov = x.get("overview") or {}
        kj = j.get("keywords") or {}
        rel = lambda kw: f"{kj[kw]['relevance']['value']:.2f}" if kj.get(kw) else "n/a"  # noqa: E731
        lines.append(f"\n## DataForSEO (location {x['location_code']}, language {x['language_code']}; DataForSEO estimates, not measured traffic)")
        na = lambda v: "n/a" if v is None else v  # noqa: E731
        low = [ov[k] for k in ("pos_21_30", "pos_31_40", "pos_41_50", "pos_51_60", "pos_61_70", "pos_71_80", "pos_81_90", "pos_91_100") if ov.get(k) is not None]
        lines.append(f"Ranking keywords: {na(ov.get('count'))}; estimated monthly organic traffic (ETV): {round(ov['etv']) if ov.get('etv') is not None else 'n/a'}; positions: 1: {na(ov.get('pos_1'))}, 2-3: {na(ov.get('pos_2_3'))}, 4-10: {na(ov.get('pos_4_10'))}, 11-20: {na(ov.get('pos_11_20'))}, 21-100: {sum(low) if low else 'n/a'}")
        for k in (x.get("ranked") or [])[:15]:
            lines.append(f"- ranks: {k['keyword']} | position {na(k.get('position'))} | {na(k.get('volume'))}/mo | {urlparse(k.get('url') or '').path or '/'} | Jev relevance {rel(k['keyword'])}")
        bl = x.get("backlinks") or {}
        lines.append(f"Backlinks: {na(bl.get('backlinks'))} from {na(bl.get('referring_domains'))} referring domains; broken backlinks {na(bl.get('broken_backlinks'))}; DataForSEO rank {na(bl.get('rank'))}")
        lines.append("Referring domains, site and search competitors: " + ", ".join(f"{r['domain']} {r['referring_domains']}" for r in x.get("referring_domains") or []))
        lines.append("Search competitors (platforms excluded): " + ", ".join(f"{c['domain']} ({c['shared_keywords']} shared)" for c in x.get("competitors") or []))
        for sp in x.get("serps") or []:
            lines.append(f"- SERP {sp['keyword']}: own position {sp['own_position']}; AI Overview {'yes' if sp['ai_overview'] else 'no'}{' (cites site)' if sp['ai_overview_cites_site'] else ''}; top 3: {', '.join(t['domain'] for t in sp['top'][:3])}")
        m = x.get("mentions") or {}
        lines.append(f"AI answer mentions of the domain (LLM Mentions): {na(m.get('total'))} total")
        lines.append(f"DataForSEO ledger: {x['ledger']['requests']} requests, ${x['ledger']['cost_usd']:.4f}, failed {x['ledger']['failed']}, skipped {x['ledger']['skipped_budget']}")
    if j.get("not_judged"):
        lines.append(f"\nNot judged by Jev (failed or budget cap): {len(j['not_judged'])} pages. Their absence of Jev findings is not a pass.")
    if j.get("ledger"):
        lines.append(f"\nJev ledger: {j['ledger']}")
    return "\n".join(lines) + "\n"


def rescore(args) -> None:
    """Rebuild findings, scores, actions and digest from a saved audit, without network or spend."""
    from jevseo import checks, score

    folder = Path(args.dir)
    d = json.loads((folder / "audit.json").read_text(encoding="utf-8"))
    site = dict(d["site"], pages=d["pages"])
    findings = checks.run_checks(site) + score.jev_findings(site, d["jev"]) + score.dfs_findings(site, d["jev"], d.get("dataforseo")) + perf_findings(d.get("performance"))
    d["findings"] = findings
    d["passed_rules"] = checks.passed_rules(findings, site)
    d["scores"] = score.score(site, findings, d["jev"], d.get("performance"), d.get("dataforseo"))
    d["actions"] = score.actions(findings, d["jev"], len(checks.html_pages(site)))
    d["run"]["rescored_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    (folder / "audit.json").write_text(json.dumps(d, indent=1, default=str), encoding="utf-8")
    (folder / "digest.md").write_text(digest(d), encoding="utf-8")
    log(f"rescored: {score_text(d['scores'])}, {len(d['actions'])} actions. Action IDs may have changed; re-check narrative.json.")


def render(args) -> None:
    from jevseo.report import build

    stage(7, args.formats)
    build(Path(args.dir), formats=args.formats.split(","), log=log)


FORMATS = ["pdf", "xlsx", "md"]


def output_problem(out: Path, formats: list[str], full: bool = False) -> str | None:
    """Why the results cannot be written to this folder. Asked before the crawl and before anything is paid.
    Creates the folder. Files of an earlier run are opened for writing and stay as they are, and the trial file has no name or is removed at once."""
    names = ["audit.json", "digest.md"] + ([PAID, PAID + ".tmp"] if full else [])
    if formats:
        names += [f"report.{f}" for f in formats] + (["report.html"] if "pdf" in formats else [])
    path = out
    try:
        out.mkdir(parents=True, exist_ok=True)
        folders = [out]
        charts = out / "charts"
        if formats and (charts.exists() or charts.is_symlink()):
            folders.append(charts)
            names += [f"charts/{old.name}" for old in charts.glob("*.png")]
        for path in [out / name for name in names]:
            real = path.resolve()  # a link may lead to another folder
            if real.is_dir():
                return f"Cannot write {path}: a folder has that name. Move it away or choose another folder with --out."
            if real.exists():
                os.close(os.open(real, os.O_WRONLY))
            elif real.parent not in folders:
                folders.append(real.parent)
        for path in folders:
            with tempfile.TemporaryFile(dir=path) as trial:
                trial.write(b"test")
    except (OSError, RuntimeError) as err:  # RuntimeError: a link that leads to itself, before Python 3.13
        return f"Cannot write {path}: {type(err).__name__}: {getattr(err, 'strerror', None) or err}. Choose another folder with --out."
    return None


def report_problem(formats: list[str]) -> str | None:
    """Why these reports cannot be made here. Asked before the crawl and before anything is paid.
    It makes a small one of each part with the same code and files as the report (a chart, a workbook with that chart,
    a page with the real style sheet), because a package can be installed and still fail when it writes."""
    unknown = [f for f in formats if f not in FORMATS]
    if unknown:
        return f"Unknown format {', '.join(repr(f) for f in unknown)}. Use a comma-separated list of {', '.join(FORMATS)}, without spaces."
    need = "temporary files"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            need = "the charts (matplotlib)"
            import matplotlib  # noqa: F401
            from jevseo.report import charts

            cs = charts.ChartSet(Path(tmp))
            charts.gauge(cs, 50, "test")
            if "md" in formats:
                need = "the Markdown report"
                import jevseo.report.md  # noqa: F401
            if "xlsx" in formats:
                need = "the workbook (openpyxl)"
                from openpyxl import Workbook
                from openpyxl.drawing.image import Image
                import jevseo.report.xlsx  # noqa: F401

                wb = Workbook()
                wb.active.add_image(Image(str(cs.png["gauge"])), "A1")
                wb.save(Path(tmp) / "test.xlsx")
            if "pdf" in formats:
                need = "the report template (jinja2)"
                from jevseo.report.pdf import stylesheet, template

                template()
                need = "the report design (jevseo/templates/report.css)"
                css = stylesheet()
                need = "the PDF (WeasyPrint)"
                from weasyprint import HTML

                HTML(string=f"<style>{css}</style><p>test</p>{cs.svg['gauge']}").write_pdf()
    except Exception as err:  # noqa: BLE001  whatever stops it here would stop the report after the money is spent
        reason = f"{type(err).__name__}: {(str(err).splitlines() or [''])[0][:200]}"
        if "PDF" in need:
            fix = "Install the Pango system library (see the README) or leave the PDF out with --formats xlsx,md."
        elif "report.css" in need:
            fix = "This copy of jev-seo is incomplete. Get the file again, or leave the PDF out with --formats xlsx,md."
        elif need == "temporary files":
            fix = "Set TMPDIR to a folder that can be written to."
        else:
            fix = install_hint([need])
        return f"This machine cannot make {need}: {reason}.\n{fix}"
    return None


def run(args) -> None:
    problem = report_problem(args.formats.split(","))
    if problem:
        raise SystemExit(f"{problem}\nNothing was crawled or paid.")
    args.out = audit(args)
    args.dir = str(args.out)
    render(args)


REQUIRED = ["requests", "bs4", "lxml", "matplotlib", "jinja2", "weasyprint", "openpyxl"]


def install_hint(missing: list[str]) -> str:
    """One command that fixes missing packages for the Python that is running, or creates the .venv bin/jevseo looks for."""
    from jevseo.env import REPO

    python = f'"{sys.executable}"'
    steps = f'{python} -m pip install -r "{REPO / "requirements.txt"}"'
    if sys.prefix == sys.base_prefix:
        inner = REPO / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        steps = f'{python} -m venv "{REPO / ".venv"}" && "{inner}" -m pip install -r "{REPO / "requirements.txt"}"'
    return f"Missing or broken: {', '.join(missing)}. Install with:\n  {steps}\nWeasyPrint also needs the Pango system library; see the README."


def require_packages() -> None:
    from importlib import util

    missing = [mod for mod in REQUIRED if util.find_spec(mod) is None]
    if missing:
        raise SystemExit(install_hint(missing))


def doctor(_args) -> None:
    """Report dependencies and credentials. Exits 1 when a required part is missing."""
    from jevseo.env import secret

    report = {"version": VERSION, "python": sys.version.split()[0]}
    missing = []
    for mod in REQUIRED + ["playwright"]:
        try:
            __import__(mod)
            report[mod] = "ok"
        except ImportError as err:
            report[mod] = f"missing ({err.name})"
        except OSError as err:  # WeasyPrint raises this when Pango is not installed
            report[mod] = f"broken ({str(err).splitlines()[0][:160]})"
        if report[mod] != "ok" and mod in REQUIRED:
            missing.append(mod)
    report["TYPESAFE_API_KEY"] = "present" if secret("TYPESAFE_API_KEY") else "missing: Jev judgments will be skipped"
    report["PAGESPEED_API_KEY"] = "present" if secret("PAGESPEED_API_KEY") else "missing: PageSpeed runs without a key and often answers HTTP 429 (daily quota used up); a key is free"
    report["DATAFORSEO"] = "present (needed only for --full)" if secret("DATAFORSEO_USERNAME") and secret("DATAFORSEO_PASSWORD") else "missing: --full mode unavailable"
    print(json.dumps(report, indent=1))
    if missing:
        print(install_hint(missing), file=sys.stderr)
        raise SystemExit(1)


def usd(text: str) -> float:
    """A spend cap. NaN is refused because every comparison with it is false, so nothing would ever be over the cap."""
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"{text!r} is not an amount in US dollars. Use 0 or more, for example 0.50.")
    return value


def reuse_folder(text: str) -> str:
    """The folder for --reuse-dfs. An empty one, for example from an unset variable, must not start a new paid collection."""
    if not text.strip():
        raise argparse.ArgumentTypeError("the folder is empty. Name an earlier audit folder, or leave the option out to collect new data (paid).")
    return text


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="jevseo", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)

    def audit_opts(p):
        p.add_argument("url")
        p.add_argument("--out", help="output directory (default ./jev-seo-reports/<domain>-<stamp>)")
        p.add_argument("--max-pages", type=int, default=60)
        p.add_argument("--max-depth", type=int, default=5)
        p.add_argument("--time-budget", type=int, default=600, help="crawl time budget in seconds")
        p.add_argument("--render", choices=["auto", "always", "never"], default="auto")
        p.add_argument("--jev-pages", type=int, default=60, help="maximum pages sent to Jev")
        p.add_argument("--jev-budget", type=usd, default=0.25, help="hard Jev spend cap in USD")
        p.add_argument("--no-jev", action="store_true")
        p.add_argument("--psi-pages", type=int, default=3, help="pages measured with PageSpeed Insights")
        p.add_argument("--no-psi", action="store_true")
        p.add_argument("--full", action="store_true", help="add DataForSEO rankings, keywords, competitors, backlinks, SERPs and AI mentions (paid per call)")
        p.add_argument("--location-code", type=int, default=2840, help="DataForSEO location code (2840 = United States)")
        p.add_argument("--language", default="en", help="DataForSEO language code")
        p.add_argument("--dfs-budget", type=usd, default=1.0, help="hard DataForSEO spend cap in USD")
        p.add_argument("--reuse-dfs", type=reuse_folder, metavar="DIR", help="with --full: reuse DataForSEO data from an earlier audit folder of the same site (no new spend; if that run was stopped while collecting, only the missing part is paid)")

    p = sub.add_parser("audit")
    audit_opts(p)
    p.set_defaults(func=audit)
    p = sub.add_parser("render")
    p.add_argument("dir")
    p.add_argument("--formats", default="pdf,xlsx,md")
    p.set_defaults(func=render)
    p = sub.add_parser("run")
    audit_opts(p)
    p.add_argument("--formats", default="pdf,xlsx,md")
    p.set_defaults(func=run)
    p = sub.add_parser("rescore")
    p.add_argument("dir")
    p.set_defaults(func=rescore)
    p = sub.add_parser("doctor")
    p.set_defaults(func=doctor)
    args = ap.parse_args(argv)
    if args.func is not doctor:
        require_packages()
    args.kept = None  # set as soon as something is saved that a new run would pay for or crawl again
    try:
        args.func(args)
    except BaseException:  # Ctrl+C too; the error itself goes on unchanged
        if args.kept:
            what, command = args.kept
            log(f"{what} {command(sys.argv[1:] if argv is None else argv)}")
        raise
