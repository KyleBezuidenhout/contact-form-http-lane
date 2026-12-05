"""
Campaign store + honest outcome taxonomy for the panel.

What this is
------------
The panel needs a campaign view: one row per website, a STATUS, and — when it
goes wrong — a REASON, updated live, with an Analytics view (progress % and a
deliverability ratio). GSA's own results grid is inside a Windows app; this is
the same idea surfaced in our UI.

Two ideas kept deliberately separate:
  * STATUS — where the lead is in the funnel (small, colour-coded set).
  * REASON — the specific thing that happened (a controlled vocabulary of REAL
    scraping outcomes, so the UI never says a vague "failed").

Nothing here is sent. This store records what happened; the eventual sender
writes into it too.

Storage
-------
Append-only JSONL, one dir per campaign:

    campaigns/<slug>/meta.json     name, created, source list, counters seed
    campaigns/<slug>/leads.jsonl   one EVENT per line (append = cheap & scale-safe)
    campaigns/<slug>/import.csv    exactly what we hand to GSA (the "sent copy")
    campaigns/<slug>/events.log    human breadcrumbs (optional)

Leads are EVENT-SOURCED: a lead's current state is the fold of its events by
`lead_id` (latest wins). That makes concurrent writers safe (append only) and
lets a downstream status (submitted -> replied -> completed) accrue over time
without rewriting history. Counters are cached by file mtime so the live bar is
O(1) to serve and safe across processes.

INFERRED vs PROVEN
------------------
PROVEN: the storage layout, the taxonomy mapping from our dry-run row shape.
INFERRED: the GSA result-file parser (tolerant keyword scan — GSA's exact result
          format was not read out of the binary; every parse keeps the raw line
          as evidence so a mis-map is auditable, never silent).
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

# --------------------------------------------------------------------------- #
# Taxonomy — STATUS is the funnel stage, REASON is the specific outcome.
# category drives colour + the Analytics rollup: pending|ok|warn|fail
# --------------------------------------------------------------------------- #

STATUSES: dict[str, dict] = {
    # pending / in flight
    "queued":         {"label": "Queued",            "cat": "pending", "terminal": False},
    "processing":     {"label": "Processing",        "cat": "pending", "terminal": False},
    "form_found":     {"label": "Form found",        "cat": "pending", "terminal": False},
    "filled":         {"label": "Filled (not sent)", "cat": "pending", "terminal": False},
    # ok
    "contacted":      {"label": "Contacted",         "cat": "ok",      "terminal": False},
    "replied":        {"label": "Replied",           "cat": "ok",      "terminal": True},
    "completed":      {"label": "Completed",         "cat": "ok",      "terminal": True},
    # warn (soft, often not our fault)
    "no_contact_page": {"label": "No contact page",  "cat": "warn",    "terminal": True},
    "no_form":        {"label": "No form found",     "cat": "warn",    "terminal": True},
    "skipped":        {"label": "Skipped",           "cat": "warn",    "terminal": True},
    "unsubscribed":   {"label": "Unsubscribed",      "cat": "warn",    "terminal": True},
    "paused":         {"label": "Paused",            "cat": "warn",    "terminal": False},
    "duplicate":      {"label": "Duplicate",         "cat": "warn",    "terminal": True},
    # fail
    "blocked":        {"label": "Blocked",           "cat": "fail",    "terminal": True},
    "captcha_blocked": {"label": "Captcha blocked",  "cat": "fail",    "terminal": True},
    "unreachable":    {"label": "Unreachable",       "cat": "fail",    "terminal": True},
    "timeout":        {"label": "Timeout",           "cat": "fail",    "terminal": True},
    "parse_error":    {"label": "Form parse error",  "cat": "fail",    "terminal": True},
    "submit_failed":  {"label": "Submit failed",     "cat": "fail",    "terminal": True},
    "validation_error": {"label": "Validation rejected", "cat": "fail", "terminal": True},
    "rate_limited":   {"label": "Rate limited",      "cat": "fail",    "terminal": True},
    "server_error":   {"label": "Server error",      "cat": "fail",    "terminal": True},
    "bounced":        {"label": "Bounced",           "cat": "fail",    "terminal": True},
}

REASONS: dict[str, dict] = {
    "nofound":        {"label": "No contact page or link discoverable", "cat": "warn"},
    "form_not_found": {"label": "No <form> on the contact page",        "cat": "warn"},
    "email_only":     {"label": "Site publishes email/phone only (no form)", "cat": "warn"},
    "cloudflare":     {"label": "Cloudflare / bot wall",                "cat": "fail"},
    "waf_403":        {"label": "403 / WAF block",                      "cat": "fail"},
    "captcha_unsolved": {"label": "Captcha present, not solved",        "cat": "fail"},
    "timeout":        {"label": "Page did not load in time",            "cat": "fail"},
    "dns_fail":       {"label": "DNS / host not resolvable",            "cat": "fail"},
    "tls_error":      {"label": "TLS / certificate error",              "cat": "fail"},
    "error_page":     {"label": "Browser error page",                   "cat": "fail"},
    "iframe_unreachable": {"label": "Form in a 3rd-party iframe we couldn't reach", "cat": "fail"},
    "parse_unmapped": {"label": "Form present but fields unmappable",   "cat": "fail"},
    "validation_rejected": {"label": "Server rejected required fields","cat": "fail"},
    "honeypot":       {"label": "Honeypot / silently dropped",          "cat": "warn"},
    "rate_limited":   {"label": "429 too many requests",                "cat": "fail"},
    "server_5xx":     {"label": "Server error (5xx)",                   "cat": "fail"},
    "success":        {"label": "Submitted OK",                         "cat": "ok"},
    "captcha_solved": {"label": "Captcha solved, then submitted",       "cat": "ok"},
    "already":        {"label": "Already in the campaign",              "cat": "warn"},
    "filtered":       {"label": "Filtered out by list rules",           "cat": "warn"},
    "manual":         {"label": "Set manually",                         "cat": "warn"},
    "imap_confirm":   {"label": "Mailbox confirmed the unconfirmed send", "cat": "ok"},
    "imap_reply":     {"label": "Reply landed in the sender mailbox",   "cat": "ok"},
    "dryrun":         {"label": "Dry run (not submitted)",              "cat": "warn"},
}

# categories that mean "we actually tried it" (denominator for deliverability)
ATTEMPTED_EXCLUDE = {"queued", "skipped"}
# statuses that count as *submitted at least once*
SUBMITTED = {"contacted", "replied", "completed"}
TERMINAL_CATS = {"ok", "warn", "fail"}


class CampaignError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

def campaigns_dir() -> Path:
    env = os.environ.get("GSA_CAMPAIGN_DIR")
    if env:
        return Path(env)
    # repo-root ./campaigns — works on macOS and can be pointed anywhere in prod
    return Path(__file__).resolve().parent.parent / "campaigns"


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return s or "campaign"


def _dir(name: str) -> Path:
    return campaigns_dir() / _slug(name)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


# --------------------------------------------------------------------------- #
# Campaign lifecycle
# --------------------------------------------------------------------------- #

def create(name: str, *, meta: dict | None = None, overwrite: bool = False) -> dict:
    if not name.strip():
        raise CampaignError("campaign name required")
    d = _dir(name)
    mp = d / "meta.json"
    if mp.exists() and not overwrite:
        return read(name)
    d.mkdir(parents=True, exist_ok=True)
    (d / "leads.jsonl").touch()
    m = {"name": name, "slug": _slug(name), "created": _now(), **(meta or {})}
    mp.write_text(json.dumps(m, indent=2), encoding="utf-8")
    return m


def read(name: str) -> dict:
    mp = _dir(name) / "meta.json"
    if not mp.is_file():
        raise CampaignError(f"campaign not found: {name!r}")
    return json.loads(mp.read_text(encoding="utf-8"))


def list_campaigns() -> list[dict]:
    d = campaigns_dir()
    if not d.exists():
        return []
    out = []
    for mp in sorted(d.glob("*/meta.json")):
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            continue
        m["stats"] = stats(m["slug"])  # small rollup so the list can show progress
        out.append(m)
    return out


def _validate(status: str, reason: str | None) -> None:
    if status not in STATUSES:
        raise CampaignError(f"unknown status {status!r} (see STATUSES)")
    if reason is not None and reason not in REASONS:
        raise CampaignError(f"unknown reason {reason!r} (see REASONS)")


def append_lead(campaign: str, lead: dict) -> dict:
    """
    Append one lead EVENT. Required: lead_id + url + status. Optional: reason,
    name, email, message, arm, proxy, evidence, ts. Append-only => safe for
    concurrent writers.
    """
    if "lead_id" not in lead or "status" not in lead:
        raise CampaignError("lead needs at least lead_id and status")
    status = lead["status"]
    reason = lead.get("reason")
    _validate(status, reason)
    ev = {
        "lead_id": str(lead["lead_id"]),
        "url": lead.get("url", ""),
        "status": status,
        "reason": reason,
        "ts": lead.get("ts") or _now(),
    }
    for k in ("name", "email", "message", "arm", "proxy", "evidence", "contact_url"):
        if lead.get(k) is not None:
            ev[k] = lead[k]
    d = _dir(campaign)
    d.mkdir(parents=True, exist_ok=True)
    with (d / "leads.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(ev) + "\n")
    return ev


def append_many(campaign: str, leads: Iterable[dict]) -> int:
    n = 0
    for lead in leads:
        append_lead(campaign, lead)
        n += 1
    return n


def _fold(campaign: str) -> dict[str, dict]:
    """Fold events -> current lead state (latest event per lead_id wins)."""
    p = _dir(campaign) / "leads.jsonl"
    state: dict[str, dict] = {}
    if not p.is_file():
        return state
    with p.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            lid = ev.get("lead_id")
            if not lid:
                continue
            cur = state.get(lid, {})
            cur.update(ev)          # latest fields win
            state[lid] = cur
    return state


def leads(campaign: str, *, status: str | None = None, category: str | None = None,
          q: str | None = None, limit: int = 200, offset: int = 0) -> dict:
    state = _fold(campaign)
    rows = list(state.values())
    if status:
        rows = [r for r in rows if r["status"] == status]
    if category:
        rows = [r for r in rows if STATUSES.get(r["status"], {}).get("cat") == category]
    if q:
        ql = q.lower()
        rows = [r for r in rows if ql in (r.get("url", "") + " " + r.get("name", "")).lower()]
    rows.sort(key=lambda r: (r.get("ts", ""), r.get("lead_id", "")))
    total = len(rows)
    page = rows[offset: offset + limit]
    for r in page:
        r["status_label"] = STATUSES[r["status"]]["label"]
        r["status_cat"] = STATUSES[r["status"]]["cat"]
        if r.get("reason"):
            r["reason_label"] = REASONS.get(r["reason"], {}).get("label", r["reason"])
    return {"total": total, "limit": limit, "offset": offset, "rows": page}


# --------------------------------------------------------------------------- #
# Live stats (for the progress bar) — cached by mtime so it's O(1) to serve
# --------------------------------------------------------------------------- #

_STATS_CACHE: dict[str, tuple[float, dict]] = {}


def stats(campaign: str) -> dict:
    p = _dir(campaign) / "leads.jsonl"
    mtime = p.stat().st_mtime if p.is_file() else 0.0
    cached = _STATS_CACHE.get(campaign)
    if cached and cached[0] == mtime:
        return cached[1]

    state = _fold(campaign)
    by_status: dict[str, int] = {}
    by_cat: dict[str, int] = {"pending": 0, "ok": 0, "warn": 0, "fail": 0}
    reasons: dict[str, int] = {}
    for r in state.values():
        st = r["status"]
        by_status[st] = by_status.get(st, 0) + 1
        by_cat[STATUSES[st]["cat"]] = by_cat.get(STATUSES[st]["cat"], 0) + 1
        if r.get("reason"):
            reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1

    total = len(state)
    attempted = total - sum(by_status.get(s, 0) for s in ATTEMPTED_EXCLUDE)
    submitted = sum(by_status.get(s, 0) for s in SUBMITTED)
    processed = total - by_cat["pending"]
    s = {
        "total": total,
        "attempted": attempted,
        "submitted": submitted,
        "by_status": by_status,
        "by_category": by_cat,
        "top_reasons": sorted(
            ({"reason": k, "label": REASONS.get(k, {}).get("label", k), "count": v}
             for k, v in reasons.items()),
            key=lambda x: -x["count"])[:12],
        # progress = fraction out of the pending stage; deliverability per your def
        "progress_pct": round(100.0 * processed / total, 1) if total else 0.0,
        "deliverability_pct": round(100.0 * submitted / attempted, 1) if attempted else 0.0,
        "submitted_over_attempted": f"{submitted}/{attempted}",
    }
    _STATS_CACHE[campaign] = (mtime, s)
    return s


# --------------------------------------------------------------------------- #
# Ingest: our dry-run rows -> lead events (so the view is populated for real)
# --------------------------------------------------------------------------- #

def _dryrun_row_to_lead(row: dict) -> dict:
    """Map ONE dry-run result row to a (status, reason) lead event."""
    url = row.get("url", "")
    lid = row.get("lead_id") or url
    base = {"lead_id": lid, "url": url, "arm": row.get("arm"),
            "proxy": row.get("proxy"), "contact_url": row.get("contact_url"),
            "evidence": "dryrun"}
    if row.get("blocked") or (row.get("error") or "").startswith("error_page"):
        return {**base, "status": "blocked", "reason": "error_page"}
    if not row.get("reachable"):
        return {**base, "status": "unreachable", "reason": "dns_fail"}
    if not row.get("contact_found"):
        return {**base, "status": "no_contact_page", "reason": "nofound"}
    if not row.get("form_found"):
        return {**base, "status": "no_form", "reason": "form_not_found"}
    if row.get("captcha") and not row.get("captcha_solved"):
        return {**base, "status": "captcha_blocked", "reason": "captcha_unsolved"}
    if row.get("filled", 0) >= 2:
        return {**base, "status": "filled", "reason": "dryrun"}
    return {**base, "status": "parse_error", "reason": "parse_unmapped"}


def ingest_dryrun(campaign: str, jsonl_path: str | Path) -> dict:
    """Ingest dry-run JSONL rows into a campaign. Idempotent-ish: re-running adds
    newer events (fold keeps latest), which is fine for a status board."""
    p = Path(jsonl_path)
    if not p.is_file():
        raise CampaignError(f"dry-run file not found: {p}")
    n = 0
    with p.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            append_lead(campaign, _dryrun_row_to_lead(row))
            n += 1
    return {"ingested": n, "from": str(p)}


# --------------------------------------------------------------------------- #
# GSA result-file ingest (tolerant keyword scan; INFERRED, keeps evidence)
# --------------------------------------------------------------------------- #

_GSA_RULES = [
    ("bounce",        "failed",         None),  # "bounced" was never producible live
    ("unsubscrib",    "unsubscribed",   None),
    ("replied",       "replied",        None),
    ("captcha",       "captcha_blocked", "captcha_unsolved"),
    ("cloudflare",    "blocked",        "cloudflare"),
    ("403",           "blocked",        "waf_403"),
    ("blocked",       "blocked",        "waf_403"),
    ("429",           "rate_limited",   "rate_limited"),
    ("timeout",       "timeout",        "timeout"),
    ("no form",       "no_form",        "form_not_found"),
    ("nofield",       "parse_error",    "parse_unmapped"),
    ("5xx",           "server_error",   "server_5xx"),
    ("fail",          "submit_failed",  None),
    ("error",         "submit_failed",  None),
    ("skip",          "skipped",        "filtered"),
    ("success",       "contacted",      "success"),
    ("submitted",     "contacted",      "success"),
    ("sent",          "contacted",      "success"),
]

_URL_RE = re.compile(r"https?://[^\s,;\t\"']+")


def parse_gsa_output(text: str) -> list[dict]:
    """
    Parse a GSA result/status dump into lead updates. For each line: find the URL
    and the FIRST matching keyword rule. The raw line is kept as evidence.
    """
    out = []
    for raw in text.replace("\r", "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        m = _URL_RE.search(line)
        if not m:
            continue
        low = line.lower()
        status, reason = "contacted", "success"      # default: a URL with no bad word
        for kw, st, rs in _GSA_RULES:
            if kw in low:
                status, reason = st, rs
                break
        out.append({"lead_id": m.group(0), "url": m.group(0),
                    "status": status, "reason": reason,
                    "evidence": line[:300]})
    return out


def ingest_gsa_output(campaign: str, text: str) -> dict:
    rows = parse_gsa_output(text)
    n = append_many(campaign, rows)
    return {"ingested": n}


# --------------------------------------------------------------------------- #
# "What we sent to GSA" — the import CSV (the real hand-off artefact)
# --------------------------------------------------------------------------- #

IMPORT_COLUMNS = ["url", "name", "email", "message", "arm", "proxy"]


def write_import_csv(campaign: str, rows: Iterable[dict]) -> Path:
    import csv
    d = _dir(campaign)
    d.mkdir(parents=True, exist_ok=True)
    p = d / "import.csv"
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=IMPORT_COLUMNS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return p


def read_import_csv(campaign: str, limit: int = 500, offset: int = 0) -> dict:
    import csv
    p = _dir(campaign) / "import.csv"
    if not p.is_file():
        return {"total": 0, "columns": IMPORT_COLUMNS, "rows": []}
    with p.open(encoding="utf-8-sig", errors="replace") as f:
        rdr = list(csv.DictReader(f))
    return {"total": len(rdr), "columns": IMPORT_COLUMNS,
            "rows": rdr[offset: offset + limit]}
