"""FraudLens — SQLite persistence (lab default store).

Two append-oriented tables:
  scored_tx  every scored transaction: raw fields, unified risk, decision,
             full explanation payloads, workflow status
  audit      append-only audit log (auto decisions + analyst overrides)

The audit table has no update/delete code path — entries are written once.
Velocity features read the user's recent history straight from scored_tx, so
state survives restarts (the lab handout's in-memory RECENT dict did not).

Production deployments can point DATABASE_URL at Postgres; the lab defaults to
a local file with WAL journaling.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, text

DB_PATH = Path(os.getenv("FRAUD_DB_PATH", str(Path(__file__).resolve().parent / "fraud.db")))
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{DB_PATH}")
IS_PG = DATABASE_URL.startswith("postgresql")

engine = create_engine(
    DATABASE_URL,
    future=True,
    connect_args={"check_same_thread": False} if not IS_PG else {},
)

_TX_ID = "id SERIAL PRIMARY KEY" if IS_PG else "id INTEGER PRIMARY KEY"
_AUDIT_ID = "id SERIAL PRIMARY KEY" if IS_PG else "id INTEGER PRIMARY KEY"

SCHEMA = [
    f"""
    CREATE TABLE IF NOT EXISTS scored_tx(
      {_TX_ID}, tx_id TEXT UNIQUE, user_id INTEGER, amount REAL, mcc TEXT,
      country TEXT, device TEXT, ts INTEGER,
      risk_score REAL, ml_prob REAL, rule_score REAL, decision TEXT, status TEXT,
      reasons TEXT, rule_hits TEXT, features TEXT, contributions TEXT,
      request_id TEXT, fallback INTEGER DEFAULT 0, seeded INTEGER DEFAULT 0,
      scored_at TEXT, reviewed_at TEXT, reviewed_by TEXT, review_note TEXT
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS audit(
      {_AUDIT_ID}, at TEXT, actor TEXT, action TEXT, tx_id TEXT,
      decision_before TEXT, decision_after TEXT, note TEXT, detail TEXT
    )
    """,
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db() -> None:
    with engine.begin() as con:
        if not IS_PG:
            con.exec_driver_sql("PRAGMA journal_mode=WAL")
        for stmt in SCHEMA:
            con.exec_driver_sql(stmt)


def claim_seed() -> bool:
    """Atomically claim the one-time demo seeding (safe under multiple workers)."""
    with engine.begin() as con:
        con.exec_driver_sql("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
        try:
            con.execute(text("INSERT INTO meta(key, value) VALUES ('seeded_v1', :v)"),
                        {"v": _now()})
            return True
        except Exception:
            return False


def append_audit(actor: str, action: str, tx_id: str | None = None,
                 decision_before: str | None = None, decision_after: str | None = None,
                 note: str | None = None, detail: dict | None = None) -> int:
    with engine.begin() as con:
        res = con.execute(
            text("""INSERT INTO audit(at, actor, action, tx_id, decision_before,
                     decision_after, note, detail)
                     VALUES (:at, :actor, :action, :tx_id, :db, :da, :note, :detail)"""),
            {"at": _now(), "actor": actor, "action": action, "tx_id": tx_id,
             "db": decision_before, "da": decision_after, "note": note,
             "detail": json.dumps(detail or {}, default=str)},
        )
        return int(res.lastrowid or 0)


def insert_scored(tx: dict, result: dict, status: str, seeded: bool = False) -> None:
    with engine.begin() as con:
        con.execute(
            text("""INSERT INTO scored_tx(tx_id, user_id, amount, mcc, country, device, ts,
                     risk_score, ml_prob, rule_score, decision, status,
                     reasons, rule_hits, features, contributions,
                     request_id, fallback, seeded, scored_at)
                     VALUES (:tx_id, :user_id, :amount, :mcc, :country, :device, :ts,
                     :risk_score, :ml_prob, :rule_score, :decision, :status,
                     :reasons, :rule_hits, :features, :contributions,
                     :request_id, :fallback, :seeded, :scored_at)"""),
            {"tx_id": str(tx["tx_id"]), "user_id": int(tx["user_id"]),
             "amount": float(tx["amount"]), "mcc": str(tx["mcc"]),
             "country": str(tx["country"]), "device": str(tx["device"]),
             "ts": int(tx["ts"]),
             "risk_score": result.get("risk_score"),
             "ml_prob": (result.get("ml") or {}).get("prob"),
             "rule_score": result.get("rule_score"),
             "decision": result["decision"], "status": status,
             "reasons": json.dumps(result.get("reasons", [])),
             "rule_hits": json.dumps(result.get("rule_hits", [])),
             "features": json.dumps(result.get("features", {})),
             "contributions": json.dumps((result.get("ml") or {}).get("contributions", {})),
             "request_id": tx.get("request_id"),
             "fallback": 1 if result.get("fallback") else 0,
             "seeded": 1 if seeded else 0,
             "scored_at": _now()},
        )


def get_by_tx_id(tx_id: str) -> dict | None:
    with engine.connect() as con:
        row = con.execute(text("SELECT * FROM scored_tx WHERE tx_id = :t"),
                          {"t": str(tx_id)}).mappings().first()
        return dict(row) if row else None


def user_history(user_id: int, exclude_tx_id: str | None = None, limit: int = 100) -> list[dict]:
    """Most recent prior transactions for velocity features (excluding the current tx)."""
    q = "SELECT tx_id, user_id, amount, mcc, country, device, ts FROM scored_tx WHERE user_id = :u"
    params: dict = {"u": int(user_id)}
    if exclude_tx_id is not None:
        q += " AND tx_id != :t"
        params["t"] = str(exclude_tx_id)
    q += " ORDER BY ts DESC LIMIT :l"
    params["l"] = int(limit)
    with engine.connect() as con:
        rows = con.execute(text(q), params).mappings().all()
    return [dict(r) for r in rows]


def apply_review(tx_id: str, analyst: str, decision: str, note: str | None) -> bool:
    """Analyst override: move a PENDING_FINAL transaction to its overridden terminal state."""
    status = {"APPROVE": "OVERRIDDEN_APPROVED", "DECLINE": "OVERRIDDEN_DECLINED"}[decision]
    with engine.begin() as con:
        res = con.execute(
            text("""UPDATE scored_tx SET status = :s, reviewed_at = :at,
                     reviewed_by = :a, review_note = :n
                     WHERE tx_id = :t AND status = 'PENDING_FINAL'"""),
            {"s": status, "at": _now(), "a": analyst, "n": note, "t": str(tx_id)},
        )
        return res.rowcount > 0


def open_queue(limit: int = 50) -> list[dict]:
    with engine.connect() as con:
        rows = con.execute(
            text("""SELECT * FROM scored_tx WHERE status = 'PENDING_FINAL'
                     ORDER BY risk_score DESC, scored_at DESC LIMIT :l"""),
            {"l": int(limit)}).mappings().all()
        return [dict(r) for r in rows]


def recent_tx(limit: int = 20) -> list[dict]:
    with engine.connect() as con:
        rows = con.execute(
            text("SELECT * FROM scored_tx ORDER BY scored_at DESC, id DESC LIMIT :l"),
            {"l": int(limit)}).mappings().all()
        return [dict(r) for r in rows]


def audit_entries(limit: int = 50) -> list[dict]:
    with engine.connect() as con:
        rows = con.execute(
            text("SELECT * FROM audit ORDER BY at DESC, id DESC LIMIT :l"),
            {"l": int(limit)}).mappings().all()
        return [dict(r) for r in rows]


def stats() -> dict:
    with engine.connect() as con:
        total = con.execute(text("SELECT COUNT(*) FROM scored_tx")).scalar() or 0
        approved = con.execute(text(
            "SELECT COUNT(*) FROM scored_tx WHERE status IN "
            "('FINAL_APPROVED','OVERRIDDEN_APPROVED')")).scalar() or 0
        declined = con.execute(text(
            "SELECT COUNT(*) FROM scored_tx WHERE status IN "
            "('FINAL_DECLINED','OVERRIDDEN_DECLINED')")).scalar() or 0
        pending = con.execute(text(
            "SELECT COUNT(*) FROM scored_tx WHERE status = 'PENDING_FINAL'")).scalar() or 0
        confirmed_fraud = con.execute(text(
            "SELECT COUNT(*) FROM scored_tx WHERE status = 'OVERRIDDEN_DECLINED'")).scalar() or 0
        fallbacks = con.execute(text(
            "SELECT COUNT(*) FROM scored_tx WHERE fallback = 1")).scalar() or 0
        avg_risk = con.execute(text(
            "SELECT AVG(risk_score) FROM scored_tx WHERE risk_score IS NOT NULL")).scalar()
    return {"total": int(total), "approved": int(approved), "declined": int(declined),
            "pending": int(pending), "confirmed_fraud": int(confirmed_fraud),
            "fallbacks": int(fallbacks),
            "approval_rate": round(approved / total, 3) if total else None,
            "avg_risk": round(float(avg_risk), 3) if avg_risk is not None else None}


def clear_all() -> None:
    """Wipe runtime state (used by /admin/reset; schema and audit immutability unaffected)."""
    with engine.begin() as con:
        con.exec_driver_sql("DELETE FROM scored_tx")
        con.exec_driver_sql("DELETE FROM audit")
