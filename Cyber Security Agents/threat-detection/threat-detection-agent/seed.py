"""ThreatLens — Cyber Threat Detection Agent.

Demo seeder: replays data/logs/samples.jsonl through the real pipeline
(normalize → store → window → rules → anomalies) so a fresh install boots
with a populated alert queue. The guarded /admin/reset endpoint reseeds
the same way.

Authored by Sanjeet Sharma (CISSP)
https://www.linkedin.com/in/sanjeet-sharma-cissp-17b68570/
"""
from __future__ import annotations

import json
from pathlib import Path

import anomaly
import detect
import normalize
import rules
import store

SAMPLE_FILE = Path(__file__).resolve().parent / "data" / "logs" / "samples.jsonl"


def seed_from_file(path: Path = SAMPLE_FILE) -> dict:
    """Replay a JSONL sample file through the full detection pipeline."""
    window: list[dict] = store.recent_events(400)
    counters = {"events": 0, "new_alerts": [], "suppressed": 0, "allowlisted": 0}
    if not path.exists():
        return counters
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            evt = normalize.to_ecs(raw)
            store.add_event(evt)
            window.append(evt)
            del window[:-400]
            counters["events"] += 1
            result = detect.process_event(evt, window)
            counters["new_alerts"].extend(result["new_alerts"])
            counters["suppressed"] += result["suppressed"]
            counters["allowlisted"] += result["allowlisted"]
    return counters


def reseed() -> dict:
    """Wipe all state, reload rule packs and replay the sample dataset."""
    store.reset_all()
    anomaly.reset_trackers()
    rules.reload_all()
    return seed_from_file()
