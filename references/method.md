# Method

## Data flow

```
homepage URL
  -> crawl.py     robots.txt, sitemaps, BFS over internal links, redirects recorded
                  separately, JavaScript rendering for shell pages, host/HTTPS/404/llms.txt probes,
                  link checks (HEAD, confirmed with GET before anything is called broken) on
                  uncrawled internal targets and a sample of outbound links
  -> checks.py    52 deterministic rules, each with severity, fix, source URL, effort, heuristic flag
  -> jev.py       site request, one request per page, batched pair requests; ledger and budget cap
  -> dfs.py       (--full) DataForSEO: overview, ranked keywords, competitors, backlinks, bulk referring
                  domains, keyword suggestions and ideas, domain gaps, live SERPs, LLM mentions; budget cap;
                  answers are kept in dataforseo.json until audit.json is written; the ledger counts every
                  request sent, and requests a killed run left unanswered share one line at their estimate
  -> jev.py       (--full) keyword relevance, other-brand check and best page, 8 keywords per request
  -> psi.py       PageSpeed Insights mobile and desktop: CrUX field data and Lighthouse lab scores
  -> score.py     Jev findings, area scores, overall score with caps, ranked actions
  -> audit.json   the single source for every export
  -> narrative.json (lead agent)
  -> report/      one view model -> report.pdf (WeasyPrint, inline SVG charts), report.xlsx, report.md
```

## Formulas

- Area score: 100 minus, per finding, severity amount (critical 25, high
  12, medium 6, low 2, info 0) times (0.5 + 0.5 x reach). Reach is the
  share of HTML pages affected, or 1 for site-wide findings.
- Content quality and AI readiness: 70% Jev judgment, 30% rules.
  Performance: 50% Lighthouse mobile performance, 50% crawl observations.
- Overall: weighted mean of scored areas (crawl 20, on-page 15, content
  20, links 10, structured data 8, AI 12, performance 10, security 5).
  Unscored areas are excluded, never zero. When pages were
  read but the site or homepage is closed to search engines (robots.txt or
  noindex), the score is capped at 20; no reliable HTTPS caps at 60.
- No score at all when not one page could be read (for example 403 on
  every URL, or robots.txt closes the whole site, which is then the
  critical finding): grade "n/a", every area "not assessed", no rule listed as
  passed.
- A check that could not be made, or only in part, is listed as "not checked"
  with the reason in every format. It is never listed as passed.
- Every address that was found and not read is listed with the reason in
  every format: closed by robots.txt (also as the target of a redirect),
  refused, no answer, not HTML, another site. Text formats stop after 30,
  the workbook has all. Addresses over the page cap, the depth or the time
  budget are only counted.
- Every page that was tried and gave no answer about itself makes the audit
  partial, with the number and the answers. Only 200, 404 and 410 count as
  such an answer; 202 and 405 are what some bot walls send. A 200 that is not
  HTML is listed as not read and still counts as an answer. When at least half
  of the tried pages gave none, or the homepage could not be read (also when it
  is not HTML), the grade is "incomplete" instead of a letter.
- Impact: severity weight (10, 6, 3, 1) x (0.6 + 0.4 x reach) x (0.6 + 0.8
  x highest Jev importance of the affected pages), scaled so the top
  action is 100.
- Priority: P1 critical, or high with impact 40 or more. P2 impact 30 or
  more, or any high. P3 otherwise. Quick win: impact 35 or more with
  effort of hours.

## Known limits

- robots.txt is checked for every address on this site, redirect targets
  included. Three exceptions: the homepage is requested once before the
  file is known, the site checks (404 page, llms.txt, sitemap) use fixed
  addresses, and scripts on a page opened in the browser are not checked.
- A robots.txt in UTF-16 or UTF-32 is reported and counts as a file
  without rules. Its encoding is not guessed, so its pages are read, and the
  bot table says "unknown".
- When robots.txt answers with a server error, the audit reports it as a
  high finding and still reads the pages it was asked to read.
- `/about` and `/about/` count as one page. It is requested and shown the
  way the site writes it. When one of the two fails, the working one is
  audited and links to the other are reported as broken. The crawl tries
  every page that fails in the other spelling, if a link or the sitemap uses
  it; the link check after it requests up to 100 more. If both work with different content, or
  robots.txt closes the one seen first, the second one is not audited.
  Links that reach a page through a slash redirect are not reported.
- A bot wall that answers HTTP 200 with a challenge page looks like a
  normal, thin page. Check the homepage text in the digest.
- Page cap and time budget mean large sites are sampled. Orphan and depth
  findings only see links on crawled pages. The time budget ends the crawl;
  the link check after it still runs, with its own limits.
- No Search Console or analytics data. Rankings, keyword volume, backlinks
  and live results exist only with `--full` and are DataForSEO's data and
  estimates, not measured visits. Nothing measures revenue.
- Jev answers are uncalibrated model judgments for this task family. They
  were compared with labels from a second model, not from people (see
  evaluation.md). Treat "to verify" answers as signals.
- Lighthouse lab scores vary run to run; field data exists only for sites
  with enough Chrome traffic.
- No spreadsheet engine was available when building, so workbook formulas
  (COUNTIF, COUNTIFS) were verified structurally, not recalculated.
