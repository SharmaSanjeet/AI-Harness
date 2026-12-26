"""ThreatLens — Cyber Threat Detection Agent.

Persistence layer: a single SQLite database (WAL mode) holding the
normalized event stream, the alert queue with full case timelines,
an append-only audit trail and runtime suppression rules. Replaces the
lab's in-memory deques so alerts, triage state and audit history survive
restarts.

Authored by Sanjeet Sharma (CISSP)
https://www.linkedin.com/in/sanjeet-sharma-cissp-17b68570/
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import normalize

DB_PATH = Path(os.getenv("TL_DB_PATH", "./threatlens.db"))
MAX_EVENTS = int(os.getenv("TL_MAX_EVENTS", "100000"))

_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def init_db() -> None:
    """Create the schema and open the WAL connection."""
    global _conn
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    _conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.execute("PRAGMA journal_mode=WAL")
    with _lock, _conn:
        _conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                source_ip TEXT,
                user_name TEXT,
                action TEXT,
                json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts);
            CREATE INDEX IF NOT EXISTS idx_events_action ON events (action);
            CREATE TABLE IF NOT EXISTS alerts (
                id TEXT PRIMARY KEY,
                rule_id TEXT NOT NULL,
                severity TEXT NOT NULL,
                score INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'new',
                entity TEXT,
                fingerprint TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_alerts_fp ON alerts (fingerprint);
            CREATE INDEX IF NOT EXISTS idx_alerts_status ON alerts (status);
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                alert_id TEXT,
                detail TEXT
            );
            CREATE TABLE IF NOT EXISTS suppressions (
                id TEXT PRIMARY KEY,
                when_json TEXT NOT NULL,
                reason TEXT,
                expires TEXT,
                source TEXT NOT NULL DEFAULT 'runtime',
                created_at TEXT NOT NULL
            );
            """
        )


def _check() -> sqlite3.Connection:
    if _conn is None:
        raise RuntimeError("store not initialized — call init_db() first")
    return _conn


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------
def add_event(evt: dict) -> dict:
    conn = _check()
    with _lock, conn:
        conn.execute(
            "INSERT INTO events (ts, source_ip, user_name, action, json) VALUES (?,?,?,?,?)",
            (evt.get("@timestamp", ""), evt.get("source.ip"), evt.get("user.name"),
             evt.get("event.action"), json.dumps(evt)),
        )
        _prune_locked(conn)
    return evt


