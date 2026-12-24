# Contributing

Issues and pull requests are welcome.

- Run the offline tests before sending a change: `python3 -m unittest discover -s tests -v`. They make no network calls and spend nothing.
- Keep the operating rule: a source finds, code decides, Jev judges, Claude writes. Anything a count, status code or string match can decide belongs in code, not in a Jev question.
- A new rule needs a severity, a fix, an official source URL and a test. Mark editorial conventions as heuristics.
- A new or reworded Jev question should come with evidence: decisiveness and agreement on labelled examples, recorded in `references/evaluation.md`.
- A pull request may not add a new service, paid API, provider, affiliate link or brand placement. Open an issue and describe the need. If the idea fits, it is written here fresh, with credit to you. Say in the description everything the change touches; code that the title does not mention is a reason to close it.
- An outside fact (a Google rule, a price, an API field, a crawler name) needs a row in [references/facts.md](references/facts.md) with its source and the date it was read.
- `requirements.txt` holds exact versions and workflows pin actions to full commit hashes. Change them in a commit of their own.
- No em or en dashes in code, docs or report text.
