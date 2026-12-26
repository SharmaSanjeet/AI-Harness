"""ThreatLens — Cyber Threat Detection Agent.

Behavioral anomaly detectors over the sliding event window: auth-failure
rate spikes per source IP and multi-target connection sweeps. All windows
anchor on event timestamps (not wall-clock), so replayed sample data and
generated scenarios fire identically.

Authored by Sanjeet Sharma (CISSP)
https://www.linkedin.com/in/sanjeet-sharma-cissp-17b68570/
"""
from __future__ import annotations

import os
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

# Connection-ish actions that count toward a target sweep.
SWEEP_ACTIONS = {"tcp_conn", "http_get", "dns_query", "smb_login_fail"}

FAIL_TRACK: dict[str, deque] = defaultdict(lambda: deque(maxlen=500))
SWEEP_TRACK: dict[str, deque] = defaultdict(lambda: deque(maxlen=500))


def _parse_ts(evt: dict) -> datetime:
    try:
        return datetime.fromisoformat(str(evt["@timestamp"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return datetime.now(timezone.utc)


def track(evt: dict) -> None:
    """Feed the per-entity anomaly windows with one normalized event."""
    src = evt.get("source.ip")
    if not src:
        return
    action = str(evt.get("event.action") or "")
    ts = _parse_ts(evt)
    if action == "auth_fail":
        FAIL_TRACK[src].append((ts, action))
    if action in SWEEP_ACTIONS:
        dst = evt.get("destination.ip")
        if dst:
            SWEEP_TRACK[src].append((ts, dst))


def _recent(track_map: dict[str, deque], entity: str, window_s: int, now: datetime) -> list:
    window = track_map.get(entity)
    if not window:
        return []
    floor = now - timedelta(seconds=window_s)
    return [item for item in window if item[0] >= floor]


def detect_fail_spikes(now: datetime | None = None, window_s: int | None = None,
                       spike: int | None = None) -> list[dict]:
    """Source IPs with an auth-failure rate above threshold inside the window."""
    window_s = int(window_s or os.getenv("TL_ANOM_SPIKE_WINDOW_S", "120"))
    spike = int(spike or os.getenv("TL_ANOM_FAIL_SPIKE", "6"))
    now = now or datetime.now(timezone.utc)
    hits = []
    for entity in list(FAIL_TRACK.keys()):
        recent = [item for item in _recent(FAIL_TRACK, entity, window_s, now)
                  if item[1] == "auth_fail"]
        if len(recent) >= spike:
            hits.append({"entity": entity, "count": len(recent),
                         "action": "auth_fail", "window_s": window_s, "threshold": spike})
    return hits


def detect_sweeps(now: datetime | None = None, window_s: int | None = None,
                  min_targets: int | None = None) -> list[dict]:
    """Source IPs touching too many distinct destinations inside the window."""
    window_s = int(window_s or os.getenv("TL_SWEEP_WINDOW_S", "120"))
    min_targets = int(min_targets or os.getenv("TL_SWEEP_MIN_TARGETS", "8"))
    now = now or datetime.now(timezone.utc)
    hits = []
    for entity in list(SWEEP_TRACK.keys()):
        recent = _recent(SWEEP_TRACK, entity, window_s, now)
        targets = {item[1] for item in recent}
        if len(targets) >= min_targets:
            hits.append({"entity": entity, "count": len(targets), "targets": sorted(targets),
                         "action": "distinct_dst_sweep", "window_s": window_s,
                         "threshold": min_targets})
    return hits


def reset_trackers() -> None:
    FAIL_TRACK.clear()
    SWEEP_TRACK.clear()
