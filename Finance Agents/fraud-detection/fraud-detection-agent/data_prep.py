"""FraudLens — synthetic labeled transaction dataset.

Generates data/tx.csv with columns
    tx_id, user_id, amount, mcc, country, device, ts, label (0 legit, 1 fraud)

Unlike a purely random generator, fraud is injected as *behavioral scenarios*
so the engineered velocity/geo features actually carry signal:

  HIGH_AMOUNT    single outsized charge ($3k+)
  CARD_TESTING   rapid burst of micro-charges followed by a larger one
  GEO_HOP        country flip-flopping across hours on web
  NIGHT_RAID     large charges between 01:00-05:00 UTC, often on a new device
  MCC_ABUSE      elevated charges on generic/telemarketing MCC 5999

Legit traffic keeps habitual per-user profiles (country, device, MCC mix,
amount scale) plus occasional benign travel and device switches, so the
model learns nuance rather than single-field red flags. Deterministic: seed 42.
"""
from pathlib import Path

import numpy as np
import pandas as pd

SEED = 42
N_USERS = 300
START = pd.Timestamp("2025-05-01")
DAYS = 90
DAY = 86400

MCCS = [5311, 5732, 4812, 5812, 5999]
MCC_P = [0.28, 0.17, 0.10, 0.37, 0.08]
COUNTRIES = ["US", "GB", "DE", "IN", "BR"]
COUNTRY_P = [0.68, 0.11, 0.08, 0.08, 0.05]
DEVICES = ["ios", "android", "web"]
DEVICE_P = [0.45, 0.40, 0.15]

rng = np.random.default_rng(SEED)


def _pick(values, probs=None, size=None):
    if probs is None:
        probs = [1 / len(values)] * len(values)
    return rng.choice(values, size=size, p=probs)


def _ts(day_offset, hour=None):
    t = START + pd.Timedelta(days=float(day_offset))
    if hour is not None:
        t += pd.Timedelta(hours=float(hour))
    else:
        t += pd.Timedelta(minutes=float(rng.integers(0, 24 * 60)))
    return int(t.timestamp())


class _Rows:
    """Accumulates rows and assigns sequential tx ids at export."""

    def __init__(self):
        self.rows = []

    def add(self, user_id, amount, mcc, country, device, ts, label):
        self.rows.append({
            "user_id": int(user_id),
            "amount": round(float(amount), 2),
            "mcc": int(mcc),
            "country": str(country),
            "device": str(device),
            "ts": int(ts),
            "label": int(label),
        })

    def frame(self) -> pd.DataFrame:
        df = pd.DataFrame(self.rows)
        df = df.sort_values(["ts", "user_id"]).reset_index(drop=True)
        df["tx_id"] = np.arange(len(df))
        return df[["tx_id", "user_id", "amount", "mcc", "country", "device", "ts", "label"]]


def _legit_user_traffic(rows: _Rows, day: float, hour: float, amount: float,
                        mcc: int, country: str, device: str, user_id: int) -> None:
    rows.add(user_id, amount, mcc, country, device, _ts(day, hour), 0)


