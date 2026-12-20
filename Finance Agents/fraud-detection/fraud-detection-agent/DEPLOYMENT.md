# FraudLens — Production Deployment Guide

This guide takes FraudLens from its lab form (SQLite file, local `uvicorn`) to a
production-ready single-node deployment: a Docker image that trains the model at build
time, a persistent volume for the decision store and audit trail, TLS termination, and
hardened configuration.

The application code is identical in both settings — the delta is entirely in how it is run.

---

## 1. Lab vs. production: what changes

| Concern | Lab (default) | Production (this guide) |
|---|---|---|
| Database | SQLite file (`fraud.db`) next to the code | SQLite (WAL) on a named Docker volume at `/data/fraud.db` |
| Model | Auto-trained on first start (~10 s) | Trained at image build (deterministic, seed 42); container starts warm |
| Process | `uvicorn main:app` (dev) | uvicorn, 2 workers, `--proxy-headers`, non-root container |
| Admin reset | `POST /admin/reset` enabled | **Disabled** via `ENABLE_ADMIN_RESET=false` |
| Health | Not monitored | `/health` wired into Docker HEALTHCHECK + load balancer |
| Transport | Plain HTTP on 8084 | TLS 8443 via bundled nginx (or your own proxy) |
| Backups | Copy `fraud.db` | Volume snapshot / SQLite backup job |

What does **not** change: every risk score, rule hit, and decision still comes from
deterministic, explainable code. There is no LLM and no external call in the scoring path —
latency is milliseconds and the decision is reproducible byte-for-byte from the stored features.

---

## 2. Reference architecture

```mermaid
flowchart LR
    U[Analyst browser] -->|HTTPS 8443| N[nginx TLS]
    N -->|HTTP 8084| A[app: uvicorn x2 workers]
    A -->|SQLite WAL| D[(/data volume\nfraud.db)]
    subgraph host[Single Docker host]
        N
        A
        D
    end
```

- **app** is the FraudLens FastAPI service: scoring, review queue, audit log.
- The **decision store** holds every scored transaction (features, rule hits, contributions)
  and the append-only audit table; velocity features read user history from it, so restarts
  lose nothing.
- **nginx** (optional `tls` compose profile) terminates TLS and rate-limits. Any existing
  reverse proxy (ALB, Envoy, Caddy, corporate gateway) works equally well.

---

## 3. Quick start (single node with Docker Compose)

Prerequisites: Docker 24+ with Compose v2.

```bash
cd deploy
cp .env.production.example .env      # review APP_PORT + thresholds
docker compose up -d --build
curl http://localhost:8084/health
```

`/health` returns `{"ok": true, "checks": {"database": true, "model": true}}` and 503 when
either check fails. The model is trained during `docker build`, so the first request is fast.

Then open `http://localhost:8084/` for the dashboard.

### With TLS via the bundled nginx

```bash
mkdir -p deploy/certs
# Put fullchain.pem and privkey.pem in deploy/certs (self-signed or your CA)
docker compose --profile tls up -d
# Dashboard now on https://localhost:8443/
```

For a real certificate, point certbot/acme.sh at this host or terminate TLS at your cloud load
balancer and skip the nginx service entirely.

---

## 4. Configuration

All configuration is environment variables — no config files to mount.

| Variable | Where | Default | Purpose |
|---|---|---|---|
| `FRAUD_DB_PATH` | app | `./fraud.db` | SQLite location; compose points it at the `/data` volume |
| `DATABASE_URL` | app | SQLite from `FRAUD_DB_PATH` | Override to point at Postgres (requires `psycopg` in the image) |
| `REVIEW_THRESHOLD` | app | `0.60` | Risk at/above which transactions are held for analyst review |
| `DECLINE_THRESHOLD` | app | `0.85` | Risk at/above which transactions are auto-declined |
| `ENABLE_ADMIN_RESET` | app | `true` (lab) | Set `false` in production to disable `POST /admin/reset` (compose does this) |
| `APP_PORT` | host mapping | `8084` | Host port for the app; change to avoid collisions |

Secrets: there are none to configure — no model keys, no external services. For cloud
deployments, thresholds and ports can come from your platform's config system; the
application does not care where they come from.

---

## 5. Database: schema, backups, and the Postgres path

**Schema creation is automatic.** On startup, `fraud_db.init_db()` creates `scored_tx`
and `audit` (plus a one-time seed-claim row so demo seeding runs exactly once, even with
multiple workers). A fresh database is therefore self-provisioning — no manual migration step.

**Backup (nightly recommended):**

```bash
docker compose exec -T app python -c \
  "import sqlite3,shutil; shutil.copy('/data/fraud.db','/tmp/fraud.db')" && \
docker cp $(docker compose ps -q app):/tmp/fraud.db backup-$(date +%F).db
```

For large stores prefer the SQLite online-backup API (`sqlite3.Connection.backup`) — the copy
above is fine for lab-scale volumes. Test your restore quarterly; an untested backup is not a backup.

**Postgres path.** The store speaks SQLAlchemy, so `DATABASE_URL=postgresql+psycopg://...`
moves decisions, the review queue and the audit trail to Postgres unchanged (the schema uses
portable types). Add `psycopg[binary]` to the image requirements first, then re-point the
compose `app` service. Keep velocity history queries indexed on `user_id` for production volumes.

---

## 6. The fail-safe contract (production behavior)

- **Never auto-approve on failure.** If feature engineering or inference raises, `/score`
  returns `decision: REVIEW` with `fallback: true` and *no* risk score — the transaction is
  persisted, audited (`AUTO_DECISION`), and queued for a human. A degraded engine holds
  traffic; it does not wave it through.
