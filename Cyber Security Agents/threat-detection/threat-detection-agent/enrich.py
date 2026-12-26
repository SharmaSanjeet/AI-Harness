"""ThreatLens — Cyber Threat Detection Agent.

Analyst tooling: toy IOC enrichment (DNS/geo/ASN/reputation stub) and
auto-triage playbooks keyed by detection rule id, with containment /
investigation / remediation phases.

Authored by Sanjeet Sharma (CISSP)
https://www.linkedin.com/in/sanjeet-sharma-cissp-17b68570/
"""
from __future__ import annotations

from urllib.parse import urlparse

_SUSPICIOUS_DOMAIN_TOKENS = ("payload", "c2", "evil", "malware", "beacon", "steal")
_DYNAMIC_DNS_HOSTS = ("duckdns", "no-ip", "ddns", "changeip", "zapto", "dynu")


def enrich_ioc(ioc: dict) -> dict:
    """Toy enrichment — deterministic stub standing in for DNS/WHOIS/GeoIP lookups."""
    out: dict = {}
    for ip in ioc.get("ip", []):
        private = ip.startswith("10.") or ip.startswith("192.168.") \
            or ip.startswith("172.16.") or ip.startswith("172.17.") \
            or ip.startswith("172.18.") or ip.startswith("172.19.") \
            or ip.startswith("172.2") or ip.startswith("172.3") or ip.startswith("127.")
        out[ip] = {
            "type": "ip", "geo": "RFC1918 (internal)" if private else "US",
            "asn": "AS42295 (internal)" if private else "AS64500 (EXAMPLE-EDGE)",
            "reputation": "internal" if private else "unknown",
        }
    for domain in ioc.get("domain", []):
        lowered = domain.lower()
        reputation = "unknown"
        notes = []
        if any(token in lowered for token in _SUSPICIOUS_DOMAIN_TOKENS):
            reputation = "suspicious"
            notes.append("malicious token in hostname")
        if any(host in lowered for host in _DYNAMIC_DNS_HOSTS):
            reputation = "suspicious"
            notes.append("dynamic-DNS infrastructure commonly abused for C2")
        out[domain] = {
            "type": "domain", "whois_registrar": "EXAMPLE REGISTRAR LLC",
            "created": "2021-01-01", "reputation": reputation,
            "notes": notes,
        }
    for url in ioc.get("url", []):
        try:
            parsed = urlparse(url)
            out[url] = {
                "type": "url", "scheme": parsed.scheme or "?",
                "host": parsed.netloc or "?", "path": parsed.path or "/",
                "note": "raw-IP host — no domain reputation applies"
                        if _is_ip_host(parsed.netloc) else "",
            }
        except ValueError:
            continue
    for sha in ioc.get("sha256", []):
        out[sha] = {"type": "sha256", "known_malware": "unknown",
                    "note": "toy stub — swap for a VT/MISP lookup in production"}
    return out


def _is_ip_host(netloc: str) -> bool:
    host = (netloc or "").split(":")[0]
    parts = host.split(".")
    return len(parts) == 4 and all(p.isdigit() for p in parts)


