"""FraudLens — model training.

Trains the logistic-regression scoring pipeline:
    ColumnTransformer(StandardScaler(numeric) + OneHotEncoder(categorical))
    → LogisticRegression(class_weight="balanced")

LogReg (rather than a boosted tree) is a deliberate product choice: per-feature
fraud contributions are read directly off the coefficients at scoring time, so
every decision ships with an explanation and no SHAP pass is needed online.
The prompt's XGBoost alternative is documented in the README as an upgrade path.

Also computes decision-level metrics (precision/recall for the REVIEW-or-worse
band under the unified 0.6*ML + 0.4*rules policy) for the model card, saved to
model/metrics.json alongside the fitted pipeline. Deterministic: seed 42.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.compose import ColumnTransformer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, precision_recall_fscore_support, roc_auc_score
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from data_prep import generate_dataset
from features import CAT_COLS, FEATURE_COLS, build_features
from rules import rule_hits, rule_score

MODEL_DIR = Path(__file__).resolve().parent / "model"
MODEL_PATH = MODEL_DIR / "fraud_lr.joblib"
METRICS_PATH = MODEL_DIR / "metrics.json"

REVIEW_THRESHOLD = float(os.getenv("REVIEW_THRESHOLD", "0.60"))
DECLINE_THRESHOLD = float(os.getenv("DECLINE_THRESHOLD", "0.85"))
SEED = 42


def _feature_importance(pipe: Pipeline) -> list[dict]:
    """|coef| grouped back to base feature names, normalized to sum to 1."""
    pre = pipe.named_steps["pre"]
    clf = pipe.named_steps["clf"]
    names = list(pre.get_feature_names_out())
    coefs = np.abs(clf.coef_[0])
    grouped: dict[str, float] = {}
    for name, coef in zip(names, coefs):
        base = name.split("__", 1)[1]
        if base.startswith(("country_", "device_", "mcc_")):
            base = base.rsplit("_", 1)[0]
        grouped[base] = grouped.get(base, 0.0) + float(coef)
    total = sum(grouped.values()) or 1.0
    ranked = sorted(grouped.items(), key=lambda kv: -kv[1])
    return [{"feature": k, "importance": round(v / total, 4)} for k, v in ranked]


def _decision_metrics(y_true: np.ndarray, proba: np.ndarray, raw_rows: pd.DataFrame,
                      feat_rows: pd.DataFrame) -> dict:
    """Precision/recall for the flagged band (risk >= REVIEW threshold) under the unified policy."""
    rule = np.array([
        rule_score(rule_hits(raw, {c: float(feat_rows.iloc[i][c]) for c in FEATURE_COLS}))
        for i, (_, raw) in enumerate(raw_rows.iterrows())
    ])
    risk = np.clip(0.6 * proba + 0.4 * rule, 0.0, 1.0)
    flagged = risk >= REVIEW_THRESHOLD
    y_flag = (y_true == 1) & flagged
    precision = float(y_flag.sum() / max(1, flagged.sum()))
    recall = float((y_true[flagged] == 1).sum() / max(1, (y_true == 1).sum()))
    return {
        "flagged_precision": round(precision, 3),
        "flagged_recall": round(recall, 3),
        "flagged_count": int(flagged.sum()),
    }


def train_model() -> dict:
    data_path = Path("data/tx.csv")
    if not data_path.exists():
        generate_dataset(data_path)
    df = pd.read_csv(data_path)
    df = build_features(df)

    X = df[FEATURE_COLS + CAT_COLS]
    y = df["label"].to_numpy()

    train_idx, test_idx = train_test_split(
        np.arange(len(df)), test_size=0.2, stratify=y, random_state=SEED)

    pre = ColumnTransformer([
        ("num", StandardScaler(), FEATURE_COLS),
        ("cat", OneHotEncoder(handle_unknown="ignore"), CAT_COLS),
    ])
    pipe = Pipeline([
        ("pre", pre),
        ("clf", LogisticRegression(class_weight="balanced", max_iter=1000, random_state=SEED)),
    ])
    pipe.fit(X.iloc[train_idx], y[train_idx])

    proba_test = pipe.predict_proba(X.iloc[test_idx])[:, 1]
    y_test = y[test_idx]
    metrics = {
        "model": "logistic_regression",
        "sklearn_version": sklearn.__version__,
        "trained_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "n_train": int(len(train_idx)),
        "n_test": int(len(test_idx)),
        "fraud_rate_train": round(float(y[train_idx].mean()), 4),
        "fraud_rate_test": round(float(y_test.mean()), 4),
        "auc_test": round(float(roc_auc_score(y_test, proba_test)), 3),
        "pr_auc_test": round(float(average_precision_score(y_test, proba_test)), 3),
        "thresholds": {"review": REVIEW_THRESHOLD, "decline": DECLINE_THRESHOLD},
        "policy": "risk = clip(0.6 * ml_prob + 0.4 * rule_score, 0, 1)",
        "feature_importance": _feature_importance(pipe),
    }
    metrics.update(_decision_metrics(
        y_test, proba_test, df.iloc[test_idx], X.iloc[test_idx]))

    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    joblib.dump({"pipeline": pipe, "feature_cols": FEATURE_COLS, "cat_cols": CAT_COLS},
                MODEL_PATH)
    METRICS_PATH.write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    return metrics


if __name__ == "__main__":
    m = train_model()
    print(f"Saved {MODEL_PATH.name} + metrics.json")
    print(f"  test AUC {m['auc_test']}, PR-AUC {m['pr_auc_test']}, "
          f"flagged precision {m['flagged_precision']}, recall {m['flagged_recall']}")