def generate_dataset(out_path: Path = Path("data/tx.csv")) -> pd.DataFrame:
    rows = _Rows()

    # Per-user habitual profile.
    users = np.arange(1000, 1000 + N_USERS)
    home_country = {u: str(c) for u, c in zip(users, _pick(COUNTRIES, COUNTRY_P, N_USERS))}
    home_device = {u: str(d) for u, d in zip(users, _pick(DEVICES, DEVICE_P, N_USERS))}
    scale = {u: float(np.exp(rng.normal(3.1, 0.55))) for u in users}  # typical spend
    switched = set()

    # --- benign traffic: ~15 transactions per user spread over the 90 days ---
    for u in users:
        n_tx = int(rng.integers(10, 20))
        for _ in range(n_tx):
            day = float(rng.uniform(0, DAYS))
            country = home_country[u]
            device = home_device[u]
            # benign travel: ~4% of transactions happen abroad, same device
            if rng.random() < 0.04:
                country = str(_pick([c for c in COUNTRIES if c != home_country[u]]))
            # benign device switch: once per user, ~10% of users
            if u not in switched and rng.random() < 0.02:
                device = str(_pick([d for d in DEVICES if d != home_device[u]]))
                switched.add(u)
            amount = float(np.clip(scale[u] * np.exp(rng.normal(0, 0.7)), 3.0, 2600.0))
            mcc = int(_pick(MCCS, MCC_P))
            _legit_user_traffic(rows, day, None, amount, mcc, country, device, u)
        # ~2% of users carry one genuinely large benign purchase ($2k-$2.9k)
        if rng.random() < 0.02:
            _legit_user_traffic(rows, float(rng.uniform(0, DAYS)), None,
                                float(rng.uniform(2000, 2900)), int(_pick(MCCS[:4], [0.3, 0.3, 0.2, 0.2])),
                                home_country[u], home_device[u], u)

    # --- fraud scenario 1: single outsized charge ---
    for _ in range(90):
        u = int(_pick(users))
        device = home_device[u] if rng.random() < 0.5 else str(_pick(DEVICES, DEVICE_P))
        rows.add(u, float(rng.uniform(3100, 9500)), int(_pick(MCCS, MCC_P)),
                 home_country[u] if rng.random() < 0.6 else str(_pick(COUNTRIES, COUNTRY_P)),
                 device, _ts(float(rng.uniform(0, DAYS))), 1)

    # --- fraud scenario 2: card-testing bursts (velocity signal) ---
    for _ in range(12):
        u = int(_pick(users))
        base = float(rng.uniform(5, DAYS - 1)) * DAY
        device = str(_pick(["web", "web", "android"]))
        country = str(_pick(["US", "GB"]))
        burst_start = float(rng.uniform(0, 20)) * 3600
        n_small = int(rng.integers(4, 8))
        t = base + burst_start
        for _ in range(n_small):  # micro-charges probe the card
            t += float(rng.uniform(30, 240))
            rows.add(u, float(rng.uniform(0.99, 14.5)), int(_pick([5311, 5732, 5999])),
                     country, device, int(t), 1)
        # then one or two cash-outs
        for amt in rng.uniform(400, 1400, size=int(rng.integers(1, 3))):
            t += float(rng.uniform(120, 900))
            rows.add(u, float(amt), int(_pick([5732, 5999])), country, device, int(t), 1)

    # --- fraud scenario 3: geo hopping across hours on web ---
    for _ in range(10):
        u = int(_pick(users))
        base = float(rng.uniform(5, DAYS - 2))
        t0 = base * DAY + float(rng.uniform(0, 12)) * 3600
        countries = list(_pick(["GB", "DE", "BR", "IN", "US"], size=5))
        for i, c in enumerate(countries):
            rows.add(u, float(rng.uniform(90, 1800)), int(_pick(MCCS, MCC_P)),
                     str(c), "web", int(t0 + i * rng.uniform(1200, 5400)), 1)

    # --- fraud scenario 4: night raids (01:00-05:00 UTC) ---
    for _ in range(48):
        u = int(_pick(users))
        day = float(rng.uniform(0, DAYS))
        hour = float(rng.uniform(1, 5))
        device = home_device[u] if rng.random() < 0.35 else str(_pick(DEVICES, DEVICE_P))
        for _ in range(int(rng.integers(1, 4))):
            rows.add(u, float(rng.uniform(1300, 6200)), int(_pick(MCCS, MCC_P)),
                     str(_pick(COUNTRIES, COUNTRY_P)), device,
                     _ts(day, hour + float(rng.uniform(0, 2))), 1)
            day += 0.02

    # --- fraud scenario 5: MCC 5999 generic-merchant abuse ---
    for _ in range(34):
        u = int(_pick(users))
        device = home_device[u] if rng.random() < 0.4 else str(_pick(DEVICES, DEVICE_P))
        rows.add(u, float(rng.uniform(650, 4200)), 5999,
                 str(_pick(COUNTRIES, COUNTRY_P)), device, _ts(float(rng.uniform(0, DAYS))), 1)

    df = rows.frame()

    # label noise: ~1% missed fraud, ~1.5% misreported legit
    flip_fraud = df.index[df["label"] == 1].to_series().sample(frac=0.01, random_state=SEED)
    flip_legit = df.index[df["label"] == 0].to_series().sample(frac=0.015, random_state=SEED)
    df.loc[flip_fraud, "label"] = 0
    df.loc[flip_legit, "label"] = 1

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out, index=False)
    return df


if __name__ == "__main__":
    frame = generate_dataset()
    rate = frame["label"].mean()
    print(f"Wrote data/tx.csv  rows={len(frame)}  fraud_rate={rate:.1%}")
    print(frame["label"].value_counts().rename({0: "legit", 1: "fraud"}).to_string())
