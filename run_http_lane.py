#!/usr/bin/env python3
"""
run_http_lane.py — headless driver for the HTTP contact-form lane.

This replaces the web panel (which is NOT shipped) with a terminal workflow:

    1. pool     register a proxy pool from a file of proxies
    2. create   make an HTTP-lane campaign, pinned to that pool
    3. identity set the fixed form-fill fields (name/email/phone/company/…)
    4. import   load a CSV of  url,message  rows
    5. arm      flip the send gate ON (until armed it only CAPTURES, never POSTs)
    6. run      drain the queue: fetch → find form → map fields → submit → confirm
    7. status   live counters + outcome breakdown
    8. health   proxy + solver health

Everything is stored in a local SQLite DB (see --db / PANEL_DB_PATH). The engine,
proxy rotation/ban, captcha routing, exactly-once writeback and the typed
failure-reason labelling are exactly the production logic — only your private
resources (proxies, captcha keys, compute) are supplied by you.

Safety: a campaign starts UNARMED. While unarmed every real business is only
captured (fetch + find form + fill, no POST); the owned test host (testform.net)
is the only host POSTed. `arm` is a deliberate, per-campaign switch. `unconfirmed`
(a 2xx with no confirmation page) is terminal and never auto-retried, so a real
business is never double-submitted.

Examples
--------
    python3 run_http_lane.py pool  --slug dc --file proxy-pools/my-proxies.txt --grade datacenter
    python3 run_http_lane.py create --name demo --pool dc --tz America/Chicago
    python3 run_http_lane.py identity --campaign demo \
            --set name="Jane Doe" --set email=jane@example.com --set phone=5551234567 \
            --set company="Example LLC"
    python3 run_http_lane.py import --campaign demo --csv leads.csv
    python3 run_http_lane.py run   --campaign demo --threads 20          # capture (dry) first
    python3 run_http_lane.py arm   --campaign demo --on
    python3 run_http_lane.py run   --campaign demo --threads 20          # live submits
    python3 run_http_lane.py status --campaign demo
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from pathlib import Path

# --- make the sibling packages importable no matter the cwd -----------------
_ROOT = Path(__file__).resolve().parent
for _p in (_ROOT, _ROOT / "gsa_clone"):          # gsa_clone/ holds the engine package
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

# Default the panel's data dir to ./data (keeps the SQLite DB + imports local and
# off any Windows %APPDATA%). Override with --db / PANEL_DB_PATH / PANEL_DATA_DIR.
os.environ.setdefault("PANEL_DATA_DIR", str(_ROOT / "data"))

from gsa_wrap import store                      # noqa: E402
from gsa_wrap import import_csv as import_csv_mod  # noqa: E402
from gsa_wrap import arm as arm_mod             # noqa: E402
from gsa_wrap import proxies as proxies_mod     # noqa: E402
from gsa_wrap import http_lane                  # noqa: E402
from gsa_wrap import settle as settle_mod       # noqa: E402

MESSAGE_TOKEN = "{{message}}"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _campaign(name_or_id: str) -> dict:
    c = store.get_campaign(name_or_id)
    if not c:
        sys.exit(f"campaign not found: {name_or_id!r} (run `create` first)")
    return c


def _ensure_message_step(campaign_id: int) -> None:
    """A step + a single `{{message}}` variation so the per-lead message renders.

    Mirrors the production import recipe (a `{{message}}` variation per step); the
    message itself lives in each lead's `message` column (set by `import`).
    """
    if store.first_step(campaign_id):
        return
    step = store.add_step(campaign_id)
    store.add_variation(int(step["id"]), label="message", body_tpl=MESSAGE_TOKEN)


def _copy_text(inline: str | None, path: str | None) -> str | None:
    """The copy for one channel: the inline string, else the file's contents."""
    if path:
        return Path(path).read_text(encoding="utf-8").strip()
    return inline


def _write_copy(campaign_id: int, *, body: str | None, subject: str | None,
                append: bool = False) -> dict:
    """Set the campaign's subject/body template on its step's variation.

    Replaces the `{{message}}` placeholder variation the import creates. With
    ``append`` it ADDS a variation instead of overwriting, so a second arm can be
    A/B tested (each arms weight 1, picked at random per lead).
    """
    step = store.first_step(campaign_id) or store.add_step(campaign_id)
    fields: dict[str, str] = {}
    if body is not None:
        fields["body_tpl"] = body
    if subject is not None:
        fields["subject_tpl"] = subject
    if append:
        n = len(store.list_variations(int(step["id"]), enabled_only=False)) + 1
        return store.add_variation(int(step["id"]), label=f"arm{n}", **fields)
    existing = store.list_variations(int(step["id"]), enabled_only=True)
    if existing:
        return store.update_variation(int(existing[0]["id"]), **fields) or existing[0]
    return store.add_variation(int(step["id"]), label="copy", **fields)


