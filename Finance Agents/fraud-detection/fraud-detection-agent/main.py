"""FraudLens — Transaction Fraud Detection Agent.

FastAPI service: transaction scoring with a unified rules+ML risk score,
explanations, an analyst review queue with overrides, and an append-only
audit log. The lab handout's endpoints (/score, /review, /audit) are all
here; the platform around them (persistence, idempotency, fail-safe,
model card, dashboard) makes it a product rather than a notebook.

Authored by Sanjeet Sharma (CISSP)
https://www.linkedin.com/in/sanjeet-sharma-cissp-17b68570/
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text

import fraud_db
import scoring

app = FastAPI(
    title="FraudLens — Transaction Fraud Detection Agent",
    version="1.0.0",
    description="Unified rules+ML transaction fraud scoring with explanations, "
                "an analyst review workflow and an append-only audit log. "
                "Authored by Sanjeet Sharma (CISSP).",
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
ENABLE_ADMIN_RESET = os.getenv("ENABLE_ADMIN_RESET", "true").lower() != "false"

_SAFE_TOKEN = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._@ -")


def _clean(value: str, max_len: int = 64) -> str:
    """Strip input to a safe charset/length before it reaches SQL or the audit log."""
    return "".join(c for c in (value or "") if c in _SAFE_TOKEN).strip()[:max_len]


class TxIn(BaseModel):
    tx_id: int = Field(gt=0)
    user_id: int = Field(gt=0)
    amount: float = Field(gt=0, le=10_000_000)
    mcc: int = Field(ge=1000, le=9999)  # ISO 18245 merchant codes are 4-digit
    country: str
    device: str
    ts: int  # epoch seconds
    request_id: Optional[str] = None

    @field_validator("country")
    @classmethod
    def _country_two_letter(cls, v: str) -> str:
        v = v.strip().upper()
        if len(v) != 2 or not v.isalpha():
            raise ValueError("country must be a 2-letter ISO code, e.g. 'US'")
        return v

    @field_validator("device")
    @classmethod
    def _device_short(cls, v: str) -> str:
        v = _clean(v.strip().lower(), 16)
        if not v:
            raise ValueError("device must be a short label, e.g. 'ios'")
        return v


class ReviewIn(BaseModel):
    tx_id: int = Field(gt=0)
    analyst: str
    decision: str  # APPROVE or DECLINE
    note: Optional[str] = None

    @field_validator("decision")
    @classmethod
    def _decision_enum(cls, v: str) -> str:
        v = v.strip().upper()
        if v not in ("APPROVE", "DECLINE"):
            raise ValueError("decision must be APPROVE or DECLINE")
        return v


def _night_anchor(hour: int, minute: int = 0) -> int:
    """Epoch of the most recent past hour:minute UTC — for deterministic
    night-scenario demos regardless of when the server starts."""
    now = datetime.now(timezone.utc)
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate >= now:
        candidate -= timedelta(days=1)
    return int(candidate.timestamp())


# ---------------------------------------------------------------------------
# Demo seed: curated scenarios run through the REAL scoring pipeline so the
# dashboard opens with a populated queue, a decline, and an audit history.
# ---------------------------------------------------------------------------

def _demo_scenarios() -> list[dict]:
    now = int(time.time())
    burst_smalls = [
        {"tx_id": 900010 + i, "user_id": 4203, "amount": amt, "mcc": mcc,
         "country": "US", "device": "web", "ts": now - t}
        for i, (amt, mcc, t) in enumerate([
            (1.99, 5311, 50 * 60), (3.49, 5732, 49 * 60), (7.25, 5999, 48 * 60),
            (2.10, 5311, 47 * 60), (8.80, 5732, 46 * 60)])
    ]
    return [
        # clean, habitual traffic
        {"tx_id": 900001, "user_id": 4201, "amount": 64.20, "mcc": 5812,
         "country": "US", "device": "ios", "ts": now - 90 * 60},
        {"tx_id": 900002, "user_id": 4202, "amount": 212.50, "mcc": 5311,
         "country": "US", "device": "android", "ts": now - 75 * 60},
        # card-testing burst: micro-charges probing the card, then a cash-out
        *burst_smalls,
        {"tx_id": 900020, "user_id": 4203, "amount": 489.99, "mcc": 5732,
         "country": "US", "device": "web", "ts": now - 44 * 60},
        # geo-hop takeover: habitual US/ios user suddenly BR/web on a generic MCC
        {"tx_id": 900030, "user_id": 4204, "amount": 95.00, "mcc": 5311,
         "country": "US", "device": "ios", "ts": now - 3 * 3600},
        {"tx_id": 900031, "user_id": 4204, "amount": 1750.00, "mcc": 5999,
         "country": "BR", "device": "web", "ts": now - 20 * 60},
        # night raid: large generic-MCC charge at 03:10 UTC
        {"tx_id": 900040, "user_id": 4205, "amount": 2480.00, "mcc": 5999,
         "country": "DE", "device": "web", "ts": _night_anchor(3, 10)},
        # account-takeover cash-out: high amount + night + new device + generic MCC
        {"tx_id": 900050, "user_id": 4206, "amount": 60.00, "mcc": 5311,
         "country": "US", "device": "ios", "ts": now - 5 * 3600},
        {"tx_id": 900051, "user_id": 4206, "amount": 4300.00, "mcc": 5999,
         "country": "BR", "device": "web", "ts": _night_anchor(3, 30)},
    ]


def seed_demo() -> None:
    for tx in _demo_scenarios():
        history = fraud_db.user_history(tx["user_id"], exclude_tx_id=str(tx["tx_id"]))
        result = scoring.score_transaction(tx, history)
        status = "PENDING_FINAL" if result["decision"] == "REVIEW" \
            else scoring.status_for(result["decision"])
        fraud_db.insert_scored(tx, result, status, seeded=True)
        fraud_db.append_audit(
            "fraudlens-engine", "AUTO_DECISION", str(tx["tx_id"]),
            decision_after=result["decision"],
            detail={"risk_score": result["risk_score"],
                    "ml_prob": (result.get("ml") or {}).get("prob"),
                    "rule_score": result.get("rule_score"),
                    "rules": [h["rule"] for h in result["rule_hits"]],
                    "seeded": True})


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------

def _tx_public(row: dict) -> dict:
    return {
        "tx_id": row["tx_id"], "user_id": row["user_id"], "amount": row["amount"],
        "mcc": row["mcc"], "country": row["country"], "device": row["device"],
        "ts": row["ts"],
        "risk_score": row["risk_score"], "ml_prob": row["ml_prob"],
        "rule_score": row["rule_score"], "decision": row["decision"],
        "status": row["status"], "fallback": bool(row["fallback"]),
        "reasons": json.loads(row["reasons"] or "[]"),
        "rule_hits": json.loads(row["rule_hits"] or "[]"),
        "features": json.loads(row["features"] or "{}"),
        "scored_at": row["scored_at"], "reviewed_at": row["reviewed_at"],
        "reviewed_by": row["reviewed_by"], "review_note": row["review_note"],
    }


def _audit_public(row: dict) -> dict:
    return {**{k: row[k] for k in ("at", "actor", "action", "tx_id",
                                   "decision_before", "decision_after", "note")},
            "detail": json.loads(row["detail"] or "{}")}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health():
    db_ok = False
    try:
        with fraud_db.engine.begin() as con:
            con.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        pass
    model_ok = False
    try:
        scoring.ensure_artifacts()
        model_ok = scoring.is_loaded()
    except Exception:
        pass
    ok = db_ok and model_ok
    return JSONResponse(status_code=200 if ok else 503,
                        content={"ok": ok, "checks": {"database": db_ok, "model": model_ok}})


@app.post("/score")
def score(tx: TxIn):
    txd = tx.model_dump()

    # Idempotent replay: an already-scored tx_id returns the stored decision
    # instead of re-running (protects velocity features from duplicate pushes).
    existing = fraud_db.get_by_tx_id(str(tx.tx_id))
    if existing:
        payload = _tx_public(existing)
        payload["idempotent_replay"] = True
        payload["thresholds"] = {"review": scoring.REVIEW_THRESHOLD,
                                 "decline": scoring.DECLINE_THRESHOLD}
        return payload

    history = fraud_db.user_history(tx.user_id, exclude_tx_id=str(tx.tx_id))
    result = scoring.score_transaction(txd, history)

    status = "PENDING_FINAL" if result["decision"] == "REVIEW" \
        else scoring.status_for(result["decision"])

    fraud_db.insert_scored(txd, result, status)
    fraud_db.append_audit(
        "fraudlens-engine", "AUTO_DECISION", str(tx.tx_id),
        decision_after=result["decision"],
        detail={"risk_score": result["risk_score"],
                "ml_prob": (result.get("ml") or {}).get("prob"),
                "rule_score": result.get("rule_score"),
                "rules": [h["rule"] for h in result["rule_hits"]],
                "fallback": result["fallback"]})
    return {**{k: result[k] for k in ("risk_score", "decision", "reasons",
                                      "rule_hits", "features", "fallback",
                                      "thresholds", "policy")},
            "rule_score": result.get("rule_score"),
            "ml": result.get("ml"),
            "tx_id": str(tx.tx_id), "user_id": tx.user_id, "status": status,
            "idempotent_replay": False}


@app.get("/queue")
def queue(limit: int = 50):
    return {"items": [_tx_public(r) for r in fraud_db.open_queue(max(1, min(limit, 100)))]}


@app.post("/review")
def review(in_: ReviewIn):
    analyst = _clean(in_.analyst) or "analyst@company.com"
    tx_id = str(in_.tx_id)
    row = fraud_db.get_by_tx_id(tx_id)
    if not row:
        raise HTTPException(404, f"Transaction {tx_id} was never scored")
    if row["status"] != "PENDING_FINAL":
        raise HTTPException(409,
                            f"Transaction {tx_id} is '{row['status']}' — only "
                            "REVIEW items awaiting a final decision can be overridden")
    ok = fraud_db.apply_review(tx_id, analyst, in_.decision, _clean(in_.note or "", 200))
    if not ok:
        raise HTTPException(409, f"Transaction {tx_id} was just reviewed by someone else")
    fraud_db.append_audit(
        analyst, "ANALYST_OVERRIDE", tx_id,
        decision_before="REVIEW", decision_after=in_.decision,
        note=_clean(in_.note or "", 200) or None,
        detail={"risk_score": row["risk_score"],
                "ml_prob": row["ml_prob"],
                "rules": [h["rule"] for h in json.loads(row["rule_hits"] or "[]")]})
    return {"ok": True, "tx_id": tx_id, "decision": in_.decision,
            "status": "OVERRIDDEN_APPROVED" if in_.decision == "APPROVE"
            else "OVERRIDDEN_DECLINED", "analyst": analyst}


@app.get("/audit")
def audit(limit: int = 50):
    return {"items": [_audit_public(r) for r in
                      fraud_db.audit_entries(max(1, min(limit, 200)))]}


@app.get("/tx/recent")
def recent(limit: int = 20):
    return {"items": [_tx_public(r) for r in
                      fraud_db.recent_tx(max(1, min(limit, 100)))]}


@app.get("/stats")
def stats():
    return {**fraud_db.stats(),
            "model_auc": scoring.metrics().get("auc_test"),
            "thresholds": {"review": scoring.REVIEW_THRESHOLD,
                           "decline": scoring.DECLINE_THRESHOLD}}


@app.get("/model")
def model_card():
    return {"metrics": scoring.metrics(),
            "rules": scoring.rule_catalog(),
            "thresholds": {"review": scoring.REVIEW_THRESHOLD,
                           "decline": scoring.DECLINE_THRESHOLD},
            "policy": "risk = clip(0.6 * ml_prob + 0.4 * rule_score, 0, 1)"}


@app.post("/admin/reset")
def admin_reset():
    if not ENABLE_ADMIN_RESET:
        raise HTTPException(403, "Admin reset is disabled in this deployment "
                                 "(set ENABLE_ADMIN_RESET=true to enable).")
    fraud_db.clear_all()
    seed_demo()
    fraud_db.append_audit("admin", "SYSTEM_RESET",
                          note="Demo state cleared and reseeded through the live pipeline")
    return {"ok": True,
            "message": "Demo state cleared and reseeded through the live scoring pipeline."}


# Startup: init store, load (or bootstrap-train) the model, seed demo state once.
fraud_db.init_db()
scoring.ensure_artifacts()
if fraud_db.claim_seed():
    seed_demo()
