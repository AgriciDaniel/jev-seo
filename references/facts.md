# Facts ledger

Outside facts the tool relies on, with the page each was read on. Re-check a
row when its date is more than 90 days old, before a release, or when a
vendor announces a change. Edit the row and the code in the same commit.

| Fact | Used in | Source | Read on |
|---|---|---|---|
| A robots.txt that answers 4xx (not 429) counts as no file. On 5xx or 429 Google stops crawling for 12 hours, then uses the last good copy for up to 30 days; with no answer it generally stops until fixed | `checks.py` `robots_unreachable` | https://developers.google.com/crawling/docs/robots-txt/robots-txt-spec | 2026-12-23 |
| robots.txt: the longest matching rule wins, allow wins a tie, `*` and a final `$` are wildcards, one named group replaces the `*` group, groups for the same agent are merged, 500 KiB limit | `robots.py` | https://developers.google.com/crawling/docs/robots-txt/robots-txt-spec | 2026-12-23 |
| PageSpeed Insights runs Lighthouse 13 since 2025-10-20. Most old performance opportunities were replaced by insight audits, which carry `metricSavings` (CLS as a score, other metrics in ms) | `psi.py` `savings` | https://developer.chrome.com/blog/lighthouse-13-0 , https://developers.google.com/speed/docs/insights/release_notes , https://github.com/GoogleChrome/lighthouse/blob/main/core/audits/insights/insight-audit.js | 2026-12-23 |
