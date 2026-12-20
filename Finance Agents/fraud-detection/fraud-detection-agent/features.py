"""FraudLens — behavioral & velocity feature engineering.

build_features() works both for batch training data and for online scoring of a
single transaction (pass the user's recent history rows plus the transaction
itself as the last row). Velocity windows are computed with pandas offset
rolling windows over a datetime index — O(n log n) overall, vs the naive
rolling-apply approach in the lab handout which was O(n^2) per group.

Features (FEATURE_COLS, numeric):
  log_amt          log1p(amount)
  mcc_5999         generic/telemarketing merchant flag
  is_web           web channel
  is_night         00:00-05:00 UTC
  cnt_1h / sum_1h  transactions & spend in the prior hour (excludes current tx)
  cnt_24h          transactions in the prior 24h
  country_change   country differs from the user's previous transaction
  device_change    device differs from the user's previous transaction
  secs_since_prev  seconds since the user's previous transaction (capped 7d)
  amt_vs_median    amount vs. the user's running median (capped at 50x)

CAT_COLS (one-hot encoded downstream): country, device, mcc.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

FEATURE_COLS = [
    "log_amt", "mcc_5999", "is_web", "is_night",
    "cnt_1h", "sum_1h", "cnt_24h",
    "country_change", "device_change", "secs_since_prev", "amt_vs_median",
]
CAT_COLS = ["country", "device", "mcc"]

MAX_VELOCITY_COUNT = 10_000
MAX_VELOCITY_SUM = 10_000_000.0
MAX_SECS_SINCE_PREV = 7 * 86400  # "no recent activity" for a user's first tx
MAX_AMT_RATIO = 50.0

FEATURE_LABELS = {
    "log_amt": "Amount (log scale)",
    "mcc_5999": "Generic merchant (MCC 5999)",
    "is_web": "Web channel",
    "is_night": "Night hours (00–05 UTC)",
    "cnt_1h": "Transactions in prior hour",
    "sum_1h": "Spend in prior hour",
    "cnt_24h": "Transactions in prior 24h",
    "country_change": "Country changed since last transaction",
    "device_change": "New device for this user",
    "secs_since_prev": "Seconds since previous transaction",
    "amt_vs_median": "Amount vs. user's typical spend",
}

REQUIRED_COLS = ["user_id", "amount", "mcc", "country", "device", "ts"]


def _normalize(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["amount"] = pd.to_numeric(df["amount"], errors="coerce").fillna(0.0).clip(lower=0.0)
    df["mcc"] = pd.to_numeric(df["mcc"], errors="coerce").fillna(-1).astype(int).astype(str)
    df["country"] = df["country"].astype(str).str.upper().str.slice(0, 2)
    df["device"] = df["device"].astype(str).str.lower().str.slice(0, 16)
    df["ts"] = pd.to_numeric(df["ts"], errors="coerce").fillna(0).astype("int64")
    return df


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    """Return `df` (original row order preserved) with FEATURE_COLS + normalized CAT_COLS added."""
    df = _normalize(df)
    out = df.copy()
    if df.empty:
        for col in FEATURE_COLS:
            out[col] = pd.Series(dtype="float64")
        return out

    out["ts_dt"] = pd.to_datetime(out["ts"], unit="s")
    out["_orig"] = np.arange(len(out))
    work = out.sort_values(["user_id", "ts_dt"], kind="mergesort").reset_index(drop=True)

    work["log_amt"] = np.log1p(work["amount"])
    work["mcc_5999"] = (work["mcc"] == "5999").astype(int)
    work["is_web"] = (work["device"] == "web").astype(int)
    work["is_night"] = work["ts_dt"].dt.hour.lt(5).astype(int)  # 00:00-04:59 UTC

    feats: list[pd.DataFrame] = []
    for _, g in work.groupby("user_id", sort=False):
        g = g.set_index("ts_dt").sort_index(kind="mergesort")
        prior = g.shift(1)

        g["cnt_1h"] = g["amount"].rolling("1h", closed="left").count()
        g["sum_1h"] = g["amount"].rolling("1h", closed="left").sum()
        g["cnt_24h"] = g["amount"].rolling("24h", closed="left").count()

        prev_country = prior["country"]
        prev_device = prior["device"]
        g["country_change"] = ((g["country"] != prev_country) & prev_country.notna()).astype(int)
        g["device_change"] = ((g["device"] != prev_device) & prev_device.notna()).astype(int)

        secs = g["ts"].diff().clip(upper=MAX_SECS_SINCE_PREV)
        g["secs_since_prev"] = secs.fillna(MAX_SECS_SINCE_PREV)

        med = prior["amount"].expanding().median()
        ratio = np.where((med > 0) & med.notna(), g["amount"] / med, 1.0)
        g["amt_vs_median"] = np.clip(ratio, 0.0, MAX_AMT_RATIO)
        feats.append(g.reset_index())

    work = pd.concat(feats, ignore_index=True)

    work["cnt_1h"] = work["cnt_1h"].fillna(0).clip(0, MAX_VELOCITY_COUNT)
    work["cnt_24h"] = work["cnt_24h"].fillna(0).clip(0, MAX_VELOCITY_COUNT)
    work["sum_1h"] = work["sum_1h"].fillna(0.0).clip(0, MAX_VELOCITY_SUM)

    # map features back to the caller's original row order via _orig
    work = work.sort_values("_orig")
    for col in FEATURE_COLS:
        out[col] = work[col].to_numpy()

    out.drop(columns=["_orig", "ts_dt"], inplace=True)
    out["log_amt"] = out["log_amt"].astype(float)
    return out


def feature_row(tx: dict, history: list[dict] | None = None) -> dict:
    """Compute features for a single online transaction given prior history rows."""
    hist = [h for h in (history or []) if h.get("tx_id") != tx.get("tx_id")]
    frame = pd.DataFrame(hist + [tx])
    built = build_features(frame)
    # pick THIS transaction's row even if it is not the newest by timestamp
    mask = built["tx_id"].astype(str) == str(tx.get("tx_id"))
    row = built[mask].iloc[0] if mask.any() else built.iloc[-1]
    feats = {c: float(row[c]) for c in FEATURE_COLS}
    cats = {c: str(row[c]) for c in CAT_COLS}
    return {**feats, **cats}
