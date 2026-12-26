"""ThreatLens — Cyber Threat Detection Agent.

Sigma-like detection engine: YAML rule packs (all / any / sequence stages
with windows, thresholds and same-field correlation), MITRE ATT&CK mapping,
suppression matching with expiry, and IP allowlisting. Rule packs hot-reload
from rules/*.yml; the base suppression list lives in allow/suppress.yml.

Authored by Sanjeet Sharma (CISSP)
https://www.linkedin.com/in/sanjeet-sharma-cissp-17b68570/
"""
from __future__ import annotations

import ipaddress
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import yaml

import normalize

RULES_DIR = Path(os.getenv("TL_RULES_DIR", "./rules"))
ALLOW_DIR = Path(os.getenv("TL_ALLOW_DIR", "./allow"))

RULES: list[dict] = []
SUPPRESS: list[dict] = []          # file-backed suppression entries: {id, when, reason, expires}
ALLOW_IP: list[str] = []
ALLOW_NETS: list[ipaddress._BaseNetwork] = []

SEV_SCORE = {"low": 20, "medium": 50, "high": 80, "critical": 95}

# ATT&CK names resolved for UI/API display (kept small and accurate).
TACTIC_NAMES = {
    "TA0001": "Initial Access", "TA0002": "Execution", "TA0003": "Persistence",
    "TA0004": "Privilege Escalation", "TA0005": "Defense Evasion",
    "TA0006": "Credential Access", "TA0007": "Discovery", "TA0008": "Lateral Movement",
    "TA0009": "Collection", "TA0010": "Exfiltration", "TA0011": "Command and Control",
    "TA0040": "Impact", "TA0043": "Reconnaissance",
}
TECHNIQUE_NAMES = {
    "T1110": "Brute Force", "T1110.001": "Password Guessing",
    "T1071": "Application Layer Protocol", "T1071.004": "Application Layer Protocol: DNS",
    "T1105": "Ingress Tool Transfer", "T1046": "Network Service Discovery",
    "T1595": "Active Scanning", "T1595.002": "Vulnerability Scanning",
    "T1021": "Remote Services", "T1021.002": "SMB/Windows Admin Shares",
    "T1070": "Indicator Removal", "T1136": "Create Account",
    "T1059": "Command and Scripting Interpreter", "T1568.002": "Dynamic Resolution: Domain Generation Algorithms",
}

# raw YAML condition keys -> ECS keys (falls through to the raw key when unknown)
COND_MAP = {
    "event": "event.action", "proto": "network.protocol", "src_ip": "source.ip",
    "dst_ip": "destination.ip", "user": "user.name", "qname": "dns.question.name",
    "url": "url.full", "msg": "message", "user_agent": "user_agent.original",
    "method": "http.request.method", "file_hash": "file.hash.sha256",
    "dst_host": "destination.domain", "src_host": "source.domain",
    "host": "host.hostname", "app": "network.application",
    "file_name": "file.name",
}

_META_KEYS = {"window_s", "count_gte", "same"}


def load_rules() -> int:
    """Load every YAML rule pack in rules/ (sorted for deterministic ordering)."""
    global RULES
    packs = []
    if RULES_DIR.exists():
        for path in sorted(RULES_DIR.glob("*.y*ml")):
            with open(path, "r", encoding="utf-8") as fh:
                data = yaml.safe_load(fh) or []
            if isinstance(data, dict):          # {"rules": [...]} style pack
                data = data.get("rules", [])
            if isinstance(data, list):
                for rule in data:
                    if isinstance(rule, dict) and rule.get("id"):
                        rule["_source"] = path.name
                        packs.append(rule)
    RULES = packs
    return len(RULES)


