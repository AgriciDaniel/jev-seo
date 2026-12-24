# Changelog

## Unreleased

Found by a second audit of the whole skill, two independent cross-checks and reports from users.

Crashes and lost work:

- Fixed: a `--full` run stopped without a PDF when DataForSEO had no rankings for the site, after the calls were paid for. Missing numbers now show as n/a in the PDF, the Markdown report and the digest, and as empty cells in the workbook's tables. Reported by sebastianbachmann and webworld-admin; the fix in the report template follows webworld-admin's approach.
- Fixed: a null in a DataForSEO answer stopped the audit after paid calls and before anything was saved. A ranking overview without a single number no longer counts as a perfect visibility score.
- Fixed: an error that DataForSEO reports for a whole request passed for an empty result. It is now a failed call in the ledger.
- When search visibility is not assessed, the scorecard now says why: `--full` was not used, the DataForSEO keys are missing, DataForSEO returned no ranking overview, the ranking call failed, or the budget cap skipped it. After a restart with `--reuse-dfs` it gives the reason from the last run.
- Fixed: reading and writing files failed or gave garbled text on Windows. Every text file is now UTF-8, and CI has a Windows job. Reported by Mattiapastr and guobingke.
- `run` checks that the report can be made before it crawls or pays, and stops with the fix if, for example, the Pango library is missing or an installed package is broken. It makes a small chart, workbook and PDF with the real style sheet, and only checks the formats you asked for.
- Before they crawl or pay, `audit` and `run` check that the output folder and the files in it that they would overwrite can be written, for `run` also the reports and the charts. An `audit.json` that could not be written used to stop the run after the DataForSEO requests, with nothing saved.
- Fixed: a `--full` run that stopped after the DataForSEO requests, by Ctrl+C or an error in a later stage, lost the paid data. It is now saved in `dataforseo.json` in the output folder as the answers arrive, and the run says where it is and which command goes on from it. When `audit.json` is written, which holds the same data, the file is removed.
- When `run` finishes the audit but cannot make the reports, it prints the `render` command that makes them from `audit.json`, without a new crawl or any cost.
- `--reuse-dfs` takes a folder with only `dataforseo.json`. Complete data is reused without any DataForSEO request. When the run stopped during the collection, the saved answers are reused and only the requests without one are sent, including any that failed or were not answered. `--dfs-budget` then covers both runs.
- A `--full` run stops before the crawl when its output folder holds paid data that no finished audit has used, and when the file for `--reuse-dfs` is missing, holds no DataForSEO data, or is damaged. Damaged means that it cannot be read as JSON, or that a field the audit or a report reads is absent or has the wrong type. A refused file leaves no new output folder behind.
- The DataForSEO ledger counts a request when it is sent. After a run was killed, the requests without a saved answer are one line in it, with their number and their estimated cost. The ledger also names the calls that the budget cap skipped.
- `--dfs-budget` and `--jev-budget` accept only an amount of 0 or more. `NaN` used to be accepted, and then no request was ever over the cap.
- An empty `--reuse-dfs`, for example from an unset variable, is an error. It used to start a new DataForSEO collection.
- `--full` sends no keyword request when the site has no rankings and its title starts with a separator, and it drops competitors without a domain. Both used to send requests with an empty value.
- When a DataForSEO answer has no total cost but its task reports one, the ledger takes the cost of the task, zero included. The estimate is used only when neither is a usable amount; `true` and `false` are not.
- `bin/jevseo` uses the repository's `.venv` by itself. `doctor` exits with 1 and prints one install command when a required part is missing.
- Fixed: a homepage that answers with something other than HTML stopped the run before any report.
- Fixed: one page that failed in the browser ended JavaScript rendering for the rest of the site. Only a browser that cannot start does that now.
- An unexpected `AssertionError` from the network libraries during a request counts as a failed request instead of ending the audit. Reported by kemdon. We could not reproduce it and do not know its cause.

Scores you can trust more:

- A site where no page could be read gets no score. It used to get up to an A, because rules that never saw a page had nothing to deduct.
- When the homepage or at least half of the pages could not be read, the grade is "incomplete". Only pages that were tried count, and 200, 404 and 410 count as an answer, also when a 200 is not an HTML page. Any other partial audit carries the word partial beside its letter.
- Every rule is now a finding, passed, or listed as not checked with the reason. A check that could not be made no longer counts as passed, and a site check without an answer, such as the redirect from HTTP to HTTPS, no longer counts as failed.
- Every address that was found but not read is listed with the reason: the first 30 in the PDF, the Markdown report and the digest, all of them in the workbook. Addresses over the page cap, the depth or the time budget are only counted.
- Notes without a deduction, such as blocked AI crawlers, appear under "Good to know" in every format. They were only in `audit.json`.

Crawling and robots.txt:

- robots.txt is read by the RFC 9309 rules on every Python version: wildcards, the longest match, and UTF-8 whatever the server says. The rules also apply to every redirect, except on the first request to the homepage, which is made before the file is known. Older Python versions ignored wildcards, so the crawler could open a page the site had closed.
- A robots.txt that cannot be read, or is not saved as UTF-8, is a finding, and crawler access shows as unknown when its rules cannot be read. It used to look like a missing file or an open site.
- Pages are requested and shown at their real address, final slash included. This removes false redirects, false broken links and false canonical findings. When only one spelling of an address works, the other is reported as a broken link, and a canonical is judged by the answer for its own spelling.

Checks and data:

- PageSpeed advice works with Lighthouse 13 and shows the estimated saving per metric. The list had been mostly empty.
- DataForSEO rankings and keyword gaps count organic results only, no paid ads. AI answer mentions cover Google and ChatGPT in the chosen market; this new request follows the documentation and has not been run live yet. A `--full` audit costs up to about 0.36 USD, and the estimates behind the budget cap are above the list prices.
- All 152 schema.org LocalBusiness types count as local business markup, so a hotel, a car repair shop or a dermatologist with correct markup is no longer told it has none.
- Google facts are up to date: FAQ rich results ended on 7 May 2026, and the AI features advice points to Google's new guide. Six more AI crawlers are checked. Sources and dates are in `references/facts.md`.

Setup and safety:

- Changed: keys are no longer looked up in a private folder of the author. Use the environment, `$JEVSEO_ENV_FILE`, `./.env` or the repository's `.env`.
- In Claude Code, only the free local commands `doctor`, `rescore` and `render` are pre-approved. The rule that website content is data, never instructions, now comes first in the skill file.
- `requirements.txt` lists exact versions, workflow actions are pinned, and `CONTRIBUTING.md` says that a pull request may not add services, brands or changes it does not mention.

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