- **Idempotent scoring.** A `tx_id` that was already scored returns the stored decision
  (`idempotent_replay: true`) instead of re-running — duplicate pushes can't double-count
  velocity or flip a decision.
- **Immutable audit.** The `audit` table has no update or delete code path; every auto
  decision and analyst override is written once with actor, before→after, and note.
- **Input sanity.** Pydantic rejects zero/negative or absurd amounts, non-4-digit MCCs,
  malformed countries, and oversized strings before anything reaches the model.

---

## 7. Security hardening checklist

FraudLens ships **without authentication** — it is a demo/lab product. Before pointing it at
real traffic, complete every item below:

- [ ] **Put it behind SSO.** Deploy an auth proxy (OAuth2 Proxy, Pomerium, Cloudflare Access) or
      your corporate gateway in front of the app. All endpoints trust the network boundary today.
- [ ] **TLS everywhere.** The bundled nginx profile or your existing proxy. Never ship the
      plain-HTTP port past the host.
- [ ] **`ENABLE_ADMIN_RESET=false`.** The compose file does this. `POST /admin/reset` wipes all
      state and must be off in production.
- [ ] **Analyst identity is a free-text field, not a login.** Bind it to your IdP (SSO proxy
      header, mTLS client cert) before real use — the audit trail is only as trustworthy as the
      identity behind it.
- [ ] **Rate limiting.** The bundled nginx config rate-limits by IP (120 req/min, burst 40);
      enforce equivalent limits at your proxy if you skip nginx.
- [ ] **No PANs, by construction.** The schema and examples deliberately avoid card numbers —
      keep it that way; scoring needs amount, MCC, country, device and time only.
- [ ] **Image hygiene.** The app image runs as non-root uid 10001 with no shell tools beyond the
      Python runtime; scan it in CI (Trivy, Grype) and pin the base image digest.
- [ ] **Thresholds are policy.** `REVIEW_THRESHOLD` / `DECLINE_THRESHOLD` directly change how
      much traffic humans see — treat changes like production config, not code defaults.

---

## 8. Observability

- **`GET /health`** — liveness/readiness: database + model required (503 on failure). Wire it
  into Docker HEALTHCHECK (already done), Kubernetes probes, or your load balancer.
- **`GET /stats`** — operational KPIs: scored count, approval rate, queue depth, declines,
  confirmed fraud, fallback count. Scrape it on an interval for a dashboard.
- **Logs** — uvicorn access logs go to stdout; ship with your host's log driver.
- **The decision record** — every scored transaction stores its features, rule hits, ML
  contributions and thresholds used; that row is the primary forensic artifact for
  "how was this decision produced".
- **Suggested metrics to add** (not wired in the lab): score latency histogram, fallback
  counter rate, queue depth alerting, override-rate by rule.

---

## 9. CI/CD sketch

A minimal pipeline for this repository:

```yaml
# .github/workflows/deploy.yml (sketch — adapt to your platform)
jobs:
  build-and-test:
    steps:
      - run: pip install -r requirements.txt
      - run: python data_prep.py && python train.py          # deterministic build
      - run: python -c "import features, rules, scoring, fraud_db, main"  # import smoke test
  build-image:
    needs: build-and-test
    steps:
      - run: docker build -f deploy/Dockerfile -t fraudlens:$GIT_SHA .
      - run: trivy image --exit-code 1 --severity HIGH,CRITICAL fraudlens:$GIT_SHA
  deploy:
    needs: build-image
    steps:
      - run: docker compose up -d --build   # or push to registry and pull on the host
```

Keep one immutable image per commit; vary only environment between environments.

---

## 10. Go-live checklist

1. `deploy/.env` reviewed; thresholds agreed with fraud-ops capacity planning.
2. `docker compose up -d --build` succeeded; `docker compose ps` shows app healthy.
3. `curl /health` → `{"ok": true, "checks": {"database": true, "model": true}}`.
4. One end-to-end scenario executed: score a burst, override a REVIEW item, confirm the audit
   entry; the double-review guard rejected a second override as expected.
5. Backups configured and **one restore tested**.
6. TLS active; `ENABLE_ADMIN_RESET=false` confirmed (`POST /admin/reset` returns 403).
7. Auth proxy in front (or the deployment explicitly labeled demo-only on an internal network).

## 11. Rollback

- **App:** `git checkout <previous-tag> && docker compose up -d --build`. Decisions and audit
  live on the volume; rollback is a rebuild, not a data migration.
- **Model:** the pipeline is trained inside the image — a model change is an image change, so
  rollbacks are trivially consistent (score + model always ship together).
- **Thresholds:** environment variables — revert via `deploy/.env` and `docker compose up -d`.

---

## 12. Known gaps (stated honestly)

- **No authentication/RBAC in the app itself.** Mitigation is external (SSO proxy). Analyst
  identity is currently a free-text field, not a login.
- **Single node.** Compose targets one host; SQLite locks writes per-worker window. For scale,
  move to Postgres via `DATABASE_URL` and run multiple app replicas — the only code change is
  the connection string.
- **In-memory velocity vs. multiple workers** is a non-issue here (history lives in the store),
  but extreme-rate scoring should batch velocity computation rather than re-reading history
  per request.
- **Demo seeding** on first boot runs synthetic scenarios through the live pipeline; reset via
  the API, or start with a pre-created database for a cold start.
- **No drift monitoring.** The model card shows offline metrics; production wants score-
  distribution and override-rate tracking (L3 on the roadmap).