def load_suppress() -> int:
    """Load the base suppression file + allowlist CIDRs into memory."""
    global SUPPRESS, ALLOW_IP, ALLOW_NETS
    entries, allow = [], []
    path = ALLOW_DIR / "suppress.yml"
    if path.exists():
        with open(path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        for item in (data.get("suppress") or []):
            if isinstance(item, dict):
                item = dict(item)
                item.setdefault("id", f"FILE-{len(entries) + 1:03d}")
                entries.append(item)
        allow = [str(x) for x in (data.get("allow_ip") or [])]
    SUPPRESS = entries
    ALLOW_IP = allow
    nets = []
    for cidr in allow:
        try:
            nets.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            continue
    ALLOW_NETS = nets
    return len(entries)


def reload_all() -> dict:
    return {"rules": load_rules(), "file_suppressions": load_suppress()}


# ---------------------------------------------------------------------------
# Condition matching
# ---------------------------------------------------------------------------
def _evt_value(evt: dict, raw_key: str):
    return evt.get(COND_MAP.get(raw_key, raw_key))


def match_simple(evt: dict, cond: dict) -> bool:
    """Exact-match + *_regex conditions against one ECS event."""
    for key, expected in cond.items():
        if key in _META_KEYS or key.endswith("_regex"):
            continue
        value = _evt_value(evt, key)
        if value is None or str(value) != str(expected):
            return False
    for key, pattern in cond.items():
        if not key.endswith("_regex"):
            continue
        field = key[:-len("_regex")]
        value = _evt_value(evt, field)
        if value is None:
            return False
        try:
            if not re.search(pattern, str(value)):
                return False
        except re.error:
            return False
    return True


def _ts(evt: dict) -> datetime:
    try:
        return datetime.fromisoformat(str(evt["@timestamp"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return datetime.now(timezone.utc)


def _tuple_key(evt: dict, same: list[str]) -> tuple:
    return tuple(str(_evt_value(evt, f)) for f in same)


def eval_sequence(window: list[dict], steps: list[dict], trigger: Optional[dict] = None) -> Optional[dict]:
    """Chronological sequence matcher.

    Stage 1 events are grouped by the rule's `same` fields; each later stage
    must occur within that stage's window after the previous stage's latest
    match, sharing the same tuple. When `trigger` is given, the final stage
    must BE that event — a sequence fires exactly when the incoming event
    completes it, never on an older completion. Returns the matched chain or
    None. Fixes the lab's matcher, which ignored the same-field tuple on
    later stages and anchored windows on wall-clock time.
    """
    if not steps:
        return None
    first = steps[0]
    same = list(first.get("same") or [])
    stage1 = [e for e in window if match_simple(e, first)]
    groups: dict[tuple, list[dict]] = {}
    for evt in stage1:
        groups.setdefault(_tuple_key(evt, same) if same else (), []).append(evt)

    for key, chain1 in groups.items():
        if first.get("count_gte") and len(chain1) < int(first["count_gte"]):
            continue
        ordered1 = sorted(chain1, key=_ts)
        chain = list(ordered1)
        cursor = max(_ts(e) for e in ordered1)
        matched = True
        last_step = len(steps) - 1
        for idx, step in enumerate(steps[1:], start=1):
            span = int(step.get("window_s", first.get("window_s", 120)))
            hit = None
            for cand in window:
                t = _ts(cand)
                if t < cursor or t > cursor + timedelta(seconds=span):
                    continue
                if not match_simple(cand, step):
                    continue
                if same and _tuple_key(cand, same) != key:
                    continue
                if trigger is not None and idx == last_step and cand is not trigger:
                    continue
                hit = cand  # keep the latest qualifying event
            if hit is None:
                matched = False
                break
            chain.append(hit)
            cursor = _ts(hit)
        if matched:
            return {"tuple": key, "events": chain}
    return None


def rule_match(rule: dict, window: list[dict], evt: Optional[dict] = None) -> Optional[dict]:
    """Evaluate one rule; returns match info (chain/events) or None.

    all/any conditions fire on the trigger event (the newest one when None);
    sequence rules correlate over the sliding window.
    """
    detect = rule.get("detect") or {}
    if "sequence" in detect:
        steps = detect["sequence"]
        if isinstance(steps, list) and len(steps) >= 2:
            return eval_sequence(window, steps, trigger=evt)
        return None
    if evt is None:
        return None
    if "all" in detect:
        conds = detect["all"]
        if isinstance(conds, list) and conds and all(match_simple(evt, c) for c in conds):
            return {"events": [evt]}
        return None
    if "any" in detect:
        conds = detect["any"]
        if isinstance(conds, list) and any(match_simple(evt, c) for c in conds):
            return {"events": [evt]}
        return None
    return None


# ---------------------------------------------------------------------------
# Noise control: suppressions + allowlist
# ---------------------------------------------------------------------------
def _expired(entry: dict) -> bool:
    expires = str(entry.get("expires") or "").strip()
    if not expires:
        return False
    today = datetime.now(timezone.utc).date().isoformat()
    try:
        return bool(expires) and expires < today
    except ValueError:
        return False


def suppressed(evt: dict, extra: Optional[list[dict]] = None) -> bool:
    """True when the event matches an active suppression entry (file or runtime)."""
    entries = list(SUPPRESS) + list(extra or [])
    for entry in entries:
        if _expired(entry):
            continue
        when = entry.get("when") or {}
        if when and all(str(_evt_value(evt, k)) == str(v)
                        for k, v in when.items() if _evt_value(evt, k) is not None):
            return True
    return False


def allowlisted(evt: dict) -> bool:
    src = evt.get("source.ip")
    if not src or not ALLOW_NETS:
        return False
    try:
        addr = ipaddress.ip_address(str(src))
    except ValueError:
        return False
    return any(addr in net for net in ALLOW_NETS)


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------
def tactic_name(tactic_id: str) -> str:
    return TACTIC_NAMES.get(tactic_id, tactic_id)


def technique_name(technique_id: str) -> str:
    return TECHNIQUE_NAMES.get(technique_id, technique_id)


def score_for(severity: str, ioc_count: int = 0, occurrences: int = 1) -> int:
    base = SEV_SCORE.get(str(severity).lower(), 30)
    ioc_bonus = min(10, 3 * max(0, ioc_count))
    repeat_bonus = min(5, max(0, occurrences - 1) * 2)
    return min(100, base + ioc_bonus + repeat_bonus)
