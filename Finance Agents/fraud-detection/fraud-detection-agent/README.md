# FraudLens — Transaction Fraud Detection Agent

> **Lab 2 of the AI Harness agentic-apps track.** An agent that answers *"Should this transaction be approved?"* — engineers behavioral & velocity features from cardholder history, blends a trained ML fraud probability with a deterministic rule engine into one unified risk score, explains every decision (rule hits with evidence + signed feature contributions), routes the gray band to a human analyst queue with override workflow, and writes every action to an append-only audit trail. In business terms: it turns a raw transaction stream into **approve / review / decline decisions a fraud team can actually defend** — the machine decides the obvious cases, humans own the gray zone, and the audit trail remembers everything.

![Python](https://img.shields.io/badge/python-3.11%2B-blue) ![FastAPI](https://img.shields.io/badge/FastAPI-REST%20API-009688) ![SQLite](https://img.shields.io/badge/store-SQLite-blue) ![ML](https://img.shields.io/badge/ML-scikit--learn%20LogReg-f7931e) ![Guardrail](https://img.shields.io/badge/fail--safe--→--REVIEW-orange)

![FraudLens demo — clean purchase approved, card-testing burst declined, geo-hop & night raid held for review, analyst override confirmed fraud with audit trail](docs/assets/demo.gif)

**Taxonomy:** Segment `Finance Agents` → Category `Fraud Detection` → Sub-category `Transaction Fraud Detection`

---

## The problem it solves

Every card issuer and payment platform runs some version of the same fraud-ops workflow — score the transaction, block the obvious fraud, queue the uncertain cases, have analysts make the final call, document everything. Doing that with a bare model breaks in four predictable ways:

- **Black-box declines.** "The model said 0.91" is not an answer you can give a customer or a regulator. Without per-decision evidence — which rule fired, which features pushed the score — every decline is an argument waiting to happen.
- **One number can't set policy.** A raw ML probability forces a single cut-off: tighten it and analysts drown in false positives, loosen it and fraud slips through. Real ops need a **gray band** that routes to humans, not a binary verdict.
- **Fragile automation.** A scoring outage or a malformed payload that *fails open* (auto-approve) is a direct fraud loss. A pipeline with no defined failure behavior quietly becomes the weakest control in the chain.
- **No trail, no learning loop.** If analyst overrides aren't recorded against the original decision — who, what, why, when — there is no audit story and no labeled data to retrain on.

FraudLens replaces that workflow with an agent where **rules + ML produce one explained score, the gray band goes to humans, and every action is auditable**: APPROVE below 0.60, REVIEW into the analyst queue, DECLINE above 0.85 — and on any internal failure the system fails safe to REVIEW, never to approval.

---

## What value it provides

| Value | How |
|---|---|
| **Unified, tunable risk score** | `risk = clip(0.6 × ML_prob + 0.4 × rule_score, 0, 1)` with env-tunable band thresholds (`REVIEW_THRESHOLD`/`DECLINE_THRESHOLD`) — ops can re-tune the policy without touching the model. |
| **Rules catch what's obvious, ML catches what's subtle** | 8 deterministic rules (velocity burst, card testing, geo-hop, night-large, …) with explicit weights; a logistic-regression model handles the nuance. Either component degrades gracefully alone. |
| **Explainable by default** | Every decision returns rule hits **with evidence strings** ("prior-hour average $4.73/tx across 5 tx, now $490") plus signed per-feature contributions from the model — no SHAP service, no extra infra. |
| **Fails safe, never open** | Any scoring error (bad model, bad features, exception) returns `REVIEW` with `fallback: true` and holds the transaction for a human. There is no auto-approve-on-failure code path. |
| **Human-in-the-loop by design** | The REVIEW band lands in an analyst queue with approve/decline overrides and review notes; double-reviewing the same transaction is rejected server-side. |
| **Append-only audit trail** | Every auto decision, analyst override and system reset is written to an immutable audit table — the regulator question "how did you reach this?" has a first-class answer. |
| **Idempotent scoring** | Re-pushing the same `tx_id` returns the stored decision instead of re-scoring — duplicate webhooks can't poison velocity features or flip decisions. |
| **PII-minimal by construction** | The pipeline consumes only synthetic ids, amount, MCC, country, device and epoch timestamps — no card numbers, no names, no free-text merchant strings. |
| **Clean JSON for apps & dashboards** | One `POST /score` returns decision, risk score, rule hits, contributions, feature vector, thresholds and status — ready for any case-management tool. |

---

## How it works

On first start the agent generates a **scenario-driven synthetic dataset** (habitual cardholders plus planted fraud patterns: card-testing bursts, geo-hopping cash-outs, night raids, MCC abuse), engineers behavioral features, trains a logistic-regression model, and ships both into the scoring pipeline. At request time it runs a five-step pipeline:

```python
risk      = clip(0.6 * ml_prob + 0.4 * rule_score, 0, 1)   # unified score
decision  = APPROVE if risk < 0.60 else REVIEW if risk < 0.85 else DECLINE
fallback  = REVIEW on any scoring error                    # fail-safe, never auto-approve
```

### The five pipeline steps

1. **Feature engineering** — pull the cardholder's history from the store, compute velocity windows (1h/24h) and behavioral features for the incoming transaction.
2. **Rule engine** — evaluate 8 weighted heuristic rules against the engineered features; each hit carries its weight plus a human-readable evidence string.
3. **ML model** — logistic regression produces a fraud probability from the same feature vector (scaled numeric features + one-hot categoricals).
4. **Unified score** — `0.6 × ML + 0.4 × rules`, clamped to [0, 1], mapped to APPROVE / REVIEW / DECLINE by the configured thresholds.
5. **Decision + audit** — persist the transaction with decision, status and full explanation; append an audit entry; on any internal error, fail safe to REVIEW.

### Agent function reference

| Function | Module | Role |
|---|---|---|
| `generate_dataset()` | `data_prep.py` | Generates the labeled synthetic transaction stream: 300 habitual cardholders + planted fraud scenarios (card-testing bursts, geo-hops, night raids, MCC abuse) with 1–1.5% label noise |
| `build_features(df)` | `features.py` | Vectorized feature engineering over sorted history: rolling 1h/24h velocity windows, spend-vs-median, country/device change flags, night/web flags |
| `feature_row(tx, history)` | `features.py` | Builds the same feature vector for one live transaction + its stored history (the exact features the model was trained on) |
| `rule_hits(tx, feats)` | `rules.py` | Evaluates the 8 rules, returning rule, weight, reason and evidence per hit |
| `rule_score(hits)` | `rules.py` | Sums hit weights, clamped to [0, 1] |
| `train_model()` | `train.py` | Trains `ColumnTransformer(scaler + one-hot) → LogisticRegression(class_weight="balanced")`, evaluates hold-out metrics and decision-level precision/recall at the review band, writes the model card (`metrics.json`) |
| `ensure_artifacts()` | `scoring.py` | Auto-generates data + trains the model on first start if artifacts are missing |
| `score_transaction(tx, history)` | `scoring.py` | The core scorer: features → rules → ML → unified score → decision + reasons + contributions; wraps everything in the fail-safe to REVIEW |
| `_contributions(pipe, X)` | `scoring.py` | Extracts signed per-feature contributions from the linear model (coefficient × scaled value, one-hot groups folded back to base features) |
| `status_for(decision)` | `scoring.py` | Maps decisions to lifecycle states: `FINAL_APPROVED` / `FINAL_DECLINED` / `PENDING_FINAL` (REVIEW) |
| `init_db()` | `fraud_db.py` | Creates the SQLite schema (scored transactions, audit, seed bookkeeping) with WAL mode |
| `get_by_tx_id()` | `fraud_db.py` | Idempotency lookup — a replayed `tx_id` returns the stored decision |
| `user_history()` | `fraud_db.py` | Fetches the cardholder's prior transactions that feed velocity features |
| `insert_scored()` | `fraud_db.py` | Persists transaction + decision payload + status |
| `apply_review()` | `fraud_db.py` | Records an analyst override — only on `PENDING_FINAL` items (double-review rejected) |
| `append_audit()` | `fraud_db.py` | Append-only audit writer (`AUTO_DECISION` / `ANALYST_OVERRIDE` / `SYSTEM_RESET`) |
| `open_queue()` / `stats()` / `audit_entries()` | `fraud_db.py` | Analyst queue, KPI rollup, audit feed for the dashboard |
| `claim_seed()` | `fraud_db.py` | Race-safe seed-once guard so multi-worker starts seed the demo exactly once |
| `seed_demo()` | `main.py` | Replays 13 curated demo scenarios (clean → burst → geo-hop → night raid → takeover) through the real scoring pipeline |

### Feature engineering

| Feature | Meaning |
|---|---|
| `cnt_1h`, `sum_1h`, `cnt_24h` | Transaction count/sum in the prior hour / 24h (rolling windows over cardholder history) |
| `secs_since_prev` | Seconds since the cardholder's previous transaction |
| `amt_vs_median` | Amount vs. the cardholder's typical spend |
| `log_amt` | Log-scaled amount (heavy tail taming) |
| `country_change`, `device_change` | Country / device differs from the user's previous transaction |
| `is_web`, `is_night` | Web channel; 00:00–05:00 UTC |
| `mcc_5999` | Generic/telemarketing merchant flag |
| `country`, `device`, `mcc` | Categorical context (one-hot, unseen values tolerated) |

### Rule engine

| Rule | Weight | Fires when |
|---|---|---|
| `CARD_TESTING` | 0.40 | Micro-charge burst (≥3 tx in prior hour, avg < $25) followed by a larger charge |
| `HIGH_AMOUNT` | 0.35 | Single charge above $3,000 |
| `VELOCITY_BURST` | 0.30 | 5+ transactions within the prior hour |
| `GENERIC_MERCH` | 0.25 | MCC 5999 (generic/telemarketing) |
| `NONUS_WEB` | 0.20 | Web checkout from outside the US |
| `GEO_HOP` | 0.20 | Country change on a user already active in the last 24h |
| `NIGHT_LARGE` | 0.20 | Large charge during 00:00–05:00 UTC |
| `NEW_DEVICE` | 0.15 | First sighting of this device for the user |

### Architecture

```mermaid
sequenceDiagram
    participant U as User (UI / API)
    participant A as Agent (POST /score)
    participant F as Features (history windows)
    participant R as Rule engine
    participant M as ML model (LogReg)
    participant D as Store (SQLite)
    U->>A: POST /score {tx_id, user_id, amount, mcc, country, device, ts}
    A->>D: idempotency check on tx_id
    A->>F: pull cardholder history, build feature row
    F-->>A: velocity / behavioral features
    A->>R: rule_hits(features)
    R-->>A: hits + evidence + rule score
    A->>M: fraud probability
    A->>A: unified score → APPROVE / REVIEW / DECLINE
    A->>D: store decision + append audit entry
    A-->>U: explained JSON (risk, rule hits, contributions, reasons)
    U->>D: POST /review — analyst override on a REVIEW item
    D->>D: status FINAL, audit records analyst + note
```

```mermaid
flowchart LR
    A[POST /score] --> B{tx_id seen before?}
    B -- yes --> R2[Return stored decision<br/>idempotent replay]
    B -- no --> C[Feature engineering<br/>velocity + behavioral]
    C --> D[Rule engine<br/>8 weighted rules]
    C --> E[ML model<br/>fraud probability]
    D --> F["Unified risk 0.6·ML + 0.4·rules"]
    E --> F
    F --> G{"risk < 0.60?"}
    G -- yes --> H[APPROVE]
    G -- "0.60 ≤ risk < 0.85" --> I[REVIEW → analyst queue]
    G -- "risk ≥ 0.85" --> J[DECLINE]
    I --> K[Human override<br/>approve / decline + note]
    H & I & J --> L[Append-only audit]
```

---

## Interface

### Web dashboard (`http://127.0.0.1:8084`)

The dashboard is a self-contained page (no build step) organized in two columns: the scoring flow on the left, the analyst-ops flow on the right.

| Panel | What it shows | How to use it |
|---|---|---|
| **KPI strip** | Transactions scored, approval rate, awaiting review, declined, confirmed fraud (analyst), model AUC | Live health check of the whole system — refreshes after every action |
| **Score a transaction** | Amount, MCC, country, device form + five scenario chips | Score manually or click a scenario chip to replay a full fraud pattern step by step |
| **Decision report** | Risk gauge, decision banner, ML-vs-rules breakdown bars, rule-hit chips with evidence, signed feature contributions, reasons list, feature table, raw JSON | The explanation surface — every number that produced the verdict, in the order it was produced |
| **Scoring pipeline trace** | The five pipeline steps with what each produced (feature vector, rule hits + score, fraud probability, unified formula, decision) | Watch the agent reason in real time |
| **Review queue** | REVIEW-band transactions with evidence chips, analyst identity input, review note field, Approve/Decline override buttons | The human decision console — enter your identity, optionally add a note, then override |
| **Audit trail** | Append-only feed: `AUTO_DECISION`, `ANALYST_OVERRIDE`, `SYSTEM_RESET` with actor, decision and timestamp | The regulator view — nothing here can be edited or deleted |
| **Recent decisions** | Latest transactions with amount, geo/device, user, risk, decision, status (`auto-approved`, `auto-declined`, `awaiting review`, `fraud confirmed`) | Post-override status changes are visible here instantly |
| **Model card** | ROC/PR AUC, decision-level precision/recall at the review band, feature-importance shares, the score formula | Transparency about the model behind the scores |
| **Rule catalog** | The 8 rules, their weights and what they look for | The policy layer, documented in-product |
| **Reset demo** | Wipes and reseeds the demo store | Fresh start (guarded by `ENABLE_ADMIN_RESET`) |

![FraudLens dashboard — pristine seeded state: KPIs, review queue with rule evidence, recent decisions, audit trail](docs/assets/01-dashboard-overview.png)

![Decision report after a card-testing burst — DECLINE at 0.88 with velocity + card-testing rule evidence and ML contributions](docs/assets/02-decision-report.png)

![Human-in-the-loop closes the loop — night raid reviewed, fraud confirmed by the analyst, audit trail records the override](docs/assets/03-review-audit-loop.png)

### Guided tour — scoring a transaction

**Step 1 — open the dashboard.** First start generates the dataset, trains the model and seeds 13 demo transactions through the real pipeline. The KPI strip shows the seeded mix: 13 transactions, 62% approval, 2 awaiting review, 3 auto-declined, AUC 0.873. The review queue already holds two items with their rule evidence attached, and the audit trail shows every auto decision the engine just made.

![Guided tour step 1 — the dashboard as it loads: KPIs, queue with evidence, recent decisions, audit trail](docs/assets/walkthrough-1-overview.png)

**Step 2 — a clean purchase (APPROVE).** Click the **Clean purchase** chip: $64.20, restaurant MCC, US, iOS. The report renders a green APPROVE — unified risk 0.11 (ML 0.18 × 0.6, no rule hits). The top ML contributions show what a *normal* transaction looks like to the model: country and recency push the score down.

![Guided tour step 2 — clean purchase auto-approved at 0.11](docs/assets/walkthrough-2-clean-approve.png)

**Step 3 — a card-testing burst (DECLINE).** Click **Card-testing burst**: the agent replays five micro-charges ($1.99–$8.80 across 50 minutes) then a $489.99 cash-out for the *same synthetic user*. The velocity features fire: 5 tx in the prior hour, prior-hour average $4.73/tx against a $490 charge. Two rules hit (`VELOCITY_BURST` w0.30, `CARD_TESTING` w0.40), the model outputs probability 1.0 — unified risk 0.88 → auto-DECLINE with the full evidence chain on screen.

![Guided tour step 3 — card-testing burst auto-declined at 0.88 with rule evidence](docs/assets/walkthrough-3-burst-decline.png)

**Step 4 — a geo-hop (DECLINE).** Click **Geo-hop takeover**: a $95 US/iOS baseline, then minutes later a $1,750 BR/web charge for the same user. `GEO_HOP` ("country change after 1 tx in prior 24h"), `NEW_DEVICE`, `NONUS_WEB` and `GENERIC_MERCH` all hit — rules contribute 0.80 of the score, the model agrees (ML 0.98) — unified risk 0.91 → DECLINE.

![Guided tour step 4 — geo-hop declined at 0.91 with the GEO_HOP rule firing](docs/assets/walkthrough-4-geohop-decline.png)

**Step 5 — a night raid (REVIEW).** Click **Night raid**: $2,480, generic MCC, Germany, web, timestamped 03:10 UTC. This one lands in the gray band — rules 0.65, ML 0.84 → unified risk 0.77 → REVIEW. The banner explains the policy: *queued for an analyst override*. The transaction now sits in the review queue with its evidence chips.

![Guided tour step 5 — night raid held for review at 0.77](docs/assets/walkthrough-5-night-review.png)

**Step 6 — an account-takeover cash-out (DECLINE).** Click **Account-takeover cash-out**: routine $60 activity, then $4,300 from Brazil on web hours later. Five rules fire at once (`HIGH_AMOUNT`, `GENERIC_MERCH`, `NONUS_WEB`, `GEO_HOP`, `NEW_DEVICE`) — rules contribute the maximum 0.40, ML pushes 0.999 → unified risk 1.00, the strongest DECLINE the engine can produce.

![Guided tour step 6 — account-takeover cash-out declined at the maximum 1.00 risk](docs/assets/walkthrough-6-takeover-decline.png)

**Step 7 — the human decision + audit.** In the **Review queue**, keep the analyst identity (`j.doe@bank.com`), add an optional review note, and click **Decline (confirm fraud)** on the night raid. The transaction's status flips to *fraud confirmed* in Recent decisions, the KPI strip moves to 1 confirmed fraud, and the audit trail writes the `ANALYST_OVERRIDE` entry — actor, from-REVIEW-to-DECLINE, note, timestamp — directly beneath the engine's original `AUTO_DECISION`. The full story of that transaction is now one readable feed: *machine held it → human confirmed it → immutable record.*

![Guided tour step 7 — analyst override recorded, fraud confirmed, audit trail shows the machine and human decisions side by side](docs/assets/walkthrough-7-review-audit.png)

### REST API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/score` | Score one transaction: features → rules → ML → unified decision. Body: `{"tx_id": 1001, "user_id": 501, "amount": 2480.0, "mcc": 5999, "country": "DE", "device": "web", "ts": 1797736200}` |
| `GET` | `/queue` | Transactions in the REVIEW band awaiting an analyst override |
| `POST` | `/review` | Analyst override. Body: `{"tx_id": 900040, "analyst": "j.doe@bank.com", "decision": "DECLINE", "note": "confirmed not traveling"}`. Rejects double-review (409) |
| `GET` | `/audit` | Append-only audit trail (auto decisions, overrides, resets) |
| `GET` | `/tx/recent` | Latest scored transactions |
| `GET` | `/stats` | KPI rollup: totals, approval rate, confirmed fraud, fallback count, model AUC, active thresholds |
| `GET` | `/model` | Model card: metrics, feature importance, rule catalog |
| `GET` | `/health` | Liveness: database + model checks (503 when degraded) |
| `POST` | `/admin/reset` | Reseed demo data (guarded by `ENABLE_ADMIN_RESET`) |
| `GET` | `/` | The dashboard |

```bash
# Score a suspicious night raid (auto-runs the full flow and explains itself)
curl -X POST http://127.0.0.1:8084/score \
     -H 'Content-Type: application/json' \
     -d '{"tx_id": 1001, "user_id": 501, "amount": 2480.0, "mcc": 5999,
          "country": "DE", "device": "web", "ts": 1797736200}'

# See the review queue, then confirm fraud as the analyst
curl -s http://127.0.0.1:8084/queue | jq
curl -X POST http://127.0.0.1:8084/review \
     -H 'Content-Type: application/json' \
     -d '{"tx_id": 900040, "analyst": "j.doe@bank.com", "decision": "DECLINE",
          "note": "cardholder confirmed not traveling"}'
```

The score response is a single structured JSON: `risk_score`, `decision`, `status` (`FINAL_APPROVED` / `FINAL_DECLINED` / `PENDING_FINAL` / `OVERRIDDEN_*`), `rule_score`, `ml` (probability + signed contributions), `rule_hits[]` (rule, weight, evidence), `features`, `reasons[]`, `fallback`, `thresholds`, `policy` — everything a case-management UI or a regulator needs.

---

## Usage

**Prerequisites:** Python 3.11+. No external services — the dataset, model training and store are all local.

**Install & run** (Windows; on macOS/Linux use `.venv/bin/`):

```bash
cd "Finance Agents/fraud-detection/fraud-detection-agent"
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn main:app --port 8084
```

First start generates the synthetic dataset (`data/tx.csv`), trains the model (`model/fraud_lr.joblib` + `model/metrics.json`) and seeds 13 demo transactions through the real pipeline. Then walk the **guided tour** above — clean purchase → card-testing burst → geo-hop → night raid → account takeover → analyst override — each scenario chip replays a complete fraud pattern through the live engine.

**Configuration** (`.env`, gitignored):

| Var | Default | Role |
|---|---|---|
| `REVIEW_THRESHOLD` | `0.60` | Unified score at/above which transactions route to the analyst queue |
| `DECLINE_THRESHOLD` | `0.85` | Unified score at/above which transactions auto-decline |
| `ENABLE_ADMIN_RESET` | `true` | Lock the `/admin/reset` endpoint for shared deployments |
| `FRAUD_DB_PATH` | `./fraud.db` | SQLite location (the Docker image sets `/data/fraud.db`) |

**Model reference** (synthetic labeled data, held-out test set): ROC AUC **0.873**, PR AUC **0.798**, decision-level precision **0.945** / recall **0.627** at the review band — the flagged population is ~95% pure while catching the majority of planted fraud; the queue keeps analyst volume bounded. The top signal features are country context, prior-hour velocity, MCC and spend-vs-median.

**Docker:** see [DEPLOYMENT.md](DEPLOYMENT.md) — `deploy/docker-compose.yml` runs the validated production-style stack (non-root container, persistent volume, models trained at build, optional nginx TLS profile on :8443).

---

## Security & guardrails

- **Fail-safe to REVIEW** — any scoring exception (model missing, features broken, bad payload shape) returns `REVIEW` with `fallback: true` and never approves. The failure mode is a queue item, not a fraud loss.
- **Deterministic policy, two independent signals** — rules and ML each contribute to the unified score with fixed weights; neither can silently override the other, and thresholds are explicit, versioned configuration.
- **Idempotency by `tx_id`** — replayed transactions return the stored decision; duplicate pushes cannot re-trigger scoring or distort velocity features.
- **Server-side review integrity** — overrides are only accepted on `PENDING_FINAL` items; a second review returns 409; the analyst identity and note are persisted with the decision.
- **Append-only audit** — auto decisions, overrides and resets are recorded with actor, decision, risk snapshot and detail; nothing is updated or deleted.
- **Input validation at the boundary** — amount must be positive, MCC a 4-digit code, country a 2-letter code, device from a fixed set, timestamps epoch seconds; identity strings are stripped to a safe charset before storage.
- **PII-minimal by design** — no card numbers, names or free-text merchant fields exist anywhere in the pipeline; synthetic ids only.
- **Guarded admin surface** — `/admin/reset` is disabled unless explicitly enabled; the API itself is a lab artifact with no auth (see the known-limits note).
- **Known limits (by design, it's a lab)** — data is synthetic and scenario-driven; the model retrains only on restart (no online learning); thresholds are global (no per-segment policies); the audit trail has no retention/export tooling.

---

## From lab to production — the autonomy ladder

| Level | Milestone | What it takes |
|---|---|---|
| **L0 — this lab** | Synthetic transactions, local training, single-analyst queue, SQLite audit | ✅ done |
| **L1 — real integrations** | Live authorization stream, real cardholder history store (Postgres), per-user baselines at scale | Event-bus consumer, streaming feature store, data contracts |
| **L2 — human-in-the-loop at scale** | Role-based queues (senior review for high-value), SLA timers, case management integration, API auth + RBAC, immutable audit exports | Identity provider, queue-state machine, case APIs |
| **L3 — scheduled autonomy** | Scheduled retraining with drift checks, threshold back-testing, alerting on fallback spikes, shadow-mode evaluation of new rules | Job scheduler, telemetry stack, golden-set evals against confirmed-fraud outcomes |
| **L4 — production fraud platform** | Multi-tenant policies, per-merchant rules, graph features (mule rings), regulator-ready audit packages, model risk management | Compliance sign-off, feature-store platform, containers + CI/CD, secrets manager |

The feature schema, rule engine, unified-score policy, review workflow and audit model built here carry forward unchanged — production work is swapping the synthetic stream for a live authorization feed and wrapping the flow in the L1–L4 operational layers.

**This repo already ships the container layer.** A production-grade deployment — Docker image (non-root, healthchecked, models trained at build), persistent volume, TLS termination via nginx with rate limiting — is included and validated end-to-end. See [DEPLOYMENT.md](DEPLOYMENT.md) for the lab→production delta, quick start, backups, security checklist and go-live list.

---

## Project layout

```
fraud-detection-agent/
├── data_prep.py       # scenario-driven synthetic dataset generator (labeled, seed-fixed)
├── features.py        # behavioral + velocity feature engineering over cardholder history
├── rules.py           # 8 weighted heuristic rules with evidence strings
├── train.py           # LogReg training pipeline → model + metrics.json (model card)
├── scoring.py         # unified score: 0.6·ML + 0.4·rules, explanations, fail-safe
├── fraud_db.py        # SQLite store: scored transactions, review queue, append-only audit
├── main.py            # FastAPI service (dashboard + clean JSON API)
├── static/index.html  # analyst dashboard (self-contained, no build step)
├── requirements.txt   # fastapi · uvicorn · sqlalchemy · pandas · scikit-learn
├── deploy/            # production assets: Dockerfile (trains at build), docker-compose, nginx TLS
├── DEPLOYMENT.md      # production-grade deployment guide (validated end-to-end with Docker)
├── .env               # local config (gitignored)
└── docs/assets/       # screenshots, guided-tour frames + demo.gif
```

---

*Built as **Lab 2: Fraud Detection Agent** in the AI Harness track — the classic score → explain → review → audit fraud-ops workflow, with deterministic guardrails, an explainable ML blend, and a human decision on every gray-zone transaction.*

*Authored by **Sanjeet Sharma** (CISSP) · [LinkedIn](https://www.linkedin.com/in/sanjeet-sharma-cissp-17b68570/) · [GitHub](https://github.com/SharmaSanjeet) · [MIT License](../../../LICENSE)*