def cmd_copy(a) -> None:
    c = _campaign(a.campaign)
    body = _copy_text(a.body, a.body_file)
    subject = _copy_text(a.subject, a.subject_file)
    if body is None and subject is None:
        sys.exit("nothing to set: pass --body/--body-file and/or --subject/--subject-file")
    v = _write_copy(int(c["id"]), body=body, subject=subject, append=bool(a.append))
    print(json.dumps({"campaign": c["name"], "variation": v["id"],
                      "appended": bool(a.append),
                      "subject_tpl": v.get("subject_tpl") or "",
                      "body_tpl": v.get("body_tpl") or ""}, indent=2))


def _pending_remaining(campaign_id: int) -> int:
    c = store.lead_counters(campaign_id)
    return int(c.get("pending", 0)) + int(c.get("retry", 0)) + int(c.get("in_flight", 0))


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def cmd_pool(a) -> None:
    res = proxies_mod.read_pool(a.file)
    if res.invalid:
        print(f"warning: {len(res.invalid)} unparseable line(s) skipped "
              f"(e.g. {res.invalid[0]['text']!r})")
    if not res.count:
        # An empty pool is silent otherwise: `create --pool` accepts it, the row
        # says count=0, and the lane has nothing to rotate to - the campaign then
        # sends the way it would have with no pool at all.
        first = f" (e.g. {res.invalid[0]['text']!r})" if res.invalid else ""
        sys.exit(f"error: no proxies parsed from {a.file} - "
                 f"{len(res.invalid)} line(s) rejected{first}. "
                 f"Accepted: host:port, login:password@host:port, "
                 f"host:port:login:password")
    store.migrate()
    pool = store.upsert_pool(
        a.slug, label=a.label or a.slug, file=str(Path(a.file).resolve()),
        count=res.count, live=res.count, grade=a.grade, cost_per_ip=a.cost,
        host_note=a.note or "",
    )
    print(json.dumps({"pool": pool["slug"], "count": res.count,
                      "authenticated": res.authenticated_count, "grade": pool["grade"],
                      "file": pool["file"]}, indent=2))


def cmd_create(a) -> None:
    store.migrate()
    if a.pool and not store.get_pool(a.pool):
        sys.exit(f"pool {a.pool!r} not found — register it first with `pool`")
    c = store.create_campaign(
        name=a.name, lane="http", status="active", arm=0,
        proxy_pool_slug=a.pool, tz=a.tz, max_attempts=a.max_attempts,
        retry_failed=1,
    )
    _ensure_message_step(int(c["id"]))
    body = _copy_text(a.body, a.body_file)
    subject = _copy_text(a.subject, a.subject_file)
    if body is not None or subject is not None:
        _write_copy(int(c["id"]), body=body, subject=subject)
    print(json.dumps({"campaign": c["name"], "id": c["id"], "lane": c["lane"],
                      "pool": c.get("proxy_pool_slug"), "tz": c["tz"],
                      "armed": False, "max_attempts": c["max_attempts"]}, indent=2))


def cmd_identity(a) -> None:
    c = _campaign(a.campaign)
    out = {}
    for pair in a.set or []:
        if "=" not in pair:
            sys.exit(f"bad --set {pair!r} (want field=value)")
        field, value = pair.split("=", 1)
        store.set_identity(int(c["id"]), field.strip(), mode="fixed", value=value)
        out[field.strip()] = value
    for pair in a.map or []:
        if "=" not in pair:
            sys.exit(f"bad --map {pair!r} (want field=column)")
        field, col = pair.split("=", 1)
        store.set_identity(int(c["id"]), field.strip(), mode="map",
                            column_name=col.strip())
        out[field.strip()] = f"<{col.strip()}>"
    rows = store.list_identity(int(c["id"]))
    print(json.dumps({"campaign": c["name"], "set": out,
                      "identity": {r["field"]: (r.get("value") or r.get("column_name"))
                                   for r in rows}}, indent=2))


