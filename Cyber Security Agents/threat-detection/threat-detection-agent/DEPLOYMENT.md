# ThreatLens — Deployment Guide

Production-style deployment of the Cyber Threat Detection Agent: a non-root Docker
image with a persistent event/alert store, health checks, and optional TLS
termination with rate limiting. Validated pattern from the FraudLens deployment,
reused end-to-end.

## What the container layer gives you

| Concern | How ThreatLens addresses it |
|---|---|
| **Persistence** | The SQLite store (events, alerts, audit, suppressions) lives on the `threatdata` volume — restarts keep the full case history and triage state. |
| **Least privilege** | Runs as the system user `threatlens` (uid 10001), no shell, no root. |
| **Health** | `HEALTHCHECK` polls `GET /health` every 30s; orchestrators see degraded state early. |
| **Proxy correctness** | Uvicorn starts with `--proxy-headers` so analyst IPs survive nginx. |
| **Noise discipline** | `ENABLE_ADMIN_RESET` is forced `false` in the compose stack — no accidental demo wipes in production. |
| **TLS** | The optional nginx profile terminates TLS 1.2/1.3 with per-IP rate limiting and a non-buffering SSE route. |

## Quick start (Docker)

```bash
cd "Cyber Security Agents/threat-detection/threat-detection-agent"
docker build -f deploy/Dockerfile -t threatlens .

# standalone container
docker run -d --name threatlens -p 8104:8104 \
  -v threatdata:/data threatlens
curl http://localhost:8104/health
```

Or the full stack:

```bash
cd deploy
cp .env.production.example .env   # review values first
docker compose up -d --build
curl http://localhost:8104/health
```

First boot replays `data/logs/samples.jsonl` through the real pipeline (unless
`TL_SEED_ON_EMPTY=false`), so the dashboard is populated immediately.

## TLS profile

```bash
mkdir -p deploy/certs            # drop server.crt / server.key here
docker compose --profile tls up -d
curl -k https://localhost:8443/health
```

The bundled [nginx.conf](nginx.conf) rate-limits to 25 r/s per client IP (burst 60),
passes `X-Forwarded-*`, and disables buffering on `/stream/` so the SSE live feed
survives the proxy.

## Configuration reference

All variables are optional; see [.env.example](../.env.example) for the full list.

| Var | Default | Notes |
|---|---|---|
| `TL_DB_PATH` | `./threatlens.db` | image sets `/data/threatlens.db` on the volume |
| `TL_MAX_EVENTS` | `100000` | normalized events retained (oldest pruned) |
| `TL_DEDUP_WINDOW_S` | `600` | repeat hits merge into the open case |
| `TL_ANOM_FAIL_SPIKE` / `TL_ANOM_SPIKE_WINDOW_S` | `6` / `120` | auth-flood anomaly threshold |
| `TL_SWEEP_MIN_TARGETS` / `TL_SWEEP_WINDOW_S` | `8` / `120` | sweep anomaly threshold |
| `TL_SEED_ON_EMPTY` | `true` | replay the sample dataset on first boot |
| `ENABLE_ADMIN_RESET` | `true` | compose stack forces `false` |

## Backups

The whole durable state is one SQLite file + WAL on the volume:

```bash
docker run --rm -v threatdata:/data -v "$PWD:/backup" alpine \
  sh -c "cd /data && sqlite3 threatlens.db '.backup /backup/threatlens-$(date +%F).db'"
```

Stop writes during backup (`docker compose stop app`) if you need a strictly
consistent snapshot. Rule packs (`rules/`, `allow/`) are versioned in git — restore
them with a checkout, not from the volume.

## Security checklist before exposing beyond localhost

- [ ] Front with the TLS profile (or an equivalent gateway); do not serve plain HTTP.
- [ ] Add an identity layer (SSO/mTLS/API keys) — the lab ships **no auth by design**; the API is unauthenticated.
- [ ] Set `ENABLE_ADMIN_RESET=false` (compose does this).
- [ ] Restrict ingress to the SOC network segment; the ingest endpoint accepts arbitrary log text.
- [ ] Cap request sizes (nginx `client_max_body_size 2m` is included).
- [ ] Ship the SQLite WAL to durable storage (see backups) or swap `store.py` for Postgres (schema is deliberately simple).
- [ ] Replace the toy enrichment in `enrich.py` with a real DNS/GeoIP/WHOIS provider before analyst use.

## Lab → production delta

| Lab (this repo) | Production |
|---|---|
| SQLite, single node | Postgres/clickhouse event store; alert service horizontally scaled |
| In-memory sliding window + anomaly trackers | Streaming engine (Kafka/Flink) or Redis-backed state |
| File-based YAML rule packs + hot reload | Rule management UI, versioned packs, unit-tested detections |
| Toy enrichment stubs | MISP/OpenCTI/VT integrations with caching + quotas |
| No auth | SSO + RBAC, per-analyst case assignment, SLA timers |
| SSE dashboard | Case-management integration (Jira/ServiceNow), webhook paging |

The detection contract (ECS-like events → rules/anomalies → scored, deduplicated,
MITRE-tagged alerts with timelines and audit) carries forward unchanged.

---

*Authored by **Sanjeet Sharma** (CISSP) · [LinkedIn](https://www.linkedin.com/in/sanjeet-sharma-cissp-17b68570/) · [GitHub](https://github.com/SharmaSanjeet)*