PLAYBOOKS: dict[str, dict] = {
    "BRUTE_SSH_SUCCESS": {
        "summary": "Successful SSH login following repeated failures — probable credential "
                   "compromise or successful guessing. Assume the account is taken unless "
                   "proven otherwise.",
        "steps": [
            {"phase": "Contain", "action": "Disable the account or enforce MFA; terminate active sessions"},
            {"phase": "Contain", "action": "Block the source IP at the edge / VPN gateway"},
            {"phase": "Investigate", "action": "Review source IP geo, ASN and prior activity across the estate"},
            {"phase": "Investigate", "action": "Check what the account did post-login: commands, files, lateral movement (SMB/RDP)"},
            {"phase": "Remediate", "action": "Rotate credentials, review password policy and lockout thresholds"},
        ],
    },
    "SUSPICIOUS_DNS": {
        "summary": "DNS query matching a suspicious domain pattern — possible C2 staging.",
        "steps": [
            {"phase": "Contain", "action": "Block the domain (and wildcard) in DNS filtering"},
            {"phase": "Investigate", "action": "Resolve the domain and review egress HTTP to the IPs"},
            {"phase": "Investigate", "action": "Identify the requesting host and process; acquire endpoint triage"},
            {"phase": "Remediate", "action": "Hunt the domain across historical logs for earlier contact"},
        ],
    },
    "DIRECT_IP_DOWNLOAD": {
        "summary": "HTTP download addressed by raw IP — classic malware staging, bypassing DNS reputation.",
        "steps": [
            {"phase": "Contain", "action": "Quarantine the requesting host from the network"},
            {"phase": "Investigate", "action": "Retrieve and hash the payload; analyze in a sandbox"},
            {"phase": "Investigate", "action": "Reconstruct the process tree that initiated the download"},
            {"phase": "Remediate", "action": "Block the IP / URL category at the egress firewall; sweep the estate for the hash"},
        ],
    },
    "WEB_SCAN_UA": {
        "summary": "Well-known scanning/user-agent tooling hitting the web tier — reconnaissance.",
        "steps": [
            {"phase": "Contain", "action": "Rate-limit or block the source at the WAF"},
            {"phase": "Investigate", "action": "Review which paths were probed and whether any returned 200"},
            {"phase": "Investigate", "action": "Cross-check auth logs for follow-on credential attempts"},
            {"phase": "Remediate", "action": "Patch exposed endpoints the scanner enumerated"},
        ],
    },
    "DYN_DNS_C2": {
        "summary": "Traffic to dynamic-DNS infrastructure — a common low-cost C2 channel.",
        "steps": [
            {"phase": "Contain", "action": "Block the dynamic-DNS zone at DNS egress"},
            {"phase": "Investigate", "action": "Trace the requesting process and schedule on the host"},
            {"phase": "Investigate", "action": "Pull the resolved IP and check beacon periodicity"},
            {"phase": "Remediate", "action": "Isolate the host; hunt for the domain across the fleet"},
        ],
    },
    "ANOM_AUTH_FAIL_SPIKE": {
        "summary": "Auth-failure flood from one source — password spraying or brute force in progress.",
        "steps": [
            {"phase": "Contain", "action": "Temporarily block the source IP"},
            {"phase": "Investigate", "action": "Audit the usernames attempted — map to real accounts"},
            {"phase": "Investigate", "action": "Check whether any attempt succeeded despite the flood"},
            {"phase": "Remediate", "action": "Enforce lockout policy / MFA on targeted accounts"},
        ],
    },
    "ANOM_TARGET_SWEEP": {
        "summary": "One source contacting many distinct destinations in a short window — network sweep.",
        "steps": [
            {"phase": "Contain", "action": "Block the source; isolate it if it is an internal host"},
            {"phase": "Investigate", "action": "Map the contacted ports/services to exposed assets"},
            {"phase": "Investigate", "action": "Determine whether the host is a scanner appliance or compromised endpoint"},
            {"phase": "Remediate", "action": "Close unnecessary exposed services found by the sweep"},
        ],
    },
}

_DEFAULT_PLAYBOOK = {
    "summary": "Generic triage path for detections without a dedicated playbook.",
    "steps": [
        {"phase": "Investigate", "action": "Collect surrounding logs for the entity"},
        {"phase": "Investigate", "action": "Validate the detection context (asset criticality, maintenance windows)"},
        {"phase": "Contain", "action": "Decide containment based on validated impact"},
        {"phase": "Remediate", "action": "Document the outcome and tune the rule if it misfired"},
    ],
}


def playbook_for(rule_id: str) -> dict:
    base = PLAYBOOKS.get(rule_id, _DEFAULT_PLAYBOOK)
    return {"rule_id": rule_id, **base}