def cmd_import(a) -> None:
    c = _campaign(a.campaign)
    _ensure_message_step(int(c["id"]))
    rows: list[tuple[str, dict]] = []
    with open(a.csv, encoding="utf-8-sig", errors="replace", newline="") as fh:
        rdr = csv.DictReader(fh)
        headers = {str(h).lower(): h for h in (rdr.fieldnames or []) if h}
        url_h = headers.get(a.url_col.lower()) or next(
            (headers[h] for h in import_csv_mod.URL_HEADERS if h in headers), None)
        if not url_h:
            sys.exit(f"CSV has no {a.url_col!r} column (found: {rdr.fieldnames})")
        msg_h = headers.get(a.message_col.lower()) or next(
            (headers[h] for h in import_csv_mod.MESSAGE_HEADERS if h in headers), None)
        subj_h = next((headers[h] for h in import_csv_mod.SUBJECT_HEADERS
                       if h in headers), None)
        for r in rdr:
            url = (r.get(url_h) or "").strip()
            if not url:
                continue
            # EVERY other column is kept as lead_data. The `%company%`-style
            # tokens and the identity aliases both read it, so a plain
            # company/website/message sheet drives the form with no extra config.
            data = {k: v for k, v in r.items()
                    if k and k != url_h and v is not None}
            if msg_h and r.get(msg_h):
                data["message"] = r[msg_h]
            if subj_h and r.get(subj_h):
                data["subject"] = r[subj_h]
            rows.append((url, data))
    res = store.add_leads(int(c["id"]), rows)
    print(json.dumps({"campaign": c["name"], **res, "total_rows": len(rows)}, indent=2))


def cmd_arm(a) -> None:
    c = _campaign(a.campaign)
    on = a.on and not a.off
    store.update_campaign(int(c["id"]), arm=1 if on else 0)
    requeued = arm_mod.requeue_captured(int(c["id"])) if on else 0
    print(json.dumps({"campaign": c["name"], "armed": bool(on),
                      "requeued_captured": requeued,
                      "note": ("LIVE — real businesses will be POSTed"
                               if on else "capture only — real businesses are NOT POSTed")},
                     indent=2))


def cmd_run(a) -> None:
    c = _campaign(a.campaign)
    cid = int(c["id"])
    _ensure_message_step(cid)
    armed = arm_mod.campaign_armed(store.get_campaign(cid))
    print(f"[run] campaign={c['name']} armed={armed} "
          f"pool={c.get('proxy_pool_slug')} threads={a.threads} "
          f"per_domain={a.per_domain} limit={a.limit}")
    if not armed:
        print("[run] UNARMED — capturing only (no real POST). Use `arm --on` to go live.")
    totals = {"attempted": 0, "sent": 0, "unconfirmed": 0, "failed": 0,
              "skipped": 0, "captured": 0}
    ticks = 0
    last_settle = 0.0
    while True:
        out = http_lane.drain(
            cid, limit=a.limit, submit=True, solve_captcha=not a.no_captcha,
            per_domain=a.per_domain, threads=a.threads, reclaim_first=True,
        )
        ticks += 1
        for k in totals:
            totals[k] += int(out.get(k, 0) or 0)
        counters = store.lead_counters(cid)
        print(f"[tick {ticks}] claimed={out.get('claimed', 0)} "
              f"sent={out.get('sent', 0)} unconfirmed={out.get('unconfirmed', 0)} "
              f"failed={out.get('failed', 0)} skipped={out.get('skipped', 0)} "
              f"| remaining_pending={_pending_remaining(cid)}")
        if a.once:
            break
        if _pending_remaining(cid) <= 0 and int(out.get("claimed", 0) or 0) == 0:
            break
        if a.settle_every and time.time() - last_settle >= a.settle_every:
            last_settle = time.time()
            res = settle_mod.poll(campaign=cid)
            print(f"[settle] scanned={res['scanned']} settled={res['settled']} "
                  f"ambiguous={res['ambiguous']}"
                  + (f" errors={res['errors']}" if res.get("errors") else ""))
        if out.get("reason") in ("window_closed", "global_cap"):
            print(f"[run] stopping: {out['reason']}")
            break
        time.sleep(a.sleep)
    print(json.dumps({"campaign": c["name"], "ticks": ticks, "totals": totals,
                      "final_counters": store.lead_counters(cid)}, indent=2, default=str))


def cmd_status(a) -> None:
    c = _campaign(a.campaign)
    cid = int(c["id"])
    print(json.dumps({
        "campaign": c["name"], "armed": arm_mod.campaign_armed(c),
        "counters": store.lead_counters(cid),
        "outcomes": store.outcome_breakdown(cid),
        "metrics": http_lane.metrics(cid),
    }, indent=2, default=str))


def cmd_health(a) -> None:
    store.migrate()
    print(json.dumps(http_lane.health(), indent=2, default=str))


