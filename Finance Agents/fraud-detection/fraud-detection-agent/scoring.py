"""FraudLens — unified risk scoring.

risk = clip(0.6 * ml_prob + 0.4 * rule_score, 0, 1)

  ML    logistic-regression probability from the trained pipeline; per-feature
        signed contributions are read straight off the coefficients, so every
        score ships with an explanation and no online SHAP pass is needed.
  Rules weighted heuristic hits (rules.py), clamped to [0, 1].

Decisions: APPROVE < review_threshold <= REVIEW < decline_threshold <= DECLINE.

Fail-safe: any error in feature building or inference → decision REVIEW with
`fallback=True` and no risk score. The system never auto-approves on failure —
a degraded engine holds traffic for humans rather than waving it through.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pandas as pd

import fraud_db
from features import CAT_COLS, FEATURE_COLS, FEATURE_LABELS, feature_row
from rules import RULES_DOC, rule_hits, rule_score

MODEL_PATH = Path(__file__).resolve().parent / "model" / "fraud_lr.joblib"
METRICS_PATH = Path(__file__).resolve().parent / "model" / "metrics.json"

REVIEW_THRESHOLD = float(os.getenv("REVIEW_THRESHOLD", "0.60"))
DECLINE_THRESHOLD = float(os.getenv("DECLINE_THRESHOLD", "0.85"))
ML_WEIGHT, RULE_WEIGHT = 0.6, 0.4
TOP_CONTRIBUTIONS = 5

_STATE: dict = {}


def ensure_artifacts() -> None:
    """Load the pipeline (auto-training on first start if artifacts are missing)."""
    if _STATE.get("pipe") is not None:
        return
    if not MODEL_PATH.exists():
        from train import train_model
        train_model()
    import joblib
    obj = joblib.load(MODEL_PATH)
    _STATE["pipe"] = obj["pipeline"]
    _STATE["metrics"] = json.loads(METRICS_PATH.read_text(encoding="utf-8")) \
        if METRICS_PATH.exists() else {}


def metrics() -> dict:
    ensure_artifacts()
    return _STATE.get("metrics", {})


def is_loaded() -> bool:
    return _STATE.get("pipe") is not None


def _contributions(pipe, X: pd.DataFrame) -> dict[str, float]:
    """Signed per-feature contributions (coef × scaled value), grouped by base feature."""
    pre, clf = pipe.named_steps["pre"], pipe.named_steps["clf"]
    x_trans = pre.transform(X)
    x_trans = x_trans.toarray() if hasattr(x_trans, "toarray") else np.asarray(x_trans)
    names = list(pre.get_feature_names_out())
    coefs = clf.coef_[0]
    grouped: dict[str, float] = {}
    for name, coef, value in zip(names, coefs, x_trans[0]):
        base = name.split("__", 1)[1]
        if base.startswith(("country_", "device_", "mcc_")):
            base = base.rsplit("_", 1)[0]
        grouped[base] = grouped.get(base, 0.0) + float(coef) * float(value)
    return grouped


def _decision(risk: float) -> str:
    if risk >= DECLINE_THRESHOLD:
        return "DECLINE"
    if risk >= REVIEW_THRESHOLD:
        return "REVIEW"
    return "APPROVE"


def score_transaction(tx: dict, history: list[dict]) -> dict:
    """Score one transaction. Never raises — errors degrade to the REVIEW fail-safe."""
    try:
        ensure_artifacts()
        feats = feature_row(tx, history)
        hits = rule_hits(tx, feats)
        rscore = rule_score(hits)

        pipe = _STATE["pipe"]
        X = pd.DataFrame([{**{k: feats[k] for k in FEATURE_COLS},
                           **{k: feats[k] for k in CAT_COLS}}])
        proba = float(pipe.predict_proba(X)[0, 1])

        risk = float(np.clip(ML_WEIGHT * proba + RULE_WEIGHT * rscore, 0.0, 1.0))
        decision = _decision(risk)

        contribs = _contributions(pipe, X)
        top = sorted(contribs.items(), key=lambda kv: -abs(kv[1]))[:TOP_CONTRIBUTIONS]
        top_out = [{"feature": f, "label": FEATURE_LABELS.get(f, f),
                    "value": round(v, 3), "direction": "risk_up" if v >= 0 else "risk_down"}
                   for f, v in top]

        reasons = [
            f"unified risk {risk:.2f} → {decision}",
            f"ML fraud probability {proba:.2f} (weight {ML_WEIGHT})",
            f"rule score {rscore:.2f} from {len(hits)} hit(s) (weight {RULE_WEIGHT})",
        ] + [f"rule {h['rule']}: {h['evidence']}" for h in hits] + \
            [f"ML push {FEATURE_LABELS.get(f, f)} {'+' if v >= 0 else ''}{v:.2f}" for f, v in top[:3]]

        return {
            "risk_score": round(risk, 3),
            "decision": decision,
            "rule_score": round(rscore, 3),
            "rule_hits": hits,
            "ml": {"prob": round(proba, 4),
                   "contributions": {k: round(v, 3) for k, v in contribs.items()},
                   "top_contributions": top_out},
            "features": {k: feats[k] for k in FEATURE_COLS},
            "reasons": reasons,
            "fallback": False,
            "thresholds": {"review": REVIEW_THRESHOLD, "decline": DECLINE_THRESHOLD},
            "policy": "risk = clip(0.6 * ml_prob + 0.4 * rule_score, 0, 1)",
        }
    except Exception as exc:  # fail-safe: degrade to REVIEW, never auto-approve
        return {
            "risk_score": None,
            "decision": "REVIEW",
            "rule_score": None,
            "rule_hits": [],
            "ml": None,
            "features": {},
            "reasons": [
                "FAIL-SAFE: scoring engine degraded — held for manual review",
                f"error: {type(exc).__name__}",
            ],
            "fallback": True,
            "thresholds": {"review": REVIEW_THRESHOLD, "decline": DECLINE_THRESHOLD},
            "policy": "risk = clip(0.6 * ml_prob + 0.4 * rule_score, 0, 1)",
        }


def status_for(decision: str) -> str:
    return {"APPROVE": "FINAL_APPROVED", "DECLINE": "FINAL_DECLINED"}[decision]


def rule_catalog() -> list[dict]:
    catalog = [{"rule": r, "description": d} for r, d in RULES_DOC.items()]
    return catalog


__all__ = ["score_transaction", "ensure_artifacts", "metrics", "status_for",
           "rule_catalog", "REVIEW_THRESHOLD", "DECLINE_THRESHOLD"]
