"""ThreatLens — Cyber Threat Detection Agent.

KQL-lite search over the normalized event store: `field:value` terms joined
by AND, with `/regex/`, quoted phrases and trailing `*` wildcards.

Example: event.action:auth_fail source.ip:/203\\.0\\.113\\./ user.name:"svc-backup"

Authored by Sanjeet Sharma (CISSP)
https://www.linkedin.com/in/sanjeet-sharma-cissp-17b68570/
"""
from __future__ import annotations

import re

_TOKEN = re.compile(
    r'(?P<key>[\w.]+):(?P<value>"[^"]*"|/[^/]+/|\S+)')


def _parse(query: str) -> list[tuple[str, str, str]]:
    """Returns [(key, value, kind)] where kind is exact|regex|wildcard|phrase."""
    terms = []
    for m in _TOKEN.finditer(query or ""):
        key, value = m.group("key"), m.group("value")
        if value.startswith("/") and value.endswith("/") and len(value) > 2:
            terms.append((key, value[1:-1], "regex"))
        elif value.startswith('"') and value.endswith('"') and len(value) >= 2:
            terms.append((key, value[1:-1].lower(), "phrase"))
        elif "*" in value:
            terms.append((key, value.lower(), "wildcard"))
        else:
            terms.append((key, value, "exact"))
    return terms


def _match_term(row: dict, key: str, value: str, kind: str) -> bool:
    raw = row.get(key)
    if raw is None:
        raw = row.get(key.lower(), "")
    text = str(raw)
    low = text.lower()
    if kind == "regex":
        try:
            return re.search(value, text) is not None
        except re.error:
            return False
    if kind == "phrase":
        return value in low
    if kind == "wildcard":
        pattern = "^" + ".*".join(re.escape(part) for part in value.split("*")) + "$"
        return re.match(pattern, low) is not None
    return low == value.lower()


def kql(query: str, rows: list[dict]) -> list[dict]:
    """Filter rows by AND-joined field:value terms. Free text without ':' is ignored."""
    terms = _parse(query)
    if not terms:
        return list(rows)
    return [row for row in rows if all(_match_term(row, k, v, kind) for k, v, kind in terms)]