def cmd_settle(a) -> None:
    """Confirm `unconfirmed` sends from the mailbox their reply-to landed in.

    Runs standalone (`settle`) or on a cadence inside `run --settle N`. Matches
    on the per-lead plus-address the lane wrote into the form; a match is real
    delivery proof, so the row moves to `replied` with no second POST.
    """
    c = _campaign(a.campaign)
    store.migrate()
    print(json.dumps(settle_mod.poll(campaign=int(c["id"]), limit=a.limit),
                     indent=2, default=str))


# --------------------------------------------------------------------------- #
# arg parsing
# --------------------------------------------------------------------------- #
def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="HTTP contact-form lane — headless driver")
    ap.add_argument("--db", help="SQLite path (sets PANEL_DB_PATH)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("pool", help="register a proxy pool from a file")
    p.add_argument("--slug", required=True)
    p.add_argument("--file", required=True)
    p.add_argument("--label", default="")
    p.add_argument("--grade", default="datacenter",
                   help="datacenter|isp|residential|mobile (labelling only)")
    p.add_argument("--cost", type=float, default=0.0)
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_pool)

    p = sub.add_parser("create", help="create an HTTP-lane campaign")
    p.add_argument("--name", required=True)
    p.add_argument("--pool", default=None, help="proxy pool slug (optional = send direct)")
    p.add_argument("--tz", default="UTC")
    p.add_argument("--max-attempts", type=int, default=3, dest="max_attempts")
    p.add_argument("--subject", default=None, help="subject line (spintax + %%token%%)")
    p.add_argument("--subject-file", default=None, dest="subject_file")
    p.add_argument("--body", default=None, help="body copy (spintax + %%token%%)")
    p.add_argument("--body-file", default=None, dest="body_file")
    p.set_defaults(func=cmd_create)

    p = sub.add_parser("identity", help="set fixed form-fill fields")
    p.add_argument("--campaign", required=True)
    p.add_argument("--set", action="append",
                   help="field=value (repeatable): name, email, phone, company, "
                        "first name, last name, Title, Website, street, city, state, "
                        "zip, country, county, fax, subject")
    p.add_argument("--map", action="append",
                   help="field=column (repeatable): pull the field from a CSV column")
    p.set_defaults(func=cmd_identity)

    p = sub.add_parser("import", help="import a CSV of url,message rows")
    p.add_argument("--campaign", required=True)
    p.add_argument("--csv", required=True)
    p.add_argument("--url-col", default="url", dest="url_col")
    p.add_argument("--message-col", default="message", dest="message_col")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("copy", help="set the campaign subject/body copy")
    p.add_argument("--campaign", required=True)
    p.add_argument("--subject", default=None, help="subject line (spintax + %%token%%)")
    p.add_argument("--subject-file", default=None, dest="subject_file")
    p.add_argument("--body", default=None, help="body copy (spintax + %%token%%)")
    p.add_argument("--body-file", default=None, dest="body_file")
    p.add_argument("--append", action="store_true",
                   help="add another variation (A/B arm) instead of overwriting")
    p.set_defaults(func=cmd_copy)

    p = sub.add_parser("arm", help="toggle the send gate")
    p.add_argument("--campaign", required=True)
    p.add_argument("--on", action="store_true")
    p.add_argument("--off", action="store_true")
    p.set_defaults(func=cmd_arm)

    p = sub.add_parser("run", help="drain the queue (fetch/find/map/submit/confirm)")
    p.add_argument("--campaign", required=True)
    p.add_argument("--limit", type=int, default=200, help="leads claimed per tick")
    p.add_argument("--threads", type=int, default=10)
    p.add_argument("--per-domain", type=int, default=None, dest="per_domain",
                   help="cap same-host claims per tick (per-host pacing)")
    p.add_argument("--no-captcha", action="store_true", help="never spend a captcha solve")
    p.add_argument("--once", action="store_true", help="one tick only")
    p.add_argument("--settle", type=float, default=0.0, dest="settle_every",
                   help="seconds between IMAP settles (0=off; needs SETTLE_IMAP_*)")
    p.add_argument("--sleep", type=float, default=1.0, help="seconds between ticks")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("settle", help="confirm unconfirmed sends from the sender mailbox (IMAP)")
    p.add_argument("--campaign", required=True)
    p.add_argument("--limit", type=int, default=500, help="messages to scan")
    p.set_defaults(func=cmd_settle)

    p = sub.add_parser("status", help="counters + outcome breakdown")
    p.add_argument("--campaign", required=True)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("health", help="proxy + solver health")
    p.set_defaults(func=cmd_health)

    a = ap.parse_args(argv)
    if a.db:
        os.environ["PANEL_DB_PATH"] = a.db
    a.func(a)


if __name__ == "__main__":
    main()
