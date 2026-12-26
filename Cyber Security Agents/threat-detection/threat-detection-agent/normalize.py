"""ThreatLens — Cyber Threat Detection Agent.

Multi-format log normalization into an ECS-like event shape: accepts JSON
records, CEF arcsight-style lines and RFC3164 syslog-ish lines, casts and
validates the fields, and extracts IOCs (IPs, domains, URLs, hashes, emails —
including defanged indicators like `evil[.]com`).

Authored by Sanjeet Sharma (CISSP)
https://www.linkedin.com/in/sanjeet-sharma-cissp-17b68570/
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

from dateutil import parser as dateparser

# ---------------------------------------------------------------------------
# Field mapping: author-friendly raw keys -> ECS-like dotted keys
# ---------------------------------------------------------------------------
ECS_KEYS = {
    "ts": "@timestamp",
    "time": "@timestamp",
    "timestamp": "@timestamp",
    "src_ip": "source.ip",
    "src": "source.ip",
    "dst_ip": "destination.ip",
    "dst": "destination.ip",
    "user": "user.name",
    "duser": "user.name",
    "target_user": "user.name",
    "event": "event.action",
    "action": "event.action",
    "proto": "network.protocol",
    "qname": "dns.question.name",
    "url": "url.full",
    "msg": "message",
    "message": "message",
    "src_port": "source.port",
    "dst_port": "destination.port",
    "host": "host.hostname",
    "src_host": "source.domain",
    "dst_host": "destination.domain",
    "app": "network.application",
    "user_agent": "user_agent.original",
    "method": "http.request.method",
    "status": "http.response.status_code",
    "bytes": "network.bytes",
    "file_hash": "file.hash.sha256",
    "file_name": "file.name",
}

# CEF extension keys that map onto the same raw vocabulary.
CEF_KEYS = {
    "rt": "ts",
    "src": "src_ip",
    "dst": "dst_ip",
    "suser": "user",
    "duser": "user",
    "request": "url",
    "msg": "msg",
    "app": "app",
    "proto": "proto",
    "fname": "file_name",
    "fileHash": "file_hash",
    "requestMethod": "method",
    "sourceAddress": "src_ip",
    "destinationAddress": "dst_ip",
}

# Signature-name aliases so CEF/syslog events still land on rule actions.
ACTION_ALIASES = {
    "failed password": "auth_fail",
    "accepted password": "auth_success",
    "login failure": "auth_fail",
    "authentication failure": "auth_fail",
    "authentication success": "auth_success",
    "dns query": "dns_query",
    "http get": "http_get",
    "http request": "http_get",
    "connection": "tcp_conn",
    "traffic": "tcp_conn",
    "smb login failure": "smb_login_fail",
    "logon failure": "smb_login_fail",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")


def parse_timestamp(value) -> Optional[str]:
    """Parse epoch seconds/millis or any ISO-ish string into an ISO-8601 UTC Z string."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # epoch milliseconds
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    text = str(value).strip()
    if re.fullmatch(r"\d{10,13}", text):  # epoch seconds or millis as a string
        ts = float(text)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        dt = dateparser.isoparse(text)
    except (ValueError, OverflowError):
        try:
            dt = dateparser.parse(text)
        except (ValueError, OverflowError, TypeError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def to_ecs(raw: dict) -> dict:
    """Normalize a raw JSON record into the ECS-like event shape with basic casting."""
    ecs: dict = {}
    for key, value in raw.items():
        if value is None:
            continue
        if key in ("ts", "time", "timestamp"):
            parsed = parse_timestamp(value)
            if parsed:
                ecs["@timestamp"] = parsed
            continue
        ecs[ECS_KEYS.get(key, key)] = value

    if "@timestamp" not in ecs:
        ecs["@timestamp"] = _now_iso()

    # basic casting / validation
    for ip_key in ("source.ip", "destination.ip"):
        if ip_key in ecs:
            if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", str(ecs[ip_key])):
                ecs.pop(ip_key, None)
    for port_key in ("source.port", "destination.port"):
        if port_key in ecs:
            try:
                ecs[port_key] = int(ecs[port_key])
            except (TypeError, ValueError):
                ecs.pop(port_key, None)
    return ecs


# ---------------------------------------------------------------------------
# CEF parsing
# ---------------------------------------------------------------------------
def _split_cef_extension(ext: str) -> dict:
    out: dict = {}
    matches = list(re.finditer(r"(\w+)=", ext))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(ext)
        out[m.group(1)] = ext[m.end():end].strip()
    return out


def parse_cef(line: str) -> dict:
    """Parse a CEF line into the raw key vocabulary used by to_ecs()."""
    body = line.strip()
    if body.startswith("<"):  # optional syslog prefix before CEF header
        body = re.sub(r"^<\d+>\S*", "", body).strip()
    header_part, _, ext_part = body.partition("CEF:")
    fields = body.split("|")
    # fields[0] contains the prefix + "CEF:0"; signature fields follow.
    cef_fields = body[body.index("CEF:") + 4:].split("|")
    while len(cef_fields) < 7:
        cef_fields.append("")

    sig_id, name, cef_sev = cef_fields[4], cef_fields[5], cef_fields[6]
    ext = _split_cef_extension(ext_part)

    action = ACTION_ALIASES.get(name.strip().lower()) or _slug(name) or sig_id or "cef_event"
    raw: dict = {"event": action, "cef_severity": cef_sev,
                 "cef_sig_id": sig_id, "msg": name if not ext.get("msg") else ext["msg"]}

    cs_label = {}
    for key, value in ext.items():
        if key.endswith("Label") and key[:-5].endswith(tuple(f"cs{n}" for n in range(1, 9))):
            cs_label[key[:-5]] = value
            continue
        mapped = CEF_KEYS.get(key)
        if mapped:
            raw[mapped] = value
        elif key.startswith("cs") and key[:-1] in cs_label:
            label = cs_label[key[:-1]].lower()
            if label == "event":
                raw["event"] = _slug(value)
            elif label == "user":
                raw["user"] = value
            else:
                raw[label.replace(" ", "_")] = value

    for label_key, label_value in cs_label.items():
        if label_key in ext:
            label = label_value.lower()
            if label == "event":
                raw["event"] = _slug(ext[label_key])
            elif label == "user":
                raw["user"] = ext[label_key]
    return raw


# ---------------------------------------------------------------------------
# Syslog-ish parsing (RFC3164 flavoured, with sshd heuristics)
# ---------------------------------------------------------------------------
_SYSLOG_TS = r"(?P<month>[A-Z][a-z]{2})\s+(?P<day>\d{1,2})\s+(?P<time>\d{2}:\d{2}:\d{2})"
_SSH_FAIL = re.compile(r"Failed password for (?:invalid user )?(?P<user>\S+) from (?P<ip>\d{1,3}(?:\.\d{1,3}){3})")
_SSH_OK = re.compile(r"Accepted password for (?P<user>\S+) from (?P<ip>\d{1,3}(?:\.\d{1,3}){3})")
_SSH_INVALID = re.compile(r"Invalid user (?P<user>\S+) from (?P<ip>\d{1,3}(?:\.\d{1,3}){3})")
_KV = re.compile(r"(\w[\w.-]*)=(\S+)")


def _syslog_year() -> int:
    import os
    return int(os.getenv("TL_REF_YEAR", str(datetime.now(timezone.utc).year)))


def parse_syslog(line: str) -> dict:
    """Parse an RFC3164-ish syslog line into the raw key vocabulary."""
    text = line.strip()
    pri = re.match(r"^<(\d{1,3})>", text)
    if pri:
        text = text[pri.end():].strip()

    m = re.match(_SYSLOG_TS + r"\s+(?P<rest>.*)", text)
    raw: dict = {}
    rest = text
    if m:
        rest = m.group("rest")
        try:
            stamp = dateparser.parse(
                f"{m.group('month')} {m.group('day')} {_syslog_year()} {m.group('time')}")
            if stamp:
                raw["ts"] = stamp.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        except (ValueError, OverflowError):
            pass

    # host + program
    m2 = re.match(r"(?P<host>\S+)\s+(?P<prog>[\w./-]+)(?:\[\d+\])?:\s+(?P<msg>.*)", rest)
    msg = rest
    if m2:
        raw["host"] = m2.group("host")
        raw["prog"] = m2.group("prog").split("/")[-1]
        msg = m2.group("msg")

    raw.setdefault("msg", msg)
    for match in _KV.finditer(msg):
        raw.setdefault(match.group(1), match.group(2).strip("\"'"))

    ip_match = re.search(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", msg)
    if ip_match:
        raw.setdefault("src_ip", ip_match.group(1))

    program = (raw.get("prog") or "").lower()
    ssh = _SSH_FAIL.search(msg)
    if ssh:
        raw.update(event="auth_fail", proto="ssh", user=ssh.group("user"), src_ip=ssh.group("ip"))
    elif _SSH_OK.search(msg):
        ssh = _SSH_OK.search(msg)
        raw.update(event="auth_success", proto="ssh", user=ssh.group("user"), src_ip=ssh.group("ip"))
    elif (ssh := _SSH_INVALID.search(msg)):
        raw.update(event="auth_fail", proto="ssh", user=ssh.group("user"), src_ip=ssh.group("ip"))
    elif "sshd" in program:
        raw.setdefault("event", "sshd_event")
        raw.setdefault("proto", "ssh")
    return raw


def detect_format(text: str) -> str:
    stripped = (text or "").lstrip()
    if not stripped:
        return "empty"
    if "CEF:" in stripped[:64]:
        return "cef"
    if re.match(r"^[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}", stripped) or stripped.startswith("<"):
        return "syslog"
    if stripped.startswith("{"):
        return "json"
    if "=" in stripped:
        return "kv"
    return "unknown"


def normalize_line(text: str) -> tuple[Optional[dict], str]:
    """Normalize one raw line (CEF / syslog / kv) into an ECS event. Returns (event, format)."""
    fmt = detect_format(text)
    if fmt in ("cef", "syslog", "kv"):
        try:
            raw = parse_cef(text) if fmt == "cef" else parse_syslog(text)
        except Exception:
            raw = {"msg": text}
        return to_ecs(raw), fmt
    return None, fmt


# ---------------------------------------------------------------------------
# IOC extraction
# ---------------------------------------------------------------------------
IOC_PATTERNS = {
    "ip": re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"),
    "url": re.compile(r"\bhttps?://[^\s'\"<>\\]+"),
    "domain": re.compile(
        r"\b(?:[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?\.)+"
        r"(?:com|net|org|io|co|ru|cn|info|biz|xyz|top|online|site|app|dev|ai|gov|edu|us|uk|de|fr|nl|me|tv|cc|pw|club|live|space|pro)\b",
        re.IGNORECASE),
    "sha256": re.compile(r"\b[a-fA-F0-9]{64}\b"),
    "sha1": re.compile(r"\b[a-fA-F0-9]{40}\b"),
    "md5": re.compile(r"\b[a-fA-F0-9]{32}\b"),
    "email": re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\.\w+\b"),
}

_DEFANG_RE = re.compile(r"[\[\(\{]\s*(?:\.|dot)\s*[\]\)\}]", re.IGNORECASE)


def _undefang(text: str) -> tuple[str, bool]:
    cleaned = _DEFANG_RE.sub(".", text)
    return cleaned, cleaned != text


def extract_iocs(texts: list) -> dict:
    """Extract IOCs from a list of strings/fields. Defanged indicators are normalized."""
    found: dict[str, set] = {k: set() for k in IOC_PATTERNS}
    for item in texts:
        if not item:
            continue
        text, _defanged = _undefang(str(item))
        remaining = text
        for kind in ("url", "sha256", "sha1", "md5", "ip"):
            for match in IOC_PATTERNS[kind].finditer(remaining):
                found[kind].add(match.group(0).lower())
            remaining = IOC_PATTERNS[kind].sub(" ", remaining)
        for match in IOC_PATTERNS["domain"].finditer(remaining):
            value = match.group(0).lower().rstrip(".")
            if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", value):
                found["domain"].add(value)
        for match in IOC_PATTERNS["email"].finditer(remaining):
            found["email"].add(match.group(0).lower())

    out = {}
    for kind, values in found.items():
        if values:
            out[kind] = sorted(values)
    return out
