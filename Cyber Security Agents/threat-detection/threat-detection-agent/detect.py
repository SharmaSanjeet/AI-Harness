"""ThreatLens — Cyber Threat Detection Agent.

Detection orchestrator: feeds events to the anomaly trackers, evaluates
Sigma-like rules over the sliding window, applies suppression + allowlist
noise control, extracts IOCs, scores alerts, deduplicates by fingerprint
(repeat hits bump the occurrence count and append to the case timeline
instead of spawning duplicate alerts).

Authored by Sanjeet Sharma (CISSP)
https://www.linkedin.com/in/sanjeet-sharma-cissp-17b68570/
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from typing import Optional

import anomaly
import normalize
import rules
import store

DEDUP_WINDOW_S = int(os.getenv("TL_DEDUP_WINDOW_S", "600"))
MAX_TIMELINE_EVENTS = int(os.getenv("TL_MAX_TIMELINE_EVENTS", "60"))

# anomaly detector metadata -> alert shape
ANOM_RULES = {
    "fail_spike": {
        "rule_id": "ANOM_AUTH_FAIL_SPIKE", "title": "Auth failure rate spike",
        "severity": "medium", "tactics": ["TA0006"], "techniques": ["T1110"],
        "summary": lambda h: f"{h['count']} auth_fail events in {h['window_s']}s from {h['entity']} "
                             f"(threshold {h['threshold']})",
    },
    "sweep": {
        "rule_id": "ANOM_TARGET_SWEEP", "title": "Multi-target connection sweep",
        "severity": "high", "tactics": ["TA0007"], "techniques": ["T1046"],
        "summary": lambda h: f"{h['count']} distinct destinations contacted in {h['window_s']}s "
                             f"from {h['entity']} (threshold {h['threshold']})",
    },
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _evt_ts(evt: dict) -> datetime:
    try:
        return datetime.fromisoformat(str(evt["@timestamp"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return _now()


def _fingerprint(rule_id: str, key) -> str:
    material = rule_id + "|" + "|".join(str(part) for part in (key or ["?"]))
    return hashlib.sha1(material.encode("utf-8")).hexdigest()[:16]


def _event_sig(e: dict) -> str:
    """Stable content signature for timeline dedup (object identity breaks across
    store round-trips, since every json.loads returns fresh dicts)."""
    return json.dumps(e, sort_keys=True, default=str)


def _chain_events(match: Optional[dict], evt: dict) -> list[dict]:
    events = list(match.get("events") or []) if match else []
    if not events:
        events = [evt]
    elif evt not in events:
        events.append(evt)
    seen, ordered = set(), []
    for e in sorted(events, key=_evt_ts):
        sig = _event_sig(e)
        if sig in seen:
            continue
        seen.add(sig)
        ordered.append(e)
    return ordered[:MAX_TIMELINE_EVENTS]


def _build_alert(rule_id: str, title: str, severity: str, tactics: list, techniques: list,
                 summary: str, entity: str, events: list[dict], key) -> dict:
    iocs = normalize.extract_iocs([
        e.get("url.full") or e.get("dns.question.name") or e.get("message") for e in events])
    score = rules.score_for(severity, ioc_count=sum(len(v) for v in iocs.values()))
    return {
        "rule_id": rule_id, "title": title, "severity": severity, "score": score,
        "status": "new", "entity": entity, "summary": summary,
        "tactics": [f"{t} · {rules.tactic_name(t)}" for t in tactics],
        "techniques": [f"{t} · {rules.technique_name(t)}" for t in techniques],
        "iocs": iocs, "events": events,
        "fingerprint": _fingerprint(rule_id, key),
        "occurrences": 1,
    }


def _emit(alert: dict, bump: bool = True) -> tuple[dict, str]:
    """Insert or dedupe an alert. Returns (alert, action) with action created|updated.

    bump=False (sweep re-runs) refreshes the existing case without inflating
    the occurrence counter — re-detection is idempotent.
    """
    existing = store.find_open_fingerprint(alert["fingerprint"], DEDUP_WINDOW_S)
    if existing:
        def mutate(a: dict) -> None:
            if bump:
                a["occurrences"] = int(a.get("occurrences", 1)) + 1
                a["score"] = max(int(a.get("score", 0)),
                                 rules.score_for(alert["severity"],
                                                 sum(len(v) for v in alert.get("iocs", {}).values()),
                                                 a["occurrences"]))
            merged = {_event_sig(e): e for e in a.get("events", [])}
            for e in alert.get("events", []):
                merged.setdefault(_event_sig(e), e)
            a["events"] = list(merged.values())[-MAX_TIMELINE_EVENTS:]
            if bump:
                a["summary"] = alert["summary"]  # newest evidence describes the case
        updated = store.update_alert(existing["id"], mutate)
        return updated, "updated"

    created = store.insert_alert(alert)
    return created, "created"


def _run_rules(evt: dict, window: list[dict], bump: bool = True) -> tuple[list[str], int]:
    created_ids, updated = [], 0
    allowlisted = rules.allowlisted(evt)
    for rule in rules.RULES:
        if allowlisted and not rule.get("ignore_allowlist"):
            continue
        match = rules.rule_match(rule, window, evt)
        if not match:
            continue
        chain = _chain_events(match, evt)
        tup = match.get("tuple") or ()
        entity = str(tup[0]) if tup and tup[0] not in ("", "None") \
            else str(evt.get("source.ip") or evt.get("user.name") or "unknown")
        key = list(tup) if tup else [entity]
        alert = _build_alert(
            str(rule["id"]), str(rule.get("title", rule["id"])),
            str(rule.get("severity", "medium")),
            list(rule.get("tactics") or []), list(rule.get("techniques") or []),
            f"Matched {rule['id']} — {rule.get('title', '')} on "
            f"{evt.get('event.action')} from {entity}",
            entity, chain, key)
        doc, action = _emit(alert, bump=bump)
        if action == "created":
            created_ids.append(doc["id"])
        else:
            updated += 1
    return created_ids, updated


def _run_anomalies(evt: dict, bump: bool = True) -> tuple[list[str], int]:
    created_ids, updated = [], 0
    evt_time = _evt_ts(evt)
    for kind, detector in (("fail_spike", anomaly.detect_fail_spikes),
                           ("sweep", anomaly.detect_sweeps)):
        meta = ANOM_RULES[kind]
        for hit in detector(now=evt_time):
            if hit["entity"] != evt.get("source.ip"):
                continue
            alert = _build_alert(
                meta["rule_id"], meta["title"], meta["severity"],
                meta["tactics"], meta["techniques"], meta["summary"](hit),
                hit["entity"], [evt], [hit["entity"]])
            iocs = dict(alert.get("iocs") or {})
            iocs.setdefault("ip", [])
            if hit["entity"] not in iocs["ip"]:
                iocs["ip"] = sorted(iocs["ip"] + [hit["entity"]])
            alert["iocs"] = iocs
            doc, action = _emit(alert, bump=bump)
            if action == "created":
                created_ids.append(doc["id"])
            else:
                updated += 1
    return created_ids, updated


def _runtime_suppressions() -> list[dict]:
    """Analyst-added suppression entries (persisted in the store) as matchable dicts."""
    return [{"id": s["id"], "when": s.get("when") or {}, "reason": s.get("reason"),
             "expires": s.get("expires")}
            for s in store.list_suppressions() if s.get("source") == "runtime"]


def process_event(evt: dict, window: list[dict], track: bool = True,
                  run_anomaly: bool = True, bump: bool = True) -> dict:
    """Run the full pipeline for one event. Returns counters + created alert ids.

    bump=False (sweep re-runs) refreshes open cases without inflating occurrences —
    running detection twice must not inflate case counts.
    """
    result = {"new_alerts": [], "suppressed": 0, "allowlisted": 0, "dedup_updates": 0}

    if rules.suppressed(evt, extra=_runtime_suppressions()):
        result["suppressed"] = 1
        return result

    if track:
        anomaly.track(evt)

    ids, updates = _run_rules(evt, window, bump=bump)
    result["new_alerts"].extend(ids)
    result["dedup_updates"] += updates

    if run_anomaly:
        ids, updates = _run_anomalies(evt, bump=bump)
        result["new_alerts"].extend(ids)
        result["dedup_updates"] += updates

    if rules.allowlisted(evt) and not result["new_alerts"]:
        result["allowlisted"] = 1

    return result


def run_sweep(window: list[dict]) -> dict:
    """Re-evaluate all rules across the window, then one anomaly pass (detect/run)."""
    created, dedup_updates = 0, 0
    for evt in window:
        result = process_event(evt, window, track=False, run_anomaly=False, bump=False)
        created += len(result["new_alerts"])
        dedup_updates += result["dedup_updates"]

    if window:
        now = max(_evt_ts(e) for e in window)
        for kind, detector in (("fail_spike", anomaly.detect_fail_spikes),
                               ("sweep", anomaly.detect_sweeps)):
            meta = ANOM_RULES[kind]
            for hit in detector(now=now):
                alert = _build_alert(
                    meta["rule_id"], meta["title"], meta["severity"],
                    meta["tactics"], meta["techniques"], meta["summary"](hit),
                    hit["entity"], [window[-1]], [hit["entity"]])
                doc, action = _emit(alert, bump=False)
                if action == "created":
                    created += 1
                else:
                    dedup_updates += 1
    return {"window": len(window), "new_alerts": created, "dedup_updates": dedup_updates}
