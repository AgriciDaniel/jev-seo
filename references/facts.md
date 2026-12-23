# Facts ledger

Outside facts the tool relies on, with the page each was read on. Re-check a
row when its date is more than 90 days old, before a release, or when a
vendor announces a change. Edit the row and the code in the same commit.

| Fact | Used in | Source | Read on |
|---|---|---|---|
| A robots.txt that answers 4xx (not 429) counts as no file. On 5xx or 429 Google stops crawling for 12 hours, then uses the last good copy for up to 30 days; with no answer it generally stops until fixed | `checks.py` `robots_unreachable` | https://developers.google.com/crawling/docs/robots-txt/robots-txt-spec | 2026-12-23 |
| robots.txt: the longest matching rule wins, allow wins a tie, `*` and a final `$` are wildcards, one named group replaces the `*` group, groups for the same agent are merged, 500 KiB limit | `robots.py` | https://developers.google.com/crawling/docs/robots-txt/robots-txt-spec | 2026-12-23 |
