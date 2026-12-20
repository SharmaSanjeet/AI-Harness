"""FraudLens — heuristic rule engine.

Rules catch obvious red flags instantly and deterministically; the ML model
handles nuance. Each rule fires on the *engineered features* (not raw fields),
so velocity/geo rules see the same context the model does.

A hit carries its weight toward the rule score (clamped to [0, 1]) plus a
human-readable reason + evidence string — the audit trail shows exactly which
check fired and why.
"""
from __future__ import annotations

RULES_DOC = {
    "HIGH_AMOUNT": "Single charge above $3,000",
    "GENERIC_MERCH": "Generic/telemarketing merchant (MCC 5999)",
    "NONUS_WEB": "Web checkout from outside the US",
    "VELOCITY_BURST": "5+ transactions within the prior hour",
    "CARD_TESTING": "Micro-charge burst followed by a larger cash-out",
    "GEO_HOP": "Country change on a user already active in the last 24h",
    "NEW_DEVICE": "First sighting of this device for the user",
    "NIGHT_LARGE": "Large charge during 00:00-05:00 UTC",
}


def rule_hits(tx: dict, feats: dict) -> list[dict]:
    """Evaluate all rules for one transaction. `feats` comes from features.feature_row()."""
    hits: list[dict] = []
    amount = float(tx.get("amount", 0.0))
    mcc = str(tx.get("mcc", ""))
    country = str(tx.get("country", "")).upper()
    device = str(tx.get("device", "")).lower()

    def hit(rule: str, weight: float, evidence: str) -> None:
        hits.append({
            "rule": rule,
            "weight": round(weight, 2),
            "reason": RULES_DOC[rule],
            "evidence": evidence,
        })

    if amount > 3000:
        hit("HIGH_AMOUNT", 0.35, f"amount ${amount:,.0f} > $3,000")
    if mcc == "5999":
        hit("GENERIC_MERCH", 0.25, "MCC 5999 (generic/telemarketing)")
    if device == "web" and country not in ("", "US"):
        hit("NONUS_WEB", 0.20, f"web checkout from {country}")

    cnt_1h = float(feats.get("cnt_1h", 0.0) or 0.0)
    sum_1h = float(feats.get("sum_1h", 0.0) or 0.0)
    cnt_24h = float(feats.get("cnt_24h", 0.0) or 0.0)

    if cnt_1h >= 5:
        hit("VELOCITY_BURST", 0.30, f"{cnt_1h:.0f} tx in prior hour, ${sum_1h:,.0f} total")
    if cnt_1h >= 3 and cnt_1h > 0 and sum_1h / cnt_1h < 25 and amount >= 50:
        hit("CARD_TESTING", 0.40,
            f"prior-hour average ${sum_1h / cnt_1h:,.2f}/tx across {cnt_1h:.0f} tx, "
            f"now ${amount:,.0f}")
    if bool(feats.get("country_change")) and cnt_24h >= 1:
        hit("GEO_HOP", 0.20, f"country change after {cnt_24h:.0f} tx in prior 24h")
    if bool(feats.get("device_change")):
        hit("NEW_DEVICE", 0.15, f"first sighting of '{device}' for this user")
    if bool(feats.get("is_night")) and amount > 1500:
        hit("NIGHT_LARGE", 0.20, f"${amount:,.0f} between 00:00-05:00 UTC")

    return hits


def rule_score(hits: list[dict]) -> float:
    """Sum of hit weights, clamped to [0, 1]."""
    return float(min(1.0, sum(h["weight"] for h in hits)))
