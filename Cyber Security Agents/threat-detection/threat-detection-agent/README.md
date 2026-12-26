# ThreatLens — Cyber Threat Detection Agent

> **Lab 1 of the AI Harness agentic-apps track.** An agent that answers *"Is something bad happening on this network right now — and what exactly do I do about it?"* — ingests polyglot logs (JSON, CEF, RFC3164 syslog), normalizes everything into one ECS-like event shape, runs Sigma-like rules (including multi-stage sequence correlation) plus behavioral anomalies, scores and deduplicates the hits into real alert cases, tags MITRE ATT&CK, extracts IOCs, and serves a triage API with suppressions, enrichment, response playbooks, STIX export and an append-only audit trail. In business terms: it turns a raw log firehose into **investigable, explained, human-ready alert cases** — the machine watches everything, explains what it found, and the analyst owns every decision.

![Python](https://img.shields.io/badge/python-3.11%2B-blue) ![FastAPI](https://img.shields.io/badge/FastAPI-REST%20%2B%20SSE-009688) ![SQLite](https://img.shields.io/badge/store-SQLite%20WAL-blue) ![Rules](https://img.shields.io/badge/rules-Sigma--like%20YAML-8b5cf6) ![ATT&CK](https://img.shields.io/badge/MITRE-ATT%26CK%20mapped-red)

![ThreatLens demo — seeded alert queue, brute-force case with ATT&CK mapping and playbook, KQL-lite hunt, live port-sweep landing in the queue](docs/assets/demo.gif)

**Taxonomy:** Segment `Cyber Security Agents` → Category `Threat Detection` → Sub-category `Threat Detection & Triage`

---

## The problem it solves

Every SOC runs some version of the same pipeline — collect logs, normalize them, match detections, triage the hits, document the response. Doing that with a bare script breaks in four predictable ways:

- **Polyglot logs, no shared shape.** Firewalls speak CEF, Linux boxes speak RFC3164 syslog, apps emit JSON. A detector written for one format is blind to the rest, and without a common schema there is no single rule surface or query language — every integration starts from scratch.
- **Sequence attacks slip past single-event rules.** A brute force is invisible event-by-event (each failed login looks routine); only correlation — *N failures then a success for the same source/target/user inside a window* — catches the compromise. And naive re-scanning re-fires the same case on every pass, drowning the queue in duplicates.
- **Raw detections aren't triageable.** "Regex matched" is not an alert. Analysts need a severity + score, MITRE ATT&CK context, extracted IOCs, the event timeline and a next-steps playbook — otherwise every investigation starts from zero and nothing is consistent.
- **Noise drowns the signal.** Backup jobs, resolver appliances and authorized scanners generate endless benign alerts. Without suppressions that expire, allowlists that egress rules can override, and an audit trail of every change, teams either drown or quietly stop trusting the queue.

ThreatLens replaces that workflow with an agent where **every format becomes one event shape, detection means rules + anomalies with real correlation, every hit becomes an explained case, and humans own the triage** — with the noise controls and audit trail a real queue needs.

---

## What value it provides

| Value | How |
|---|---|
| **Polyglot ingest, auto-detected** | One `POST /ingest` accepts JSON records (single or batch ≤1000), raw CEF lines (header + extension + `cs1Label` semantics) and RFC3164 syslog with sshd heuristics — the format is detected per record, and malformed lines come back in an `errors` list instead of vanishing. |
| **One event shape** | Everything is normalized to an ECS-like shape (`@timestamp`, `event.action`, `source.ip`, `destination.ip`, `user`, `user_agent`, …) with IP validation, port casting and ISO/epoch/RFC3164 timestamp parsing. |
| **Sigma-like rule engine** | YAML rule packs with `all` / `any` / `sequence` stages, `window_s`, `count_gte`, same-fields correlation, `*_regex` conditions — authored with friendly raw keys, hot-reloadable via `POST /rules/reload`. |
| **Sequence correlation done right** | Stages group by the rule's `same` fields (source/destination/user tuples), windows anchor on **event time** (so replayed samples fire), and a stage only completes when the triggering event itself closes the chain — re-runs don't re-fire closed sequences. |
| **Behavioral anomalies** | Auth-failure rate spikes per source IP and multi-target connection sweeps (distinct destinations per source), tracked over event-time windows — catching attacks that no static rule enumerates. |
| **Scored, deduplicated cases** | `score = base(severity) + min(10, 3·IOCs) + min(5, 2·(occurrences−1))` capped at 100; repeat hits inside the dedup window escalate the existing case (`seen ×N`) instead of spawning duplicates; closed cases never absorb new hits. |
| **MITRE ATT&CK on every case** | Tactics + sub-techniques resolved to names and linked to attack.mitre.org — the analyst sees `TA0006 · Credential Access / T1110 · Brute Force`, not opaque ids. |
| **IOC extraction incl. defanged text** | IPv4, domains, emails, URLs and SHA-256/SHA-1/MD5 hashes pulled from messages and URL fields, with `[.]` / `(.)` / `dot` defang decoding — threat-intel feeds paste right in. |
| **Noise control that remembers itself** | File + runtime suppressions (`when` conditions + expiry + reason), an IP allowlist that egress rules can explicitly override (`ignore_allowlist: true`), and every suppression change audited. |
| **Triage with an audit trail** | Acknowledge / close lifecycle with actor + note, recorded append-only alongside every engine action — the "who knew what, when" question has a first-class answer. |
| **Investigation tooling** | KQL-lite search (`field:value AND`, `/regex/`, `"phrase"`, `wild*`), a per-entity risk ledger, IOC enrichment (internal / suspicious / dynamic-DNS flags), phased response playbooks per detection, STIX 2.1 bundle export. |
| **Live by default** | SSE stream pushes new cases to the dashboard the second they're created; deep links (`/#A000012`, `/?q=<query>`) open a case or run a hunt straight from a chat message or ticket. |

---

## How it works

On first boot the agent loads its rule packs, replays the 26-event sample stream (`data/logs/samples.jsonl` — JSON, CEF and syslog mixed) through the **real pipeline**, and starts with 9 alert cases across 7 detection types. At request time every event flows through one pipeline:

```python
score     = base(severity) + min(10, 3·iocs) + min(5, 2·(occurrences−1))   # capped at 100
case      = new fingerprint → insert · repeat fingerprint → merge + escalate
noise     = suppression (file + runtime) → allowlist (unless rule ignores it)
triage    = humans own it: acknowledge → close — every step append-only audited
```

### The six pipeline steps

1. **Ingest & format detection** — each record is classified JSON / CEF / syslog and parsed accordingly; failures are returned per-record in `errors`, never dropped silently.
2. **Normalize** — map onto the ECS-like shape, validate IPs, cast ports, parse ISO / epoch / RFC3164 timestamps, decode defanged text, extract IOCs.
3. **Noise gate** — runtime + file suppressions first, then the IP allowlist (egress rules opt out via `ignore_allowlist`); suppressed and allowlisted are counted and audited, not hidden.
4. **Detect** — Sigma-like rules (`all` / `any` / `sequence` with same-field correlation over event-time windows) plus the anomaly trackers, fed the same normalized event.
5. **Score & dedupe** — build the alert case (ATT&CK chips, IOC sets, timeline), fingerprint it by rule + entity, merge repeats with score escalation inside `TL_DEDUP_WINDOW_S`.
6. **Triage & audit** — persist the case, append the audit entry, push it over SSE; analysts acknowledge / close with actor + note, each transition audited.

### Agent function reference

| Function | Module | Role |
|---|---|---|
| `to_ecs(raw)` | `normalize.py` | Maps raw fields onto the ECS-like event shape — IP validation, port casting, ISO/epoch/RFC3164 timestamp parsing |
| `parse_cef(line)` / `parse_syslog(line)` | `normalize.py` | CEF header + extension parsing (incl. `cs1Label` semantic mapping) and RFC3164 syslog with sshd heuristics |
| `extract_iocs(text)` | `normalize.py` | IPv4 / domain / email / URL / hash extraction with defang decoding (`[.]`, `(.)`, `dot`) |
| `load_rules()` / `reload_all()` | `rules.py` | Loads YAML rule packs + allow/suppress files; hot-reloadable without restart |
| `match_simple(cond, evt)` / `eval_sequence(steps, …)` | `rules.py` | Condition matching; multi-stage sequence correlation grouped by `same` fields with an event-time window and trigger completion |
| `rule_match(rule, evt)` / `score_for(severity, iocs, occ)` | `rules.py` | Evaluates one rule against one event; scores `base + IOC bonus + repeat bonus` |
| `track(evt)` / `detect_fail_spikes()` / `detect_sweeps()` | `anomaly.py` | Per-entity sliding windows anchored on event timestamps |
| `process_event(evt, …)` | `detect.py` | The per-event pipeline: suppress → allowlist → rules → anomalies → score → dedupe → persist |
| `run_sweep(window)` | `detect.py` | Idempotent re-detection over the whole sliding window (`bump=False` — no duplicate inflation) |
| `_emit(alert, bump)` | `detect.py` | Insert-or-dedupe: repeat fingerprints escalate occurrences; sweeps refresh the case without inflating it |
| `kql(query, rows)` | `search.py` | KQL-lite parser: `field:value AND`, `/regex/`, `"phrase"`, trailing-`*` wildcards |
| `enrich_ioc(ioc)` | `enrich.py` | RFC1918 internal detection, suspicious tokens, dynamic-DNS heuristics |
| `playbook_for(rule_id)` | `enrich.py` | Phased Contain / Investigate / Remediate checklists per detection |
| `insert_alert` / `find_open_fingerprint` / `update_alert` | `store.py` | SQLite alert store with fingerprint dedup and case mutation |
| `append_audit(action, …)` | `store.py` | Append-only audit writer (engine + analyst + suppression events) |
| suppression CRUD | `store.py` | File + runtime noise control with expiry dates |
| `seed_from_file()` / `reseed()` | `seed.py` | Replays the sample stream through the live pipeline; reset = wipe + reload + reseed |
| `_boot()` / endpoint handlers | `app.py` | FastAPI service: dashboard, REST API, SSE stream, sliding window, trackers warm-up |

### Rule pack (`rules/sigma_like.yml`)

| Rule | Kind | Severity | ATT&CK | Fires when |
|---|---|---|---|---|
| `BRUTE_SSH_SUCCESS` | sequence | high | TA0006 · T1110 | ≥2 SSH auth failures for the same source/destination/user inside 120s, then a successful login for the same tuple |
| `SUSPICIOUS_DNS` | any | medium | TA0011 · T1071.004 | DNS lookup blending update/win/payload tokens with a `.com` pattern (defanged or direct) |
| `DIRECT_IP_DOWNLOAD` | all · egress | medium | TA0011 · T1105 | HTTP GET addressed by a bare IP with a path — malware staging that bypasses DNS reputation |
| `WEB_SCAN_UA` | any | medium | TA0043 · T1595.002 | sqlmap / nikto / nmap-class user-agents probing the web tier |
| `DYN_DNS_C2` | any · egress | high | TA0011 · T1071.004 | DNS query for dynamic-DNS infrastructure (duckdns, noip, …) commonly abused for C2 |

The two egress rules set `ignore_allowlist: true` — internal hosts are usually allowlisted, but an internal source calling out to a raw-IP payload or a dynamic-DNS domain is exactly the signal you must not mute.

### Anomaly detectors

| Detector | Fires when | ATT&CK |
|---|---|---|
| `ANOM_AUTH_FAIL_SPIKE` | ≥ `TL_ANOM_FAIL_SPIKE` (6) auth failures from one source IP within `TL_ANOM_SPIKE_WINDOW_S` (120s) | TA0006 · T1110 |
| `ANOM_TARGET_SWEEP` | ≥ `TL_SWEEP_MIN_TARGETS` (8) distinct destinations touched by one source IP within `TL_SWEEP_WINDOW_S` (120s) across `tcp_conn`, `http_get`, `dns_query`, `smb_login_fail` | TA0007 · T1046 |

Both windows anchor on **event timestamps**, not wall-clock — so replayed historical samples and live scenarios fire identically, which is what makes the demo reproducible.

### Architecture

```mermaid
sequenceDiagram
    participant S as Sensor / log source
    participant A as Agent (POST /ingest)
    participant N as Normalizer (ECS-like)
    participant D as Detection (rules + anomalies)
    participant ST as Store (SQLite WAL)
    participant T as Analyst (dashboard / API)
    S->>A: JSON record · CEF line · syslog line
    A->>N: format auto-detect → to_ecs()
    N-->>A: normalized event + extracted IOCs
    A->>D: process_event (suppress → allowlist → detect)
    D-->>A: rule/anomaly hits with ATT&CK + IOCs
    A->>ST: score, fingerprint-dedupe, persist + audit
    A-->>S: per-record result (ingested | suppressed | allowlisted | errors)
    ST-->>T: SSE /stream/alerts push (new case, live)
    T->>ST: PATCH /alerts/{id}/status — acknowledge / close
    ST->>ST: append-only audit entry (actor + note)
```

```mermaid
flowchart LR
    A["POST /ingest<br/>JSON · CEF · syslog"] --> B["Normalize to_ecs<br/>defang-decode IOCs"]
    B --> C{suppressed?<br/>file + runtime}
    C -- yes --> M["count + audit<br/>no alert"]
    C -- no --> D{source.ip<br/>allowlisted?}
    D -- "yes (rule ignores it?)" --> E["rule engine<br/>all / any / sequence"]
    D -- no --> E
    B --> F["anomaly trackers<br/>fail-spike · target-sweep"]
    E --> G["build case:<br/>ATT&CK + IOCs + timeline"]
    F --> G
    G --> H{open fingerprint<br/>inside dedup window?}
    H -- yes --> I["merge: seen ×(N+1)<br/>score escalates, timeline merges"]
    H -- no --> J["new case → store + audit"]
    I --> K["triage: acknowledge / close<br/>append-only audit"]
    J --> K
    K --> L["STIX 2.1 export · playbook · enrichment"]
```

---

## Interface

### Web dashboard (`http://127.0.0.1:8104`)

The dashboard is a self-contained dark-theme SOC console (no build step) — queue on the left, operations on the right.

| Panel | What it shows | How to use it |
|---|---|---|
| **KPI strip** | Events stored, open alerts, critical + high, suppressed / allowlisted (session), rules loaded | Live health check of the whole pipeline — refreshes after every action |
| **Alert queue** | Every open case: severity chip, score bar, detection + rule id, entity, ATT&CK chips, age, status — with severity/status filters and a live SSE badge | Click a row to open the full case; new cases push in over SSE with a highlight flash |
| **Attack scenarios** | Six one-click replays (SSH brute → success, credential flood, DNS → payload, port sweep, web scanner, noisy backup) generating now-anchored events through the live API | Watch the full pipeline react: ingest → detect → score → SSE → queue |
| **Case detail** | Summary, ATT&CK mapping with attack.mitre.org links, IOC copy chips, event timeline, phased response playbook (Contain / Investigate / Remediate), triage history, STIX download, Acknowledge / Close, raw JSON | The investigation surface — everything the engine produced, plus the human decision record |
| **Raw log ingest** | Free-text box accepting JSON, CEF or syslog with format auto-detection + a normalize preview | Paste a real-looking line and watch it normalize before your eyes |
| **KQL-lite search** | `field:value AND`, `/regex/`, `"phrase"`, `wild*` over the normalized stream, with example dropdown | Hunt across formats with one query language |
| **Entity risk** | Per-source-IP bars: `risk = max score + 5 × (open cases − 1)` | Immediate "who is burning hottest" view |
| **Rules & noise control** | Rule catalog (kind + ATT&CK tags), the IP allowlist, and a suppression form (conditions + expiry + reason) | The policy layer, documented in-product |
| **Audit trail** | Append-only feed: reseeds, alert creations, suppressions, triage transitions — actor, action, detail | The compliance view — nothing here can be edited or deleted |

![ThreatLens dashboard — pristine seeded state: KPI strip, alert queue with ATT&CK chips, attack scenarios, entity risk bars, rules catalog, audit trail](docs/assets/01-dashboard-overview.png)

![Case A000001 — SSH brute force followed by success: ATT&CK mapping, 3-event timeline, phased response playbook, triage actions](docs/assets/02-case-detail.png)

### Guided tour — from log line to closed case

**Step 1 — open the dashboard.** First boot loads 5 rules, replays the 26-event sample stream through the real pipeline, and opens 9 alert cases across 7 detection types. The queue already carries the story: a high-scored brute-force sequence, dynamic-DNS C2, direct-IP downloads, a web scanner, an auth-fail spike and a multi-target sweep — each row with severity, score, ATT&CK chips and entity.

![Guided tour step 1 — the dashboard as it loads: 9 seeded cases across 7 detection types](docs/assets/01-dashboard-overview.png)

**Step 2 — open a sequence case.** Deep-link straight in (`/#A000001`): case A000001 is `BRUTE_SSH_SUCCESS` — score 80, entity 203.0.113.7. The case shows the ATT&CK mapping (`TA0006 · Credential Access`, `T1110 · Brute Force`), the 3-event timeline (two failures then the success that completed the chain), and the phased playbook: *disable the account / enforce MFA, block the source IP at the edge, review the account's post-login commands, rotate credentials*. Acknowledge or close it with an audited actor + note, or export the case as STIX 2.1.

![Guided tour step 2 — the full triage surface for the brute-force sequence case](docs/assets/02-case-detail.png)

**Step 3 — hunt with KQL-lite.** Deep-link a query (`/?q=source.ip:/203\.0\.113\./`): 11 matching events across JSON, CEF and syslog — auth failures, the successful login, the port sweep — all in one result table. One query language over every format, with regex, phrase and wildcard support.

![Guided tour step 3 — KQL-lite regex hunt across all three log formats](docs/assets/03-search.png)

**Step 4 — a live attack lands.** Ingest a port sweep (8 connections from one source to 8 internal hosts in 35 seconds — or click the **Port sweep** scenario chip): no static rule enumerates those, the anomaly tracker correlates them, and `ANOM_TARGET_SWEEP` (high, 80) pushes into the queue over SSE within seconds — KPIs move from 26 events / 9 alerts to 42 / 10, and the entity risk ledger promotes the new attacker IP to 80.

![Guided tour step 4 — a live port-sweep lands in the queue over SSE](docs/assets/04-sweep-live.png)

### REST API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/ingest` | Ingest JSON records (single / `records` ≤1000), raw CEF or syslog lines — format auto-detected, per-record results + `errors` list |
| `POST` | `/normalize` | Normalize preview — the ECS-like shape without running detection |
| `POST` | `/detect/run` | Re-run detection over the sliding window (idempotent sweep — no duplicate cases) |
| `GET` | `/alerts` | List cases with `severity` / `status` / `limit` filters |
| `GET` | `/alerts/{id}` | Full case: timeline, IOCs, ATT&CK, enrichment, playbook, audit history |
| `PATCH` | `/alerts/{id}/status` | Triage lifecycle `new → acknowledged → closed` with audited actor + note |
| `GET` | `/alerts/{id}/stix` | STIX 2.1 bundle of the case's IOCs (deterministic uuid5 ids) |
| `GET` / `POST` | `/suppress` | List / add noise suppressions (`when` conditions + expiry + reason) |
| `DELETE` | `/suppress/{id}` | Remove a runtime suppression |
| `GET` / `POST` | `/enrich/ioc` | IOC enrichment: internal / suspicious / dynamic-DNS flags, fake WHOIS context |
| `GET` | `/playbook/{rule_id}` | Phased response playbook for a detection |
| `POST` | `/search` | KQL-lite search over normalized events (`query`, `limit`, `scan`) |
| `GET` | `/events/recent` | Contents of the sliding window |
| `GET` | `/audit` | Append-only audit feed |
| `GET` | `/rules` | Rule pack catalog (kind, severity, ATT&CK) |
| `POST` | `/rules/reload` | Hot-reload YAML rule packs + allow/suppress files |
| `GET` | `/risk` | Per-entity risk ledger |
| `GET` | `/stats` | KPI rollup: events, window, alerts by status/severity, session counters, uptime |
| `GET` | `/health` | Liveness (503 when degraded) |
| `GET` | `/stream/alerts` | SSE live alert feed (heartbeats, `hello` + `alert` events) |
| `POST` | `/admin/reset` | Wipe + reseed the demo (guarded by `ENABLE_ADMIN_RESET`) |
| `GET` | `/` | The dashboard |

```bash
# Ingest a raw syslog line — format auto-detected, normalized, detected, scored
curl -X POST http://127.0.0.1:8104/ingest -H 'Content-Type: application/json' \
     -d '{"raw": "<134>Sep 8 14:12:01 web01 sshd[9102]: Failed password for mallory from 203.0.113.88 port 22 ssh2"}'

# Re-run detection over the sliding window (idempotent — no duplicate cases)
curl -X POST http://127.0.0.1:8104/detect/run

# Open high-severity cases with ATT&CK context
curl -s "http://127.0.0.1:8104/alerts?severity=high" | jq

# Triage: acknowledge a case (audited with actor + note)
curl -X PATCH http://127.0.0.1:8104/alerts/A000001/status -H 'Content-Type: application/json' \
     -d '{"status": "acknowledged", "actor": "analyst@soc", "note": "contained at edge firewall"}'

# Hunt with KQL-lite, then export the case as STIX 2.1
curl -s -X POST http://127.0.0.1:8104/search -H 'Content-Type: application/json' \
     -d '{"query": "source.ip:/203\\.0\\.113\\./ AND event.action:auth_fail"}'
curl -s http://127.0.0.1:8104/alerts/A000001/stix -o case-A000001.json
```

---

## Usage

**Prerequisites:** Python 3.11+. No external services — parsing, detection, storage and the dashboard are all local.

**Install & run** (Windows; on macOS/Linux use `.venv/bin/`):

```bash
cd "Cyber Security Agents/threat-detection/threat-detection-agent"
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn app:app --port 8104
```

First start creates the SQLite store (WAL mode), loads the rule packs and replays `data/logs/samples.jsonl` through the real pipeline — you land on a dashboard with 9 open cases across 7 detection types. Then walk the **guided tour** above, click the scenario chips to replay attacks live, or paste your own log lines into the raw ingest box.

**Configuration** (copy `.env.example` to `.env`; every variable has a code default):

| Var | Default | Role |
|---|---|---|
| `TL_DB_PATH` | `./threatlens.db` | SQLite location (the Docker image sets `/data/threatlens.db`) |
| `TL_MAX_EVENTS` | `100000` | Normalized events retained (oldest pruned) |
| `TL_WINDOW_SIZE` | `400` | Sliding window for sequence rules and sweeps |
| `TL_DEDUP_WINDOW_S` | `600` | Repeat hits inside this window merge into the open case |
| `TL_MAX_TIMELINE_EVENTS` | `60` | Max related events kept per alert case |
| `TL_ANOM_FAIL_SPIKE` / `TL_ANOM_SPIKE_WINDOW_S` | `6` / `120` | Auth-failure spike threshold / window |
| `TL_SWEEP_MIN_TARGETS` / `TL_SWEEP_WINDOW_S` | `8` / `120` | Sweep distinct-destination threshold / window |
| `TL_RULES_DIR` / `TL_ALLOW_DIR` | `./rules` / `./allow` | YAML rule packs and allow/suppress files |
| `TL_SEED_ON_EMPTY` | `true` | Replay the sample stream on first boot |
| `ENABLE_ADMIN_RESET` | `true` | Set `false` to lock `POST /admin/reset` for shared deployments |

**Docker:** see [DEPLOYMENT.md](DEPLOYMENT.md) — `deploy/docker-compose.yml` runs the validated production-style stack (non-root container, persistent volume, healthcheck, optional nginx TLS profile with SSE-safe rate limiting on :8443).

---

## Security & guardrails

- **Noise control with accountability** — suppressions carry `when` conditions, an expiry date and a reason; both file and runtime suppressions are audited. Allowlisted sources are muted for internal noise, but egress rules (`DIRECT_IP_DOWNLOAD`, `DYN_DNS_C2`) explicitly override the allowlist — the one place "trusted inside" must never silence "bad going out".
- **Idempotent re-detection** — `/detect/run` and sweep re-runs refresh existing cases with `bump=False`: re-processing the window never inflates occurrences, scores or timelines.
- **Closed cases stay closed** — fingerprint dedup only merges into *open* cases; a closed brute-force case won't silently absorb the next campaign's hits.
- **Fail-loud parsing** — malformed records are returned per-record in an `errors` list instead of being dropped; a bad line can never quietly bypass detection.
- **Event-time windows** — detection windows anchor on event timestamps, so clock skew and batch replays can't silently disable correlation.
- **Append-only audit** — reseeds, alert creations, suppressions and triage transitions are recorded with actor, action, detail and timestamp; nothing is updated or deleted.
- **Input validation at the boundary** — IPs are validated, ports cast, batch sizes capped (≤1000 records), identity strings cleaned before storage; `ENABLE_ADMIN_RESET=false` locks the reset endpoint for shared deployments.
- **PII-minimal by design** — the sample data and pipeline use synthetic IPs, usernames and hosts only; no real credentials, no free-text payloads beyond what detection needs.
- **Known limits (by design, it's a lab)** — the API ships no authentication (single-operator lab artifact); trackers and the sliding window are in-memory per process (restart re-warms from the store); enrichment returns synthetic WHOIS/reputation stubs rather than live threat-intel lookups.

---

## From lab to production — the autonomy ladder

| Level | Milestone | What it takes |
|---|---|---|
| **L0 — this lab** | Polyglot ingest, ECS-like normalization, Sigma-like rules + anomalies, scored/deduped cases, triage + audit | ✅ done |
| **L1 — real integrations** | Live collectors (syslog TLS, Kafka/filebeat endpoints), real identities and asset inventory, persistent window across restarts | Collector agents, message bus, schema registry |
| **L2 — human-in-the-loop at scale** | Case management integration, role-based queues, SLA timers, API auth + RBAC, notification routing | Identity provider, case APIs, queue-state machine |
| **L3 — scheduled autonomy** | Scheduled rule back-testing, threshold tuning from closed-case outcomes, drift alerting, shadow-mode evaluation of new rules before they go live | Job scheduler, metrics on detection quality, golden-set evals |
| **L4 — production SOC platform** | Multi-tenant rule packs, ML-assisted scoring on analyst outcomes, automated containment hooks (EDR/firewall), compliance-ready audit exports | Detection-engineering pipeline, SOAR integration, model risk management |

The normalization schema, rule engine, scoring policy, dedup model, triage lifecycle and audit trail built here carry forward unchanged — production work is swapping the paste-a-line ingest for live collector feeds and wrapping the flow in the L1–L4 operational layers.

**This repo already ships the container layer.** A production-grade deployment — Docker image (non-root, healthchecked), persistent volume, TLS termination via nginx with rate limiting and SSE-safe buffering — is included and validated end-to-end. See [DEPLOYMENT.md](DEPLOYMENT.md) for the lab→production delta, quick start, backups, security checklist and go-live list.

---

## Project layout

```
threat-detection-agent/
├── normalize.py        # ECS-like normalization: JSON / CEF / RFC3164 syslog, IOC + defang extraction
├── rules.py            # Sigma-like engine: all/any/sequence stages, ATT&CK maps, scoring, noise control
├── anomaly.py          # behavioral detectors: auth-fail spike, multi-target sweep (event-time windows)
├── detect.py           # per-event pipeline: suppress → allowlist → detect → score → dedupe → audit
├── store.py            # SQLite (WAL): events, alert cases, suppressions, append-only audit
├── search.py           # KQL-lite query engine (field:value AND, regex, phrase, wildcard)
├── enrich.py           # IOC enrichment + phased response playbooks
├── seed.py             # replays data/logs/samples.jsonl through the live pipeline
├── app.py              # FastAPI service (dashboard + REST + SSE live stream)
├── static/index.html   # SOC dashboard (self-contained, no build step)
├── rules/sigma_like.yml        # 5 detections incl. 2 egress rules that override the allowlist
├── allow/suppress.yml          # IP allowlist + suppression starter pack
├── data/logs/samples.jsonl     # 26-event sample stream (JSON · CEF · syslog mixed)
├── requirements.txt    # fastapi · uvicorn · pydantic · PyYAML · python-dateutil
├── deploy/             # Dockerfile (non-root, healthcheck), docker-compose, nginx TLS
├── DEPLOYMENT.md       # production-grade deployment guide (validated end-to-end with Docker)
├── .env.example        # every config variable, documented
└── docs/assets/        # screenshots + demo.gif
```

---

*Built as **Lab 1: Threat Detection Agent** in the AI Harness track — the classic ingest → normalize → detect → triage SOC workflow, with real sequence correlation, event-time windows, explainable scored cases, and an append-only audit trail behind every decision.*

*Authored by **Sanjeet Sharma** (CISSP) · [LinkedIn](https://www.linkedin.com/in/sanjeet-sharma-cissp-17b68570/) · [GitHub](https://github.com/SharmaSanjeet) · [MIT License](../../../LICENSE)*
