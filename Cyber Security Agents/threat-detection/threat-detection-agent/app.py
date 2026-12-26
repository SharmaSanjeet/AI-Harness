"""ThreatLens — Cyber Threat Detection Agent.

FastAPI service: multi-format log ingestion (JSON / CEF / syslog), ECS-like
normalization, Sigma-like rule + anomaly detection with MITRE ATT&CK tags
and IOC extraction, a scored alert queue with triage lifecycle and audit
trail, KQL-lite search, toy enrichment, playbooks and STIX 2.1 export.
The lab handout's endpoints (/ingest, /alerts, /suppress, /enrich/ioc,
/playbook/{id}, /search) are all here — the persistence, dedup, triage
workflow, SSE live feed and dashboard around them make it a product
rather than a notebook.

Authored by Sanjeet Sharma (CISSP)
https://www.linkedin.com/in/sanjeet-sharma-cissp-17b68570/
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

import anomaly
import detect
import enrich
import normalize
import rules
import search as kql_search
import seed as seeder
import store

VERSION = "1.0.0"
STATIC_DIR = Path(__file__).resolve().parent / "static"
WINDOW_SIZE = int(os.getenv("TL_WINDOW_SIZE", "400"))
SEED_ON_EMPTY = os.getenv("TL_SEED_ON_EMPTY", "true").lower() != "false"
ENABLE_ADMIN_RESET = os.getenv("ENABLE_ADMIN_RESET", "true").lower() != "false"
VALID_STATUSES = {"new", "acknowledged", "closed"}
STARTED_AT = datetime.now(timezone.utc)

WINDOW: list[dict] = []
_counters = {"suppressed": 0, "allowlisted": 0, "ingested": 0}


def _boot() -> None:
    global WINDOW
    store.init_db()
    rules.reload_all()
    if store.count_events() == 0 and SEED_ON_EMPTY:
        seeder.seed_from_file()
    WINDOW = store.recent_events(WINDOW_SIZE)
    for evt in WINDOW:  # warm the anomaly trackers from persisted history
        anomaly.track(evt)


@asynccontextmanager
async def lifespan(_: FastAPI):
    _boot()
    yield


app = FastAPI(
    title="ThreatLens — Cyber Threat Detection Agent",
    version=VERSION,
    description="Mini-SIEM detection agent: multi-format ingestion, ECS-like normalization, "
                "Sigma-like rules + behavioral anomalies, scored alerts with MITRE ATT&CK "
                "tags and IOCs, triage workflow with audit trail, KQL-lite search and "
                "STIX 2.1 export. Authored by Sanjeet Sharma (CISSP).",
    lifespan=lifespan,
)


def _append_window(evt: dict) -> None:
    WINDOW.append(evt)
    del WINDOW[:-WINDOW_SIZE]


def _ingest_records(records: list[dict]) -> dict:
    out = {"ingested": 0, "new_alerts": [], "suppressed": 0, "allowlisted": 0,
           "dedup_updates": 0}
    for raw in records:
        evt = normalize.to_ecs(raw)
        store.add_event(evt)
        _append_window(evt)
        out["ingested"] += 1
        result = detect.process_event(evt, WINDOW)
        out["new_alerts"].extend(result["new_alerts"])
        out["suppressed"] += result["suppressed"]
        out["allowlisted"] += result["allowlisted"]
        out["dedup_updates"] += result["dedup_updates"]
    _counters["ingested"] += out["ingested"]
    _counters["suppressed"] += out["suppressed"]
    _counters["allowlisted"] += out["allowlisted"]
    return out


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------
class IngestIn(BaseModel):
    record: Optional[dict] = None
    records: Optional[list[dict]] = None
    raw: Optional[str] = None
    lines: Optional[list[str]] = None


class NormalizeIn(BaseModel):
    record: Optional[dict] = None
    raw: Optional[str] = None


class SearchIn(BaseModel):
    query: str
    limit: int = Field(default=100, ge=1, le=1000)
    scan: int = Field(default=5000, ge=1, le=50000)


class SuppressIn(BaseModel):
    when: dict[str, str]
    reason: str = ""
    expires: Optional[str] = None


class StatusIn(BaseModel):
    status: str
    actor: str = "analyst"
    note: str = ""


class EnrichIn(BaseModel):
    ip: list[str] = []
    domain: list[str] = []
    url: list[str] = []
    sha256: list[str] = []


# ---------------------------------------------------------------------------
# Ingestion & normalization
# ---------------------------------------------------------------------------
@app.post("/ingest")
def ingest_api(req: IngestIn) -> dict:
    """Accept raw logs as JSON record(s) or raw CEF/syslog text; auto-detects format."""
    raw_lines: list[str] = []
    if req.record is not None:
        return _ingest_records([req.record])
    if req.records:
        if len(req.records) > 1000:
            raise HTTPException(413, "batch too large — max 1000 records per call")
        return _ingest_records(req.records)
    if req.raw:
        raw_lines = [req.raw]
    elif req.lines:
        raw_lines = req.lines
    else:
        raise HTTPException(422, "provide record, records, raw or lines")

    parsed: list[dict] = []
    errors: list[dict] = []
    formats: dict[str, int] = {}
    for i, line in enumerate(raw_lines):
        evt, fmt = normalize.normalize_line(line)
        formats[fmt] = formats.get(fmt, 0) + 1
        if evt is None:
            errors.append({"index": i, "format": fmt, "error": "unparseable line"})
            continue
        parsed.append(evt)
    if not parsed and errors:
        raise HTTPException(422, {"detail": "no parseable lines", "errors": errors})
    result = _ingest_records(parsed)
    result["errors"] = errors
    result["formats"] = formats
    return {"ok": True, **result, "events_window": len(WINDOW)}


@app.post("/normalize")
def normalize_api(req: NormalizeIn) -> dict:
    """Utility: normalize one record/raw line to the ECS-like shape without storing it."""
    if req.record is not None:
        return {"format": "json", "ecs": normalize.to_ecs(req.record)}
    if req.raw:
        evt, fmt = normalize.normalize_line(req.raw)
        if evt is None:
            raise HTTPException(422, f"unparseable input (detected: {fmt})")
        return {"format": fmt, "ecs": evt, "iocs": normalize.extract_iocs(
            [evt.get("url.full"), evt.get("dns.question.name"), evt.get("message")])}
    raise HTTPException(422, "provide record or raw")


@app.post("/detect/run")
def detect_run_api() -> dict:
    """Re-run rule + anomaly evaluation across the current sliding window."""
    return detect.run_sweep(WINDOW)


# ---------------------------------------------------------------------------
# Alerts & triage
# ---------------------------------------------------------------------------
@app.get("/alerts")
def alerts_api(severity: Optional[str] = None, status: Optional[str] = None,
               limit: int = Query(default=100, ge=1, le=500)) -> list[dict]:
    return store.list_alerts(severity, status, limit)


@app.get("/alerts/{aid}")
def alert_detail(aid: str) -> dict:
    alert = store.get_alert(aid)
    if not alert:
        raise HTTPException(404, f"alert {aid} not found")
    alert["enrichment"] = enrich.enrich_ioc(alert.get("iocs", {}))
    alert["playbook"] = enrich.playbook_for(alert["rule_id"])
    alert["audit"] = store.list_audit(limit=20, alert_id=aid)
    return alert


@app.patch("/alerts/{aid}/status")
def alert_status(aid: str, req: StatusIn) -> dict:
    if req.status not in VALID_STATUSES:
        raise HTTPException(422, f"status must be one of {sorted(VALID_STATUSES)}")
    updated = store.update_alert(aid, lambda a: a.update(status=req.status))
    if not updated:
        raise HTTPException(404, f"alert {aid} not found")
    store.append_audit(req.actor, f"STATUS_{req.status.upper()}", aid,
                       req.note or f"status set to {req.status}")
    return {"ok": True, "id": aid, "status": req.status}


@app.get("/alerts/{aid}/stix")
def alert_stix(aid: str) -> Response:
    alert = store.get_alert(aid)
    if not alert:
        raise HTTPException(404, f"alert {aid} not found")
    bundle = _stix_bundle(alert)
    return Response(
        content=json.dumps(bundle, indent=2),
        media_type="application/stix+json; version=2.1",
        headers={"Content-Disposition": f'attachment; filename="threatlens-{aid}-stix.json"'})


def _stix_bundle(alert: dict) -> dict:
    ns = uuid.uuid5(uuid.NAMESPACE_URL, f"threatlens/{alert['id']}")
    created = alert.get("created_at", datetime.now(timezone.utc).isoformat())
    identity_uuid = uuid.uuid5(ns, "identity")
    objects = [{
        "type": "identity", "spec_version": "2.1",
        "id": f"identity--{identity_uuid}",
        "created": created, "modified": created,
        "name": "ThreatLens (AI Harness — Cyber Threat Detection Agent)",
        "identity_class": "system",
    }]
    kind_patterns = [
        ("ip", lambda v: f"[ipv4-addr:value = '{v}']"),
        ("domain", lambda v: f"[domain-name:value = '{v}']"),
        ("url", lambda v: f"[url:value = '{v}']"),
        ("sha256", lambda v: f"[file:hashes.'SHA-256' = '{v}']"),
        ("email", lambda v: f"[email-addr:value = '{v}']"),
    ]
    for kind, pattern_for in kind_patterns:
        for value in alert.get("iocs", {}).get(kind, []):
            ind_uuid = uuid.uuid5(ns, f"{kind}/{value}")
            objects.append({
                "type": "indicator", "spec_version": "2.1",
                "id": f"indicator--{ind_uuid}",
                "created": created, "modified": alert.get("updated_at", created),
                "name": f"{kind}: {value}",
                "pattern": pattern_for(value),
                "pattern_type": "stix",
                "valid_from": created,
                "labels": ["malicious-activity"],
                "confidence": min(100, int(alert.get("score", 50))),
                "custom_properties": {
                    "x_threatlens_alert_id": alert["id"],
                    "x_threatlens_rule_id": alert.get("rule_id"),
                },
            })
    return {
        "type": "bundle", "id": f"bundle--{uuid.uuid5(ns, 'bundle')}",
        "objects": objects,
    }


# ---------------------------------------------------------------------------
# Noise control
# ---------------------------------------------------------------------------
@app.get("/suppress")
def suppress_list() -> list[dict]:
    return store.list_suppressions()


@app.post("/suppress")
def suppress_add(req: SuppressIn) -> dict:
    entry = store.add_suppression(req.when, req.reason, req.expires)
    store.append_audit("analyst", "SUPPRESSION_ADDED", None,
                       f"when={req.when} reason={req.reason or '-'}")
    return entry


@app.delete("/suppress/{sid}")
def suppress_delete(sid: str) -> dict:
    if not store.delete_suppression(sid):
        raise HTTPException(404, f"suppression {sid} not found")
    store.append_audit("analyst", "SUPPRESSION_REMOVED", None, f"id={sid}")
    return {"ok": True, "id": sid}


# ---------------------------------------------------------------------------
# Enrichment, playbooks
# ---------------------------------------------------------------------------
@app.get("/enrich/ioc")
def enrich_api(ioc: str = Query(..., description="a single IP, domain, URL or hash")) -> dict:
    iocs = normalize.extract_iocs([ioc])
    if not iocs:
        raise HTTPException(422, "no IOC recognized in input")
    return enrich.enrich_ioc(iocs)


@app.post("/enrich/ioc")
def enrich_batch(req: EnrichIn) -> dict:
    return enrich.enrich_ioc(req.model_dump())


@app.get("/playbook/{rule_id}")
def playbook_api(rule_id: str) -> dict:
    return enrich.playbook_for(rule_id)


# ---------------------------------------------------------------------------
# Search & events
# ---------------------------------------------------------------------------
@app.post("/search")
def search_api(req: SearchIn) -> dict:
    rows = store.recent_events(req.scan)
    hits = kql_search.kql(req.query, rows)
    return {"query": req.query, "total": len(hits), "hits": hits[:req.limit]}


@app.get("/events/recent")
def events_recent(limit: int = Query(default=50, ge=1, le=500)) -> list[dict]:
    return store.recent_events(limit)


@app.get("/audit")
def audit_api(limit: int = Query(default=50, ge=1, le=200)) -> list[dict]:
    """Append-only audit trail (detections, triage actions, suppression changes, reseeds)."""
    return store.list_audit(limit=limit)


# ---------------------------------------------------------------------------
# Rules, risk, stats, health
# ---------------------------------------------------------------------------
@app.get("/rules")
def rules_api() -> dict:
    return {
        "rules": [{k: r[k] for k in ("id", "title", "description", "severity", "tactics",
                                     "techniques", "detect", "ignore_allowlist") if k in r}
                  for r in rules.RULES],
        "allow_ip": rules.ALLOW_IP,
    }


@app.post("/rules/reload")
def rules_reload() -> dict:
    reloaded = rules.reload_all()
    return {"ok": True, **reloaded}


@app.get("/risk")
def risk_api() -> list[dict]:
    """Entity risk ledger: open alerts per source IP, risk = max score + 5 per extra open case."""
    by_entity: dict[str, list[dict]] = {}
    for alert in store.list_alerts(limit=500):
        if alert.get("status") == "closed":
            continue
        by_entity.setdefault(str(alert.get("entity")), []).append(alert)
    ledger = []
    for entity, alerts in by_entity.items():
        max_score = max(int(a.get("score", 0)) for a in alerts)
        risk = min(100, max_score + 5 * (len(alerts) - 1))
        worst = max(alerts, key=lambda a: int(a.get("score", 0)))
        ledger.append({
            "entity": entity, "risk": risk, "open_alerts": len(alerts),
            "rules": sorted({a["rule_id"] for a in alerts}),
            "worst_severity": worst.get("severity"),
            "last_seen": max(a.get("updated_at", "") for a in alerts),
        })
    ledger.sort(key=lambda x: (-x["risk"], x["entity"]))
    return ledger


@app.get("/stats")
def stats_api() -> dict:
    counts = store.count_alerts()
    return {
        "events": store.count_events(),
        "window": len(WINDOW),
        "alerts": counts,
        "session": {"ingested": _counters["ingested"],
                    "suppressed": _counters["suppressed"],
                    "allowlisted": _counters["allowlisted"]},
        "rules_loaded": len(rules.RULES),
        "allow_ip": rules.ALLOW_IP,
        "uptime_s": int((datetime.now(timezone.utc) - STARTED_AT).total_seconds()),
        "version": VERSION,
    }


@app.get("/health")
def health_api() -> dict:
    healthy = True
    try:
        store.count_events()
    except Exception:
        healthy = False
    return {"status": "ok" if healthy else "degraded", "version": VERSION,
            "rules": len(rules.RULES), "window": len(WINDOW),
            "author": "Sanjeet Sharma (CISSP)"}


# ---------------------------------------------------------------------------
# Live alert stream (SSE)
# ---------------------------------------------------------------------------
@app.get("/stream/alerts")
async def stream_alerts() -> StreamingResponse:
    async def gen():
        last = store.latest_alert_id()
        yield f"event: hello\ndata: {json.dumps({'last': last, 'version': VERSION})}\n\n"
        heartbeat = 0
        while True:
            await asyncio.sleep(1.2)
            try:
                fresh = await asyncio.to_thread(store.alerts_since, last)
            except Exception:
                fresh = []
            for alert in fresh:
                last = alert["id"]
                payload = json.dumps({k: alert.get(k) for k in (
                    "id", "rule_id", "title", "severity", "score", "status",
                    "entity", "summary", "occurrences", "created_at")})
                yield f"event: alert\ndata: {payload}\n\n"
            heartbeat += 1
            if heartbeat >= 12:  # keep connections alive through proxies
                yield ": heartbeat\n\n"
                heartbeat = 0

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------------------
# Dashboard & admin
# ---------------------------------------------------------------------------
@app.get("/")
def dashboard() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.post("/admin/reset")
def admin_reset() -> dict:
    if not ENABLE_ADMIN_RESET:
        raise HTTPException(403, "admin reset is disabled (ENABLE_ADMIN_RESET=false)")
    counters = seeder.reseed()
    WINDOW.clear()
    WINDOW.extend(store.recent_events(WINDOW_SIZE))
    for evt in WINDOW:
        anomaly.track(evt)
    _counters.update({"suppressed": counters["suppressed"],
                      "allowlisted": counters["allowlisted"],
                      "ingested": counters["events"]})
    store.append_audit("system", "DEMO_RESEED", None,
                       f"replayed {counters['events']} sample events")
    return {"ok": True, **{k: (v if not isinstance(v, list) else len(v))
                           for k, v in counters.items()}}
