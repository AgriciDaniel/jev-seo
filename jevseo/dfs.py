"""DataForSEO (full mode): rankings, keywords, competitors, backlinks, SERPs and AI mentions.

Paid per call. Every request is checked against a hard budget before it is
sent, and the cost DataForSEO reports is recorded per call. Response shapes
were confirmed live on 2026-09-22, except the search_mentions path, which
follows the documentation of 2026-12-23 and has not been called yet. Positions use `rank_group` (organic rank),
not `rank_absolute`, which also counts SERP features.
"""
from __future__ import annotations

import json
import math
import threading
from concurrent.futures import ThreadPoolExecutor

import requests

from jevseo.env import secret

BASE = "https://api.dataforseo.com/v3/"
OVERVIEW = "dataforseo_labs/google/domain_rank_overview/live"
# Pre-dispatch estimates in USD, above the list price of the largest request made here (prices: references/facts.md).
ESTIMATE = {
    OVERVIEW: 0.02,
    "dataforseo_labs/google/ranked_keywords/live": 0.05,
    "dataforseo_labs/google/competitors_domain/live": 0.02,
    "dataforseo_labs/google/keyword_suggestions/live": 0.02,
    "dataforseo_labs/google/keyword_ideas/live": 0.02,
    "dataforseo_labs/google/domain_intersection/live": 0.02,
    "backlinks/summary/live": 0.03,
    "backlinks/bulk_referring_domains/live": 0.03,
    "serp/google/organic/live/advanced": 0.007,
    "ai_optimization/llm_mentions/search_mentions/live": 0.13,
}
# Platforms that "compete" with everyone in the rankings but are not business rivals.
PLATFORMS = {
    "github.com", "reddit.com", "youtube.com", "linkedin.com", "wikipedia.org", "medium.com", "x.com", "twitter.com",
    "facebook.com", "instagram.com", "amazon.com", "quora.com", "apple.com", "google.com", "microsoft.com", "tiktok.com",
    "pinterest.com", "stackoverflow.com", "npmjs.com", "pypi.org", "producthunt.com", "substack.com", "dev.to",
}
SERP_FEATURES = ["ai_overview", "featured_snippet", "people_also_ask", "local_pack", "video", "images", "shopping", "top_stories", "knowledge_graph", "discussions_and_forums"]


def measured(overview: dict | None) -> bool:
    """Whether the ranking overview holds at least one number. Zero is one, a missing value is not."""
    return any(v is not None for v in (overview or {}).values())


def bare(domain: str | None) -> str:
    d = (domain or "").lower()
    return d[4:] if d.startswith("www.") else d


def amount(cost) -> float | None:
    """A cost as DataForSEO reported it, zero included. None for a null and for anything that cannot be added up."""
    return float(cost) if is_number(cost) and cost >= 0 else None


