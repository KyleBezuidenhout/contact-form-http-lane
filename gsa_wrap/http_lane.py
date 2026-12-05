"""HTTP lane (Lane A) durable queue — claim / reclaim / prescreen-cache / writeback.

This is the HTTP-rung counterpart of :mod:`gsa_wrap.lane_b_queue`. It does NOT
rebuild storage: the ``leads`` table (+``ix_leads_due``) already *is* a durable
due-queue; ``row_hash`` is the dedupe key; ``campaigns.STATUSES``/``REASONS`` is
the canonical vocabulary. This module is the thin adapter that:

  * claims a batch atomically (marks ``in_flight`` so a 2nd worker can't double-claim),
  * consults the persistent prescreen negative-cache (A2) so a cached-dead host
    never spends a DNS/HEAD/proxy byte again,
  * defers to :func:`gsa_v2.runner.process_campaign` for the send half (threads +
    proxy policy + writeback), passing the claimed leads in,
  * reclaims ``in_flight`` rows orphaned by a crash (``reclaim_stale``).

Keeps Lane A runnable standalone:

    python -m gsa_wrap.http_lane --campaign NAME [--limit N] [--submit] [--reclaim]
                                 [--arm a|b] [--per-domain N]
"""

from __future__ import annotations

import argparse

from . import store


def per_lead_identity(campaign_id: int, lead: dict) -> dict:
    """Per-lead identity dict for the HTTP engine (Phase 5).

    Mirrors the browser lane's per-lead identity: the answer is derived from the
    campaign identity config + the lead's own data, with an optional sender-mailbox
    pool giving each domain a sticky mailbox + a reply-to plus-address keyed on the
    LEAD id (`local+<lead_id>@domain`). Degrades to the campaign identity when
    nothing per-lead is set.
    """
    fields = dict(lead.get("fields") or {})
    # A raw lead row (not from claim_batch) has no `fields`; load its lead_data.
    if not fields and lead.get("id") is not None:
        try:
            fields = store.lead_data(int(lead["id"]))
        except Exception:
            fields = {}
    out: dict[str, str] = {k: str(fields[k]) for k in
                           ("name", "first", "last", "email", "phone", "company")
                           if fields.get(k)}
    try:
        for r in store.list_identity(campaign_id):
            field = str(r.get("field") or "").strip().lower()
            if not field or int(r.get("manual") or 0):
                continue
            mode = str(r.get("mode") or "")
            if mode == "fixed" and str(r.get("value") or "") != "":
                out[field] = str(r["value"])
            elif mode == "map":
                col = str(r.get("column_name") or "")
                if col and col in fields:
                    out[field] = str(fields[col])
    except Exception:
        pass
    # sticky sender mailbox + plus-address reply-to (if a pool is configured)
    try:
        from . import lane_b_identity as _ident
        pool = _ident.get_pool(campaign_id)
        if pool:
            dom = store.domain_key(lead.get("url", ""))
            mailbox = _ident.pick_mailbox(pool, dom, sticky=fields.get(_ident.POOL_KEY))
            if mailbox and lead.get("id") is not None:
                lid = int(lead["id"])
                # A plus-address keyed on the LEAD id (not the send_logs row id, which
                # only exists after the POST) is the reply-to: replies come back to
                # local+<lead>@domain, so each reply is attributable to its lead and
                # stable across a retry. Without this every reply from a mailbox
                # landed in one undifferentiated inbox.
                out["email"] = _ident.plus_address(mailbox, lid)
                store.set_lead_data(lid, _ident.POOL_KEY, mailbox)
                store.set_lead_data(lid, _ident.REPLY_KEY, out["email"])
        if out.get("name"):
            parts = str(out["name"]).split()
            out.setdefault("first", parts[0] if parts else "")
            out.setdefault("last", " ".join(parts[1:]) if len(parts) > 1 else "")
    except Exception:
        pass
    # Random identity (seed-stable per campaign|url): every field the operator
    # left unset is drawn from ONE coherent address row, so city/zip/state/
    # country always agree and a re-queue re-sends the same person. Operator
    # pins (fixed/mapped) constrain the pick (e.g. country -> only that country).
    try:
        from . import geo_pool as _geo
        pins = {k: v for k, v in out.items() if v}
        person = _geo.person_for(str(campaign_id), lead.get("url", ""), pins=pins)
        for _k, _v in person.to_dict().items():
            if _v and not out.get(_k):
                out[_k] = _v
    except Exception:
        pass
    return out

