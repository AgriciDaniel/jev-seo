"""robots.txt rules after RFC 9309, as Google documents them.

Python's own parser ignored * and $ and took the first matching rule until
late 3.13 releases, so the answer depended on the machine. Here the longest
matching rule wins and allow wins a tie, on every version.
Source: https://developers.google.com/crawling/docs/robots-txt/robots-txt-spec
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

from requests.utils import requote_uri

MAX_CHARS = 500 * 1024  # Google ignores what comes after 500 KiB


def not_utf8(content: bytes) -> str | None:
    """RFC 9309 wants UTF-8. "wide" is UTF-16 or UTF-32, where no line reads as a rule; "bytes" is a file with
    some wrong bytes, where the other lines still count. The real encoding is not guessed."""
    if content.startswith((b"\xff\xfe", b"\xfe\xff", b"\0\0\xfe\xff")) or content.count(b"\0") > len(content) / 4:
        return "wide"
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return "bytes"
    return None


def token(agent: str) -> str:
    """'Googlebot/2.1 (+x)' and 'googlebot*' are both googlebot."""
    agent = agent.strip()
    return "*" if agent.startswith("*") else re.match(r"[\w.-]*", agent)[0].lower()


def encoded(path: str) -> str:
    return re.sub(r"%[0-9a-fA-F]{2}", lambda m: m[0].upper(), requote_uri(path))


def matches(rule: str, path: str) -> bool:
    """Prefix match with * and a final $. Plain string search, so a hostile pattern cannot make it slow."""
    anchored = rule.endswith("$")
    parts = (rule[:-1] if anchored else rule).split("*")
    if not path.startswith(parts[0]):
        return False
    if anchored and len(parts) == 1:
        return path == parts[0]
    pos = len(parts[0])
    middle, last = (parts[1:-1], parts[-1]) if anchored else (parts[1:], "")
    for part in middle:
        found = path.find(part, pos)
        if found < 0:
            return False
        pos = found + len(part)
    return not anchored or len(path) - len(last) >= pos and path.endswith(last)


class Robots:
    def __init__(self, text: str):
        self.rules: dict[str, list[tuple[bool, str]]] = {}
        self.delays: dict[str, float] = {}
        agents: list[str] = []
        in_rules = False
        for line in text[:MAX_CHARS].lstrip("\ufeff").splitlines():
            key, sep, value = line.split("#", 1)[0].partition(":")
            key, value = key.strip().lower(), value.strip()
            if not sep:
                continue
            if key == "user-agent":
                if in_rules:
                    agents, in_rules = [], False
                agents.append(token(value))
                self.rules.setdefault(agents[-1], [])
            elif key in ("allow", "disallow"):
                in_rules = True
                if value:
                    for agent in agents:
                        self.rules[agent].append((key == "allow", encoded(value)))
            elif key == "crawl-delay" and re.fullmatch(r"\d+(\.\d+)?", value):
                for agent in agents:
                    self.delays[agent] = float(value)

    def group(self, agent: str) -> str:
        name = token(agent)
        return name if name in self.rules else "*"

    def can_fetch(self, agent: str, url: str) -> bool:
        p = urlparse(url)
        path = encoded((p.path or "/") + (f";{p.params}" if p.params else "") + (f"?{p.query}" if p.query else ""))
        if path == "/robots.txt":
            return True
        hits = [(len(rule), allow) for allow, rule in self.rules.get(self.group(agent), []) if matches(rule, path)]
        return max(hits)[1] if hits else True

    def crawl_delay(self, agent: str) -> float | None:
        return self.delays.get(self.group(agent))