def _prune_locked(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT MAX(id) AS m FROM events").fetchone()
    max_id = row["m"] or 0
    if max_id > MAX_EVENTS:
        conn.execute("DELETE FROM events WHERE id <= ?", (max_id - MAX_EVENTS,))


def recent_events(n: int = 400) -> list[dict]:
    conn = _check()
    with _lock:
        rows = conn.execute("SELECT json FROM events ORDER BY id DESC LIMIT ?", (n,)).fetchall()
    return [json.loads(r["json"]) for r in reversed(rows)]


def count_events() -> int:
    conn = _check()
    with _lock:
        return conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"]


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------
def _next_alert_id(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT COUNT(*) AS c FROM alerts").fetchone()
    n = int(row["c"])
    # ids keep increasing even if alerts were purged
    row2 = conn.execute("SELECT MAX(CAST(SUBSTR(id, 2) AS INTEGER)) AS m FROM alerts").fetchone()
    m = row2["m"] or 0
    return f"A{max(n, m) + 1:06d}"


def insert_alert(alert: dict) -> dict:
    conn = _check()
    now = _now_iso()
    with _lock, conn:
        alert = dict(alert)
        alert["id"] = _next_alert_id(conn)
        alert["created_at"] = now
        alert["updated_at"] = now
        alert.setdefault("status", "new")
        alert.setdefault("occurrences", 1)
        alert.setdefault("events", [])
        conn.execute(
            "INSERT INTO alerts (id, rule_id, severity, score, status, entity, fingerprint,"
            " created_at, updated_at, json) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (alert["id"], alert["rule_id"], alert["severity"], int(alert.get("score", 0)),
             alert["status"], alert.get("entity"), alert["fingerprint"],
             now, now, json.dumps(alert)),
        )
    append_audit("engine", "ALERT_CREATED", alert["id"], f"{alert['rule_id']} — {alert.get('title')}")
    return alert


def update_alert(aid: str, mutate) -> Optional[dict]:
    """Load the alert JSON, apply mutate(dict) in place, persist it back."""
    conn = _check()
    with _lock, conn:
        row = conn.execute("SELECT json FROM alerts WHERE id = ?", (aid,)).fetchone()
        if not row:
            return None
        alert = json.loads(row["json"])
        mutate(alert)
        alert["updated_at"] = _now_iso()
        conn.execute(
            "UPDATE alerts SET score = ?, status = ?, updated_at = ?, json = ? WHERE id = ?",
            (int(alert.get("score", 0)), alert.get("status", "new"),
             alert["updated_at"], json.dumps(alert), aid),
        )
    return alert


def get_alert(aid: str) -> Optional[dict]:
    conn = _check()
    with _lock:
        row = conn.execute("SELECT json FROM alerts WHERE id = ?", (aid,)).fetchone()
    return json.loads(row["json"]) if row else None


def find_open_fingerprint(fingerprint: str, dedup_window_s: int) -> Optional[dict]:
    """Most recent non-closed alert with this fingerprint inside the dedup window."""
    conn = _check()
    cutoff = datetime.fromisoformat(
        datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    ).timestamp() - dedup_window_s
    with _lock:
        rows = conn.execute(
            "SELECT json FROM alerts WHERE fingerprint = ? AND status != 'closed' "
            "ORDER BY updated_at DESC LIMIT 5", (fingerprint,)).fetchall()
    for row in rows:
        alert = json.loads(row["json"])
        ts = alert.get("updated_at") or alert.get("created_at")
        try:
            t = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except (ValueError, AttributeError):
            continue
        if t >= cutoff:
            return alert
    return None


def list_alerts(severity: Optional[str] = None, status: Optional[str] = None,
                limit: int = 100) -> list[dict]:
    conn = _check()
    sql, params = "SELECT json FROM alerts WHERE 1=1", []
    if severity:
        sql += " AND severity = ?"
        params.append(severity)
    if status:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(int(limit))
    with _lock:
        rows = conn.execute(sql, params).fetchall()
    return [json.loads(r["json"]) for r in rows]


def alerts_since(alert_id: str) -> list[dict]:
    """Alerts with a numeric id greater than the given one (for the SSE feed)."""
    conn = _check()
    try:
        last = int(str(alert_id).lstrip("A") or 0)
    except ValueError:
        last = 0
    with _lock:
        rows = conn.execute(
            "SELECT json FROM alerts WHERE CAST(SUBSTR(id, 2) AS INTEGER) > ? "
            "ORDER BY CAST(SUBSTR(id, 2) AS INTEGER) ASC LIMIT 50", (last,)).fetchall()
    return [json.loads(r["json"]) for r in rows]


def latest_alert_id() -> str:
    conn = _check()
    with _lock:
        row = conn.execute(
            "SELECT id FROM alerts ORDER BY CAST(SUBSTR(id, 2) AS INTEGER) DESC LIMIT 1").fetchone()
    return row["id"] if row else "A000000"


def count_alerts() -> dict:
    conn = _check()
    with _lock:
        by_status = {r["status"]: r["c"] for r in conn.execute(
            "SELECT status, COUNT(*) AS c FROM alerts GROUP BY status")}
        by_sev = {r["severity"]: r["c"] for r in conn.execute(
            "SELECT severity, COUNT(*) AS c FROM alerts GROUP BY severity")}
        total = conn.execute("SELECT COUNT(*) AS c FROM alerts").fetchone()["c"]
    return {"total": total, "by_status": by_status, "by_severity": by_sev}


# ---------------------------------------------------------------------------
# Audit trail (append-only)
# ---------------------------------------------------------------------------
def append_audit(actor: str, action: str, alert_id: Optional[str] = None,
                 detail: str = "") -> dict:
    conn = _check()
    entry = {"ts": _now_iso(), "actor": actor, "action": action,
             "alert_id": alert_id, "detail": detail}
    with _lock, conn:
        conn.execute(
            "INSERT INTO audit (ts, actor, action, alert_id, detail) VALUES (?,?,?,?,?)",
            (entry["ts"], entry["actor"], entry["action"], entry["alert_id"], entry["detail"]))
    return entry


def list_audit(limit: int = 50, alert_id: Optional[str] = None) -> list[dict]:
    conn = _check()
    sql, params = "SELECT ts, actor, action, alert_id, detail FROM audit", []
    if alert_id:
        sql += " WHERE alert_id = ?"
        params.append(alert_id)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    with _lock:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Suppressions (file-backed base + runtime additions persisted in SQLite)
# ---------------------------------------------------------------------------
def add_suppression(when: dict, reason: str, expires: Optional[str] = None,
                    source: str = "runtime") -> dict:
    conn = _check()
    sid = uuid.uuid4().hex[:8]
    entry = {"id": sid, "when": when, "reason": reason or "",
             "expires": expires or "", "source": source, "created_at": _now_iso()}
    with _lock, conn:
        conn.execute(
            "INSERT INTO suppressions (id, when_json, reason, expires, source, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (sid, json.dumps(when), reason or "", expires or "", source, entry["created_at"]))
    return entry


def list_suppressions() -> list[dict]:
    conn = _check()
    with _lock:
        rows = conn.execute(
            "SELECT id, when_json, reason, expires, source, created_at FROM suppressions"
            " ORDER BY created_at DESC").fetchall()
    out = []
    for r in rows:
        out.append({"id": r["id"], "when": json.loads(r["when_json"]), "reason": r["reason"],
                    "expires": r["expires"], "source": r["source"], "created_at": r["created_at"]})
    return out


def delete_suppression(sid: str) -> bool:
    conn = _check()
    with _lock, conn:
        cur = conn.execute("DELETE FROM suppressions WHERE id = ?", (sid,))
    return cur.rowcount > 0


def reset_all() -> None:
    """Wipe all state (used by the guarded demo-reseed endpoint)."""
    conn = _check()
    with _lock, conn:
        for table in ("events", "alerts", "audit", "suppressions"):
            conn.execute(f"DELETE FROM {table}")
