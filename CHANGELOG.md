# Changelog

## Unreleased

Found by a `--full` audit of a site that DataForSEO has no rankings for:

- Fixed: the PDF crashed in `--full` mode when DataForSEO returned no visibility overview. The PDF, Markdown and workbook now show n/a, and the workbook no longer writes 0 estimated visits for an unmeasured site.
- The scorecard says search visibility was not assessed because DataForSEO has no ranking data, instead of asking for `--full` on a run that used it.
- `--seeds` sets the keyword seeds for suggestions and ideas. With `--reuse-dfs`, only those calls are paid (about 0.06 USD for 3 seeds); rankings, competitors and backlinks are reused, and the ledger says which data is new.
- Without rankings or `--seeds`, the fallback seed is the descriptive part of the homepage title, not the whole title with the brand.
- 42 offline tests.

## 0.1.1 (2026-09-22)

Found by a clean-machine test (fresh clone, empty home folder, no keys):

- Fixed: the workbook crashed when a sheet had no rows, for example the Jev sheet when no TypeSafe key is set. Every formatting range now skips empty sheets.
- An audit without Jev or PageSpeed is now labelled a partial audit on the cover, gauge, scorecard, workbook, Markdown and digest, with the reason.
- Keys can come from `$JEVSEO_ENV_FILE`, `./.env` or the repository's `.env` (template `.env.example`), not only the environment.
- Inter and JetBrains Mono are bundled (SIL OFL) and loaded by the PDF and charts, so reports look the same on machines without the fonts installed.
- The automatic summary keeps acronyms such as AI in running text.
- `requirements.txt`, WeasyPrint system library notes and optional Playwright setup in the README; CI runs on Python 3.10, 3.12 and 3.13; the checks badge uses GitHub's own workflow badge so it works on a private repository.

## 0.1.0 (2026-09-22)

First release.

- Live crawl from a homepage: robots.txt and Crawl-delay, sitemaps, internal links, redirects kept separate from pages, JavaScript rendering for script-only pages, a private-network guard on every hop, charset-safe decoding.
- 52 deterministic rules tied to Google Search Central and web standards, including structured-data properties Google requires for rich results. Heuristics are labelled.
- Jev (TypeSafe System One) judgments batched per page and per site, plus competing page pairs. Question wording and the decisiveness measure were chosen by A/B tests against blind labels; see `references/evaluation.md`.
- PageSpeed Insights: Chrome UX Report field data and Lighthouse lab scores.
- Optional `--full` mode with DataForSEO: rankings, keywords, competitors, referring domains, live SERPs, AI answer mentions, filtered by Jev relevance and mapped to pages. Hard budget caps and per-call cost ledgers for Jev and DataForSEO. `--reuse-dfs` avoids paying twice.
- Reports: designed PDF, Excel action tracker, Markdown with charts, all from one `audit.json`. The narrative is checked for unknown action IDs, numbers the audit does not contain and mismatched effort bands.
- `rescore` rebuilds findings offline. 37 offline tests.