def is_number(value) -> bool:
    """True and False are numbers to Python, but not amounts, positions or volumes."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def request_key(path: str, task: dict) -> str:
    return json.dumps([path, task], sort_keys=True)


# What the audit and the reports read from saved data. A field with ? may be missing or null, `any` only has to be there.
KEYWORD = {"keyword": str, "position?": "number", "volume?": "number", "difficulty?": "number", "cpc?": "number", "etv?": "number", "intent?": str, "url?": str, "source?": str}
LEDGER = {"requests": "amount", "cost_usd": "amount", "failed": "amount", "skipped_budget": "amount", "skipped?": [str], "errors?": [str], "calls?": [{"endpoint": str}]}
SAVED = {
    "location_code": "number", "language_code": str, "ledger": LEDGER, "overview": any, "ranked": any,
    "overview?": {f"{k}?": "number" for k in ("count", "etv", "pos_1", "pos_2_3", "pos_4_10", "pos_11_20", "pos_21_30", "pos_31_40", "pos_41_50", "pos_51_60", "pos_61_70", "pos_71_80", "pos_81_90", "pos_91_100")},
    "ranked?": [KEYWORD], "ranked_total?": "number", "opportunities?": [KEYWORD],
    "competitors?": [{"domain": str, "shared_keywords": any}],
    "competitors_all?": [{"domain": str, "shared_keywords?": "number", "avg_position?": "number", "keywords?": "number", "etv?": "number"}],
    "referring_domains?": [{"domain": str, "referring_domains": any, "referring_domains?": "number"}],
    "backlinks?": {f"{k}?": "number" for k in ("rank", "backlinks", "referring_domains", "broken_backlinks", "broken_pages")},
    "serps?": [{"keyword": str, "features": [str], "top": [{"position": any, "position?": "number", "domain": str}], "own_position": any, "own_position?": "number",
                "ai_overview": any, "ai_overview_cites_site": any, "ai_overview_domains": [str]}],
    "mentions?": {"total?": "number", "items?": [{"platform?": str, "model?": str, "question?": str, "ai_search_volume?": "number", "sources?": [str]}]},
}
# What a restart reads from the file of a run that stopped while it was collecting.
PARTIAL = {"dataforseo": {"location_code": "number", "language_code": str,
                          "ledger": LEDGER | {"reserved_usd": "amount", "errors": [str], "calls": [{"endpoint": str, "cost_usd": "amount", "requests?": "amount"}]}},
           "answers": [{"endpoint": str, "task": dict, "result": dict}]}


def check_shape(value, shape, name: str) -> None:
    """Raises ValueError with the name of the first part that is missing or is not what the code reads."""
    if isinstance(shape, dict):
        check_shape(value, dict, name)
        for key, part in shape.items():
            field = key.removesuffix("?")
            if key != field and value.get(field) is None:
                continue
            if field not in value:
                raise ValueError(f"{name}.{field} is missing")
            check_shape(value[field], part, f"{name}.{field}")
    elif isinstance(shape, list):
        check_shape(value, list, name)
        for i, item in enumerate(value):
            check_shape(item, shape[0], f"{name}[{i}]")
    elif not (shape is any or (shape == "number" and is_number(value)) or (shape == "amount" and amount(value) is not None) or (isinstance(shape, type) and isinstance(value, shape))):
        raise ValueError(f"{name} is damaged")


def check_saved(record: dict) -> None:
    """Whether saved data can be used, asked before the crawl. Raises an error when it cannot. Sends nothing.
    Partial data is a list of raw answers, so it goes through collect() itself, with no budget and without saving anything."""
    data = record.get("dataforseo")
    if record.get("partial"):
        check_shape(record, PARTIAL, "file")
        answers = record["answers"]
        # Without rankings the keyword comes from the homepage, which is not read yet. It is the one that was asked about.
        title = next((a["task"].get("keyword") for a in answers if "keyword_suggestions" in a["endpoint"]), None)
        data = collect(record["site"]["domain"], {"title": title}, data["location_code"], data["language_code"], 0.0, log=lambda line: None, earlier=record)
        if not data["available"]:
            return  # without the keys nothing is collected, and the caller stops for that reason
    elif data is None or (isinstance(data, dict) and not data.get("available")):
        raise ValueError("it holds no DataForSEO data")
    check_shape(data, SAVED, "dataforseo")


class PaidPool(ThreadPoolExecutor):
    """After Ctrl+C or an error, requests that are not sent yet are dropped. The sent ones are paid for, so their answers are awaited."""

    def __init__(self, workers: int, log):
        super().__init__(max_workers=workers)
        self.log = log

    def __exit__(self, kind, err, trace):
        if kind:
            self.log("Stopping. Waiting for the paid DataForSEO requests that were already sent, to keep their answers.")
        self.shutdown(wait=True, cancel_futures=kind is not None)


class DataForSEO:
    """`save(ledger, answers)` is called whenever the paid answers or the ledger change, so a run that dies keeps them.
    `earlier` is the file of such a run: a request it holds the answer to is not sent again."""

    def __init__(self, budget_usd: float, log=print, save=None, earlier: dict | None = None):
        self.auth = (secret("DATAFORSEO_USERNAME"), secret("DATAFORSEO_PASSWORD"))
        self.budget = budget_usd
        self.log = log
        self.lock = threading.Lock()
        self.ledger = {"requests": 0, "cost_usd": 0.0, "reserved_usd": 0.0, "skipped_budget": 0, "skipped": [], "failed": 0, "errors": [], "calls": []}
        self.save = save
        self.answers = list(earlier["answers"]) if earlier else []
        self.saved = {request_key(a["endpoint"], a["task"]): a["result"] for a in self.answers}
        if earlier:
            old = earlier["dataforseo"]["ledger"]
            unanswered = round(old["reserved_usd"], 6)  # sent when the run was killed; charged at the estimate, like every cost nobody reported
            waiting = max(1, old["requests"] - sum(c.get("requests", 1) for c in old["calls"]))
            self.ledger |= {"requests": old["requests"], "cost_usd": round(old["cost_usd"] + unanswered, 6), "failed": old["failed"],
                            "errors": ["before the restart: " + e.removeprefix("before the restart: ") for e in old["errors"]],
                            "calls": old["calls"] + ([{"endpoint": "sent, but no answer was saved", "requests": waiting, "cost_usd": unanswered, "reported": False}] if unanswered else [])}

    def keep(self) -> None:
        """Call with the lock held."""
        if self.save and self.answers:
            self.save(self.ledger, self.answers)

    @property
    def available(self) -> bool:
        return all(self.auth)

    def post(self, path: str, task: dict) -> dict | None:
        key = request_key(path, task)
        if key in self.saved:
            return self.saved[key]
        est = ESTIMATE.get(path, 0.05)
        with self.lock:
            if round(self.ledger["cost_usd"] + self.ledger["reserved_usd"] + est, 6) > self.budget:
                self.ledger["skipped_budget"] += 1
                self.ledger["skipped"].append(path)
                return None
            self.ledger["requests"] += 1
            self.ledger["reserved_usd"] = round(self.ledger["reserved_usd"] + est, 6)
            self.keep()
        cost = result = None
        try:
            r = requests.post(BASE + path, auth=self.auth, json=[task], timeout=120)
            data = r.json()
            cost = amount(data.get("cost"))
            t = (data.get("tasks") or [None])[0]
            if cost is None and t:  # no total: the request holds one task, so the cost of the task is the same number
                cost = amount(t.get("cost"))
            # An error may concern the task or the whole request; the second comes with HTTP 200 and without a task.
            bad = next((x for x in (t, data) if x and (x.get("status_code") or 0) >= 40000), None)
            if r.status_code != 200 or bad or not t:
                bad = bad or t or data
                raise RuntimeError(f"HTTP {r.status_code}, {bad.get('status_code')} {bad.get('status_message') or data.get('status_message') or 'no task in the answer'}")
            result = (t.get("result") or [None])[0] or {}
            return result
        except Exception as err:  # noqa: BLE001  a failed call is recorded, never fatal
            with self.lock:
                self.ledger["failed"] += 1
                self.ledger["errors"].append(f"{path}: {type(err).__name__}: {str(err)[:160]}")
            return None
        finally:
            with self.lock:
                self.ledger["reserved_usd"] = round(self.ledger["reserved_usd"] - est, 6)  # unrounded it can end just below zero
                # A cost that nobody reported is charged at the estimate so the ledger never understates spend.
                charged = est if cost is None else cost
                self.ledger["cost_usd"] = round(self.ledger["cost_usd"] + charged, 6)
                self.ledger["calls"].append({"endpoint": path, "cost_usd": charged, "reported": cost is not None})
                if result is not None:
                    self.answers.append({"endpoint": path, "task": task, "result": result})
                self.keep()


STOP = {"for", "of", "in", "the", "a", "an", "to", "and", "on", "with", "best", "top"}


def norm_kw(k: str) -> str:
    """Merge rewordings: 'claude-code' = 'claude code', 'tools for seo' = 'seo tool' = 'seo seo tools'."""
    words = "".join(c if c.isalnum() else " " for c in (k or "").lower()).split()
    stems = {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words if w not in STOP}
    return " ".join(sorted(stems)) or " ".join(words)


def items(result: dict | None) -> list[dict]:
    """The rows of an answer. A null instead of a list or a row counts as no row."""
    return [i for i in (result or {}).get("items") or [] if i]


def keyword_row(item: dict) -> dict:
    kd = item.get("keyword_data", item) or {}
    info = kd.get("keyword_info") or {}
    return {
        "keyword": kd.get("keyword"),
        "volume": info.get("search_volume"),
        "cpc": info.get("cpc"),
        "difficulty": (kd.get("keyword_properties") or {}).get("keyword_difficulty"),
        "intent": (kd.get("search_intent_info") or {}).get("main_intent"),
    }


def collect(domain: str, homepage: dict, loc: int, lang: str, budget: float, log=print, save=None, earlier: dict | None = None) -> dict:
    dfs = DataForSEO(budget, log, save, earlier)
    out = {"available": dfs.available, "location_code": loc, "language_code": lang, "ledger": dfs.ledger}
    if not dfs.available:
        log("DATAFORSEO_USERNAME or DATAFORSEO_PASSWORD not found: full mode skipped.")
        return out
    L = {"location_code": loc, "language_code": lang}
    ORGANIC = {"item_types": ["organic"]}  # the Labs default also returns paid ads, which are not rankings

    log("DataForSEO: visibility overview, rankings, competitors, backlinks")
    with PaidPool(4, log) as pool:
        f_over = pool.submit(dfs.post, OVERVIEW, {"target": domain, **L})
        f_rank = pool.submit(dfs.post, "dataforseo_labs/google/ranked_keywords/live", {"target": domain, **L, **ORGANIC, "limit": 200, "order_by": ["keyword_data.keyword_info.search_volume,desc"]})
        f_comp = pool.submit(dfs.post, "dataforseo_labs/google/competitors_domain/live", {"target": domain, **L, **ORGANIC, "limit": 20, "exclude_top_domains": True})
        f_back = pool.submit(dfs.post, "backlinks/summary/live", {"target": domain, "include_subdomains": True})
        over, rank, comp, back = f_over.result(), f_rank.result(), f_comp.result(), f_back.result()

    organic = ((items(over) or [{}])[0].get("metrics") or {}).get("organic") or {}
    overview = {k: organic.get(k) for k in ("count", "etv", "estimated_paid_traffic_cost", "pos_1", "pos_2_3", "pos_4_10", "pos_11_20", "pos_21_30", "pos_31_40", "pos_41_50", "pos_51_60", "pos_61_70", "pos_71_80", "pos_81_90", "pos_91_100", "is_new", "is_up", "is_down", "is_lost")}
    out["overview"] = overview if measured(overview) else None
    ranked = []
    for it in items(rank):
        se = (it.get("ranked_serp_element") or {}).get("serp_item") or {}
        if se.get("type", "organic") != "organic":
            continue
        row = keyword_row(it) | {"position": se.get("rank_group"), "url": se.get("url"), "etv": se.get("etv")}
        if row["keyword"]:
            ranked.append(row)
    out["ranked"] = ranked
    out["ranked_total"] = (rank or {}).get("total_count")
    comps = [
        {"domain": bare(i.get("domain")), "shared_keywords": i.get("intersections"), "avg_position": i.get("avg_position"),
         "etv": ((i.get("full_domain_metrics") or {}).get("organic") or {}).get("etv"), "keywords": ((i.get("full_domain_metrics") or {}).get("organic") or {}).get("count")}
        for i in items(comp) if bare(i.get("domain")).strip()  # without a domain there is nothing to compare with
    ]
    out["competitors_all"] = [c for c in comps if c["domain"] != bare(domain)]
    out["competitors"] = [c for c in out["competitors_all"] if c["domain"] not in PLATFORMS][:8]
    out["backlinks"] = None if back is None else {k: back.get(k) for k in ("rank", "backlinks", "referring_domains", "referring_main_domains", "referring_ips", "broken_backlinks", "broken_pages", "backlinks_spam_score", "crawled_pages", "referring_links_types", "referring_links_attributes")}

    log("DataForSEO: referring domains for competitors, keyword ideas, gaps")
    # Compare against sites of a similar size first: a giant's keyword gap is mostly unrelated to a small site.
    own_kw = (out["overview"] or {}).get("count") or 1
    comparable = sorted(out["competitors"], key=lambda c: (not (c.get("keywords") or 0) <= 50 * own_kw, -(c.get("shared_keywords") or 0)))
    rivals = [c["domain"] for c in comparable[:5]]
    # Grow ideas from where the site is already strong (top 10), not from head terms it barely ranks for.
    strong = sorted((k for k in ranked if k.get("position") and k["position"] <= 10), key=lambda k: -(k["volume"] or 0))
    rest = sorted((k for k in ranked if k not in strong), key=lambda k: (k.get("position") or 999))
    seeds = list(dict.fromkeys(k["keyword"] for k in strong + rest))[:3]
    if not seeds and homepage.get("title"):
        name = homepage["title"].split("|")[0].split(" - ")[0].strip()[:60]
        seeds = [name] if any(c.isalnum() for c in name) else []  # "| Example" leaves nothing to ask about
    jobs = {"bulk": ("backlinks/bulk_referring_domains/live", {"targets": [domain] + rivals})}
    for i, s in enumerate(seeds):
        jobs[f"sugg{i}"] = ("dataforseo_labs/google/keyword_suggestions/live", {"keyword": s, **L, "limit": 30, "include_seed_keyword": True})
    if seeds:
        jobs["ideas"] = ("dataforseo_labs/google/keyword_ideas/live", {"keywords": seeds, **L, "limit": 40})
    for i, r in enumerate(rivals[:2]):
        jobs[f"gap{i}"] = ("dataforseo_labs/google/domain_intersection/live", {"target1": r, "target2": domain, "intersections": False, **L, **ORGANIC, "limit": 30,
                                                                              "order_by": ["keyword_data.keyword_info.search_volume,desc"], "filters": ["first_domain_serp_element.rank_group", "<=", 20]})
    with PaidPool(4, log) as pool:
        res = dict(zip(jobs, pool.map(lambda j: dfs.post(*j), jobs.values())))
    out["referring_domains"] = [{"domain": bare(i.get("target")), "referring_domains": i.get("referring_domains"), "referring_main_domains": i.get("referring_main_domains")} for i in items(res.get("bulk"))]
    ideas, seen = [], {norm_kw(k["keyword"]) for k in ranked}
    for key in [k for k in res if k.startswith("sugg")] + ["ideas"]:
        for it in items(res.get(key)):
            row = keyword_row(it) | {"source": "suggestion" if key.startswith("sugg") else "idea"}
            if row["keyword"] and norm_kw(row["keyword"]) not in seen:
                seen.add(norm_kw(row["keyword"]))
                ideas.append(row)
    for i, r in enumerate(rivals[:2]):
        for it in items(res.get(f"gap{i}")):
            element = it.get("first_domain_serp_element") or {}
            if element.get("type", "organic") != "organic":
                continue
            row = keyword_row(it) | {"source": f"gap vs {r}", "rival_position": element.get("rank_group")}
            if row["keyword"] and norm_kw(row["keyword"]) not in seen:
                seen.add(norm_kw(row["keyword"]))
                ideas.append(row)
    out["opportunities"] = ideas
    out["seeds"] = seeds

    # Check live results where the site actually competes (page one or two), not its highest-volume long shots.
    competing = sorted((k for k in ranked if k.get("position") and k["position"] <= 20 and (k.get("volume") or 0) > 0), key=lambda k: (k["position"] > 10, -(k["volume"] or 0)))
    targets = list(dict.fromkeys(k["keyword"] for k in competing + sorted(ranked, key=lambda k: -(k["volume"] or 0))))[:5]
    log(f"DataForSEO: live Google results for {len(targets)} keywords, AI answer mentions")
    serp_jobs = [("serp/google/organic/live/advanced", {"keyword": k, **L, "depth": 10, "load_async_ai_overview": True}) for k in targets]
    with PaidPool(5, log) as pool:
        serp_res = list(pool.map(lambda j: dfs.post(*j), serp_jobs))
        f_ment = pool.submit(dfs.post, "ai_optimization/llm_mentions/search_mentions/live", {"target": [{"domain": domain}], **L, "limit": 20})
        ment = f_ment.result()
    serps = []
    for kw, r in zip(targets, serp_res):
        if r is None:
            continue
        found = items(r)
        organic_items = [i for i in found if i.get("type") == "organic"]
        ov = next((i for i in found if i.get("type") == "ai_overview"), None)
        refs = [x for part in [ov or {}] + items(ov) for x in part.get("references") or []]
        ref_domains = sorted({bare(x.get("domain")) for x in refs if x and x.get("domain")})
        own = next((i for i in organic_items if bare(i.get("domain")) == bare(domain)), None)
        serps.append({
            "keyword": kw,
            "features": [f for f in SERP_FEATURES if any(i.get("type") == f for i in found)],
            "top": [{"position": i.get("rank_group"), "domain": bare(i.get("domain")), "url": i.get("url"), "title": i.get("title")} for i in organic_items[:10]],
            "own_position": own.get("rank_group") if own else None,
            "ai_overview": bool(ov),
            "ai_overview_cites_site": bare(domain) in ref_domains,
            "ai_overview_domains": ref_domains[:12],
        })
    out["serps"] = serps
    out["mentions"] = None if ment is None else {
        "total": ment.get("total_count"),
        "items": [{"platform": i.get("platform"), "model": i.get("model_name"), "question": i.get("question"), "ai_search_volume": i.get("ai_search_volume"),
                   "sources": sorted({bare(s.get("domain")) for s in (i.get("sources") or []) if s and s.get("domain")})[:8]} for i in items(ment)],
    }
    log(f"DataForSEO: {dfs.ledger['requests']} requests, ${dfs.ledger['cost_usd']:.4f}, {dfs.ledger['failed']} failed, {dfs.ledger['skipped_budget']} skipped by budget")
    return out