# Statuses a claim may pick up — the positive vocabulary, so the query needs no
# `status NOT IN (...)` list: every other status is terminal and never re-claimed
# (sent/contacted/completed/replied/skipped/unconfirmed/failed/unreachable/
# blocked/parse_error/submit_failed/validation_error/rate_limited/server_error/
# timeout/no_contact_page/no_form). ``ix_leads_due`` (campaign_id, status,
# next_due_at) indexes exactly this predicate.
_DUE_STATUSES = ("pending", "retry")

STALE_CLAIM_SECS = 900.0     # 15 min: an in_flight row older than this is orphaned


def _excluded() -> str:
    return ",".join("?" * len(_DUE_STATUSES))


def claim_batch(campaign_id: int, limit: int, *, now_ts: float | None = None,
                per_domain: int | None = None, skip_cached: bool = True) -> list[dict]:
    """Atomically claim up to ``limit`` due leads for the HTTP lane.

    Cached-dead hosts (from the prescreen negative-cache) are skipped without a
    probe. Claimed rows flip to ``in_flight`` in one transaction (double-claim
    safe). ``per_domain`` caps same-host claims per batch (per-host pacing).
    """
    ts = now_ts if now_ts is not None else store.now()
    with store.tx() as c:
        rows = c.execute(
            f"SELECT * FROM leads WHERE campaign_id=? AND status IN ({_excluded()}) "
            "AND (next_due_at IS NULL OR next_due_at<=?) "
            "ORDER BY COALESCE(next_due_at,0), id LIMIT ?",
            (campaign_id, *_DUE_STATUSES, ts, int(limit * 2 if per_domain else limit)),
        ).fetchall()
        ids: list[int] = []
        seen: dict[str, int] = {}
        for r in rows:
            dom = r["domain"] or store.domain_key(r["url"])
            if skip_cached:
                cached = store.cache_get(dom, now_ts=ts)
                if cached and cached["verdict"] in ("dead_domain", "unreachable"):
                    ids_to_skip = True
                else:
                    ids_to_skip = False
            else:
                ids_to_skip = False
            if ids_to_skip:
                ids.append(int(r["id"]))  # claim then immediately settle below
                continue
            if per_domain is not None and dom:
                if seen.get(dom, 0) >= per_domain:
                    continue
                seen[dom] = seen.get(dom, 0) + 1
            ids.append(int(r["id"]))
            if len(ids) >= limit:
                break
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        c.execute(f"UPDATE leads SET status='in_flight', claimed_at=? WHERE id IN ({marks})",
                  [ts, *ids])
        claimed: list[dict] = []
        for lid in ids:
            row = c.execute("SELECT * FROM leads WHERE id=?", (lid,)).fetchone()
            data = {d["key"]: d["value"]
                    for d in c.execute("SELECT key, value FROM lead_data WHERE lead_id=?", (lid,))}
            claimed.append({**dict(row), "fields": data})
    store.event("http_lane_claim", f"claimed {len(claimed)} lead(s)", campaign_id=campaign_id)
    return claimed


def settle_prescreen(leads: list[dict], *, now_ts: float | None = None) -> list[dict]:
    """For claimed leads whose host is cached-dead, settle them NOW (no send).

    Returns the leads that should actually be sent; the rest are settled
    ``skipped`` with the cached bucket as the reason.
    """
    ts = now_ts if now_ts is not None else store.now()
    live: list[dict] = []
    for lead in leads:
        dom = lead.get("domain") or store.domain_key(lead.get("url", ""))
        cached = store.cache_get(dom, now_ts=ts)
        if cached and cached["verdict"] in ("dead_domain", "unreachable"):
            _reason = "dns_fail" if cached["verdict"] == "dead_domain" else "timeout"
            store.set_lead_status(int(lead["id"]), "skipped", reason=_reason,
                                  last_result=cached["verdict"])
            store.event("http_lane_prescreen_skip",
                        f"{lead.get('url')} cached {cached['verdict']}",
                        campaign_id=lead.get("campaign_id"), data={"bucket": cached["verdict"]})
        else:
            live.append(lead)
    return live


def reclaim_stale(older_than_s: float = STALE_CLAIM_SECS, *,
                  campaign_id: int | None = None, now_ts: float | None = None) -> int:
    """Return orphaned ``in_flight`` rows to ``retry`` (crash recovery). Idempotent."""
    ts = now_ts if now_ts is not None else store.now()
    cutoff = ts - float(older_than_s)
    sql = ("UPDATE leads SET status='retry', next_due_at=? "
           "WHERE status='in_flight' AND (claimed_at IS NULL OR claimed_at<=?)")
    params: list = [ts, cutoff]
    if campaign_id is not None:
        sql += " AND campaign_id=?"
        params.append(campaign_id)
    with store.tx() as c:
        n = int(c.execute(sql, params).rowcount)
    if n:
        store.event("http_lane_reclaim", f"reclaimed {n} stale in_flight lead(s)",
                    campaign_id=campaign_id)
    return n


def drain(campaign_id: int, *, limit: int = 200, submit: bool = True,
          solve_captcha: bool = False, arm: str | None = None,
          per_domain: int | None = None, threads: int | None = None,
          prescreen: bool = True, reclaim_first: bool = True,
          respect_window: bool = False, per_hour: int | None = None,
          spacing_secs: float | None = None, force: bool = False,
          health_test: bool = False) -> dict:
    """One claim -> prescreen-cache settle -> run -> writeback cycle.

    Uses :func:`gsa_v2.runner.process_campaign` for the send half with the claimed
    leads injected, so the durable claim and the thread/proxy machinery compose.

    Phase 7 gates (opt-in): ``respect_window`` claims nothing when the campaign's
    tz window is shut; ``per_hour`` is a global submits/hour ceiling;
    ``spacing_secs`` pushes sibling same-domain leads' due time out so hosts are
    not hammered in one tick.
    """
    from gsa_v2 import runner

    now_ts = store.now()
    if respect_window and not force:
        try:
            from . import window as _win
            win = _win.window_from(store.get_campaign(campaign_id), store.get_schedule(campaign_id))
            if not _win.is_open(win, now_ts):
                return {"claimed": 0, "reason": "window_closed", "attempted": 0,
                        "sent": 0, "skipped": 0, "failed": 0}
        except Exception:
            pass
    if per_hour and not force and _submits_last_hour(campaign_id) >= per_hour:
        return {"claimed": 0, "reason": "global_cap", "attempted": 0,
                "sent": 0, "skipped": 0, "failed": 0}

    if reclaim_first:
        reclaim_stale(campaign_id=campaign_id)
    claimed = claim_batch(campaign_id, limit, per_domain=per_domain)
    if spacing_secs and claimed:
        _space_domains(campaign_id, claimed, spacing_secs)
    leads = settle_prescreen(claimed)
    if not leads:
        return {"claimed": len(claimed), "attempted": 0, "sent": 0, "failed": 0,
                "skipped": len(claimed), "prescreen_skipped": len(claimed) - len(leads)}
    # Egress: an explicit ``arm`` is a manual override (canonical http:// strings,
    # so ProxyPolicy/Engine get a str not a Proxy). With no arm we pass ``None``
    # so the runner resolves THIS campaign's pinned pool (proxy_pool_slug) and
    # rotates the whole pool, banning dead IPs — not a single IP.
    proxies = None
    if arm:
        from . import proxies as _px
        proxies = ["http://" + e.to_gsa() for e in _px.read_arm(arm).entries]
    out = runner.process_campaign(
        campaign_id, leads=leads, batch=len(leads), proxies=proxies,
        solve_captcha=solve_captcha, threads=threads, prescreen=prescreen,
        health_test=health_test,
    )
    summ = out.to_dict() if hasattr(out, "to_dict") else dict(out)
    summ["claimed"] = len(claimed)
    summ["prescreen_skipped"] = len(claimed) - len(leads)
    return summ


def _submits_last_hour(campaign_id: int) -> int:
    since = store.now() - 3600
    r = store.one("SELECT COUNT(*) AS n FROM send_logs WHERE campaign_id=? AND "
                  "result_code='success_confirmed' AND queued_at>=?", (campaign_id, since))
    return int(r["n"] if r else 0)


def _space_domains(campaign_id: int, claimed: list[dict], spacing_secs: float) -> None:
    """Push sibling pending leads of a just-claimed domain out by ``spacing_secs``
    so the same host is not re-claimed on the very next tick."""
    doms = {l.get("domain") or store.domain_key(l.get("url", "")) for l in claimed}
    doms.discard("")
    due = store.now() + float(spacing_secs)
    with store.tx() as c:
        for dom in doms:
            c.execute("UPDATE leads SET next_due_at=? WHERE campaign_id=? AND domain=? "
                      "AND status IN ('pending','retry') "
                      "AND (next_due_at IS NULL OR next_due_at<?)",
                      (due, campaign_id, dom, due))


# ---------------------------------------------------------------------------
# Phase 8 — live metrics / health (derived from the durable store, not RAM)
# ---------------------------------------------------------------------------

def metrics(campaign_id: int, *, since: float | None = None) -> dict:
    """Queue depth + outcome histogram + bytes/h, derived from the store so the
    numbers survive a crash (A7: reconstructable metrics)."""
    now_ts = store.now()
    since = since if since is not None else now_ts - 3600
    counters = store.lead_counters(campaign_id)
    by_result: dict[str, int] = {}
    for r in store.q("SELECT result_code, COUNT(*) n FROM send_logs WHERE campaign_id=? "
                     "AND queued_at>=? GROUP BY result_code", (campaign_id, since)):
        by_result[r["result_code"]] = int(r["n"])
    sent_h = by_result.get("success_confirmed", 0)
    payload = r"""SELECT COUNT(*) n, COALESCE(SUM(LENGTH(rendered_body)),0) b
                  FROM send_logs WHERE campaign_id=? AND queued_at>=?"""
    row = store.one(payload, (campaign_id, since))
    row = dict(row) if row else {}
    attempts = sum(int(v or 0) for v in counters.values())
    return {
        "campaign_id": campaign_id,
        "queue_depth": sum(counters.get(s, 0) for s in ("pending", "retry", "in_flight")),
        "counters": counters,
        "results_last_hour": by_result,
        "sent_per_hour": sent_h,
        "attempts": attempts,
        "bytes_last_hour": int(row.get("b") or 0),
        "cache_entries": len(store.q("SELECT domain FROM lane_cache")),
    }


def health() -> dict:
    """Egress + solver health summary for the panel."""
    from . import lane_b_proxy as _pxhealth
    healths = []
    for r in store.q("SELECT * FROM proxy_health"):
        healths.append({"proxy": r["proxy_key"], "consecutive_fails": r["consecutive_fails"],
                        "bans": r["bans"],
                        "cooldown_until": r["cooldown_until"],
                        "cooling": _pxhealth.in_cooldown(r["proxy_key"])})
    solvers = []
    for r in store.q("SELECT * FROM solver_health"):
        total = int(r["ok"]) + int(r["fail"]) or 1
        solvers.append({"provider": r["provider"], "ok": r["ok"], "fail": r["fail"],
                        "success_rate": round(int(r["ok"]) / total, 3),
                        "cooling": bool(r["cooldown_until"] and r["cooldown_until"] > store.now())})
    cache_by_verdict = {r["verdict"]: int(r["n"]) for r in store.q(
        "SELECT verdict, COUNT(*) n FROM lane_cache GROUP BY verdict")}
    alerted: list[dict] = []
    try:
        from . import solver_router as _sr
        alerted = _sr.low_balance_alerts()
    except Exception:
        pass
    return {"status": "ok", "proxy_health": healths, "solver_health": solvers,
            "prescreen_cache": cache_by_verdict, "low_balance_alerts": alerted}


def main(argv=None):
    ap = argparse.ArgumentParser(description="HTTP lane durable queue (claim/run/writeback)")
    ap.add_argument("--campaign", required=True)
    ap.add_argument("--limit", type=int, default=100)
    ap.add_argument("--submit", action="store_true")
    ap.add_argument("--solve-captcha", dest="solve_captcha", action="store_true")
    ap.add_argument("--arm", default=None)
    ap.add_argument("--per-domain", type=int, default=None)
    ap.add_argument("--threads", type=int, default=None)
    ap.add_argument("--no-prescreen", dest="prescreen", action="store_false")
    ap.add_argument("--reclaim", action="store_true")
    args = ap.parse_args(argv)

    store.migrate()
    camp = store.get_campaign(args.campaign)
    if not camp:
        raise SystemExit(f"campaign not found: {args.campaign!r}")
    import json
    print(json.dumps(drain(int(camp["id"]), limit=args.limit, submit=args.submit,
                           solve_captcha=args.solve_captcha, arm=args.arm,
                           per_domain=args.per_domain, threads=args.threads,
                           prescreen=args.prescreen, reclaim_first=args.reclaim),
                     indent=2, default=str))


if __name__ == "__main__":
    main()
