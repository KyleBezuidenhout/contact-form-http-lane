"""
Rolling-refill drip scheduler.

The panel owns the schedule and the text; GSA owns the browser. Each tick:

  1. Skip campaigns whose tz-local window is shut or whose daily cap is spent.
  2. Prime the campaign's `.prj` (point + start the project FIRST, then write
     rows) so GSA never resolves a half-written file.
  3. Top the import buffer up to `buffer_size` by appending rendered rows.
     Append-only: GSA deletes each row as it consumes it (`import del on`), so the
     file stays small and both sides stay in step.
  4. Reconcile exports (feedback loop).
  5. Write a `tick` event + metrics.

Restart safety: the buffer is rebuilt from the DB from scratch. `send_logs` rows
with `result_code='queued'` are exactly the rows that were written and not yet
confirmed, so after a crash we re-render (deterministically) and rewrite them, and
reconcile any export backlog before refilling again.

Nothing here drives GSA's UI. Every GSA interaction goes through the same
`project_io.apply_settings` / `process.*` primitives the rest of the panel uses.
"""

from __future__ import annotations

import csv
import io
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import feedback, ident as ident_mod, pools, process, project_io, render, store, window as window_mod
from .config_io import ConfigError

OUTPUT_COLUMNS = ("URL", "Message", "Subject")


def _identity_extra_columns(campaign: dict) -> list[str]:
    """Identity fields mapped to a CSV column need that column in the import
    file — GSA resolves `%csv-<Column>%` from the row, and the live buffer only
    ever carries OUTPUT_COLUMNS. Ordered, de-duped."""
    cols: list[str] = []
    for r in store.list_identity(int(campaign["id"])):
        if str(r.get("mode") or "") != "map":
            continue
        col = str(r.get("column_name") or r.get("column") or "").strip()
        if col and col not in cols:
            cols.append(col)
    return cols


def _buffer_columns(campaign: dict) -> list[str]:
    return list(OUTPUT_COLUMNS) + [c for c in _identity_extra_columns(campaign)
                                   if c not in OUTPUT_COLUMNS]


@dataclass
class TickReport:
    ts: float = field(default_factory=time.time)
    campaigns: list[dict] = field(default_factory=list)
    queued: int = 0
    reinfused: int = 0
    reconciled: int = 0
    skipped: int = 0
    native_sent: int = 0
    captured: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ts": self.ts, "queued": self.queued, "reinfused": self.reinfused,
            "reconciled": self.reconciled, "skipped": self.skipped,
            "native_sent": self.native_sent, "captured": self.captured,
            "campaigns": self.campaigns, "errors": self.errors,
        }


# --------------------------------------------------------------------------
# buffer file
# --------------------------------------------------------------------------
def _write_header(path: Path, *, extra: list[str] | None = None,
                  columns: list[str] | None = None) -> None:
    base = list(columns) if columns is not None else list(OUTPUT_COLUMNS)
    cols = base + [c for c in (extra or []) if c not in base]
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    w.writerow(cols)
    path.write_bytes(buf.getvalue().encode("utf-8-sig"))


def _append_rows(path: Path, rows: list[dict]) -> None:
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    for r in rows:
        w.writerow([r.get(c, "") for c in r])
    with path.open("ab") as fh:
        fh.write(buf.getvalue().encode("utf-8"))


def _read_buffer_rows(path: Path) -> list[list[str]]:
    """
    The import file parsed as CSV rows (header first), physical newlines inside
    quoted cells collapsed. One logical row can be several physical lines when a
    Message cell contains blank lines, so a `splitlines()` count is wrong — the
    same reason `_remove_buffer_rows` rebuilds rather than filters lines.
    """
    if not path.exists():
        return []
    text = path.read_bytes().decode("utf-8-sig", errors="replace")
    rows = list(csv.reader(io.StringIO(text)))
    return [r for r in rows if any(c.strip() for c in r)]


def live_buffer_rows(campaign: dict) -> int:
    """
    Rows physically in the import file, minus the header.

    This is the number the pacing is derived from: it is what GSA still has to
    chew through. The DB says the same thing (`status='queued'`), but the file is
    the ground truth GSA acts on, and they can drift if someone edits it by hand.
    """
    rows = _read_buffer_rows(
        Path(str(campaign.get("import_path") or store.csv_path_for(campaign["name"]))))
    return max(0, len(rows) - 1)


def _norm_domain(url: str) -> str:
    """
    The comparable identity of a buffer row: its whole-site key. Delegates to
    ``store.domain_key`` so the keys in the live file and the keys in ``leads``
    (and the blocklist) are produced by the SAME normaliser — a lead's site
    always matches the row sitting in its import file underneath it.
    """
    return store.domain_key(url)


def buffer_urls(campaign: dict) -> set[str]:
    """Lead domains still physically in the import file, normalised.

    The file, not the DB, is the ground truth for "GSA has not chewed this row
    yet": GSA deletes each row as it consumes it and the panel appends on
    refill, so the two sides stay in step either way. A row GSA has already
    removed is either confirmed by a tick's reconcile or picked up by the
    export tail afterwards — either way its outcome is decided, and no reset
    may re-render it.
    """
    out: set[str] = set()
    rows = _read_buffer_rows(
        Path(str(campaign.get("import_path") or store.csv_path_for(campaign["name"]))))
    for r in rows[1:]:
        if r and r[0]:
            d = _norm_domain(r[0])
            if d:
                out.add(d)
    return out


def reset_buffer(campaign: dict, *, ts: float | None = None) -> tuple[int, int, int]:
    """
    Clear the import file and put back the leads that are still in it.

    The flip is FILE-AWARE, and that one rule is the whole double-send guard:
    a `queued` lead goes back to `pending` only if its row is physically in
    the file right now. GSA can only send rows that are in the file, so a row
    not in the file has already been consumed — and those leads stay exactly
    where they are. A `queued` lead is invisible to the refill (`pending`
    only), so it can never be re-rendered; its export receipt (tailing by the
    reconcile step) lands the real outcome later.

    The `queued` log row of an already-consumed lead is closed instead, so the
    open-`queued` logs always mean exactly "row still in the file". If the
    receipt does arrive afterwards, the export tail still confirms and
    advances the lead (it re-creates its log row if it was closed, then
    confirms that) — so closing the log can only make the bookkeeping
    honest, it can never lose or double a send.

    Leads that do come back get `next_due_at` set to now: queued rows were
    spread across the window, so their stamps are in the future, and left
    alone a Start would find nothing due for minutes or hours.

    Returns (rows_cleared, leads_requeued, logs_closed).
    """
    ts = ts if ts is not None else time.time()
    cid = int(campaign["id"])
    still_in = buffer_urls(campaign)
    re_, closed = [], []
    for r in store.q("SELECT id, url FROM leads WHERE campaign_id=? AND status='queued'",
                     (cid,)):
        (re_ if _norm_domain(r["url"]) in still_in else closed).append(int(r["id"]))
    p = Path(str(campaign.get("import_path") or store.csv_path_for(campaign["name"])))
    removed = live_buffer_rows(campaign)
    _write_header(p)
    with store.tx() as c:
        if re_:
            c.executemany(
                "UPDATE leads SET status='pending', next_due_at=? WHERE id=?",
                [(ts, lid) for lid in re_])
            c.executemany(
                "UPDATE send_logs SET result_code='failed_unknown', "
                "detail='buffer reset — row pulled before send', confirmed_at=? "
                "WHERE campaign_id=? AND lead_id=? AND result_code='queued'",
                [(ts, cid, lid) for lid in re_])
        if closed:
            # The lead keeps its `queued` lock; only the bookkeeping log row is
            # closed, so "open queued log" == "row in the file" still.
            c.executemany(
                "UPDATE send_logs SET result_code='failed_unknown', "
"detail='buffer reset — row already consumed, outcome may follow', "
            "confirmed_at=? WHERE campaign_id=? AND lead_id=? "
            "AND result_code='queued'",
            [(ts, cid, lid) for lid in closed])
    return removed, len(re_), len(closed)


def skip_lead(campaign: dict, lead: dict, *, reason: str, ts: float | None = None) -> None:
    """
    A single lead to "skipped": it cannot be queued (it is on the global
    blocklist), so it must never be re-pitched. The open queued log is closed so
    "open log == row in file" stays true; if a send receipt arrives afterwards
    the export tail re-creates the log and confirms it — bookkeeping only.
    """
    ts = ts if ts is not None else time.time()
    cid = int(campaign["id"])
    with store.tx() as c:
        c.execute("UPDATE leads SET status='skipped', next_due_at=? WHERE id=?", (ts, int(lead["id"])))
        c.execute(
            "UPDATE send_logs SET result_code='filtered', detail=?, confirmed_at=? "
            "WHERE campaign_id=? AND lead_id=? AND result_code='queued'",
            (reason, ts, cid, int(lead["id"])))


def _remove_buffer_rows(campaign: dict, drop_keys: set[str]) -> int:
    """
    Rewrite the import file without the rows that were just blocklisted.

    Parsed with the csv module (NOT a physical-line split): a Message cell can
    contain quoted newlines, so one logical row can span several physical lines.
    A naive line filter would keep a removed row's continuation lines and
    corrupt the file. Rebuilding with the same writer settings the buffer itself
    uses (QUOTE_MINIMAL, CRLF) keeps the survivor rows byte-equivalent.

    GSA can only send rows that are in the file, so this is the only way to stop
    a lead that is already physically queued. ``drop_keys`` holds site keys (as
    :func:`_norm_domain` computes them) so the match is identical to
    :func:`buffer_urls`.
    """
    path = Path(str(campaign.get("import_path") or store.csv_path_for(campaign["name"])))
    rows = _read_buffer_rows(path)
    if not rows:
        return 0
    header, body = rows[0], rows[1:]
    keep, removed = [], 0
    for r in body:
        d = _norm_domain(r[0]) if r else ""
        if d and d in drop_keys:
            removed += 1
        else:
            keep.append(r)
    if not removed:
        return 0
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    for r in [header, *keep]:
        w.writerow(r)
    path.write_bytes(buf.getvalue().encode("utf-8-sig"))
    return removed


def skip_blocked(campaign: dict, domain_key: str) -> dict:
    """
    Apply a blocklist entry to one campaign: every non-terminal lead of that
    site key whose row is still in the live buffer gets pulled out of the file
    and flipped to ``skipped``; other non-sent leads are just flipped. Sent leads
    are left alone — the pitch already went, there is nothing to stop.

    Returns a small report for the caller to aggregate.
    """
    dkey = store.domain_key(domain_key)
    ts = time.time()
    if not dkey:
        return {"skipped": 0, "purged": 0, "campaign": campaign["name"]}
    # Non-terminal statuses a blocklist can still intercept. `sent` is excluded
    # by the caller; `failed`/`paused` lead nowhere, so flip them too so the
    # operator sees a single, honest "skipped (blocklisted)" outcome.
    sql = ("SELECT * FROM leads WHERE campaign_id=? AND domain=? AND status IN "
           "('pending','queued','failed','paused','replied')")
    leads = [dict(r) for r in store.q(sql, (int(campaign["id"]), dkey))]
    if not leads:
        return {"skipped": 0, "purged": 0, "campaign": campaign["name"]}
    in_file = buffer_urls(campaign)
    to_purge = [l for l in leads if _norm_domain(l["url"]) in in_file]
    purged = _remove_buffer_rows(campaign, {_norm_domain(l["url"]) for l in to_purge})
    for l in leads:
        skip_lead(campaign, l, reason="skipped — site blocklisted", ts=ts)
    return {"skipped": len(leads), "purged": purged, "campaign": campaign["name"]}


# --------------------------------------------------------------------------
# prj priming
# --------------------------------------------------------------------------
def prime_project(campaign: dict, schedule: dict, *, switch: bool = True) -> dict:
    """
    Point the project at our file, then start it. Order is load-bearing.

    Written last-to-first so that when `sender on` flips to 1 the project already
    has its import file, delete-after, export files and window in place.
    """
    out: dict = {"project": None, "written": False, "switched": False, "notes": []}
    name = campaign.get("prj_path") or campaign["name"]
    try:
        prj_path = project_io._path(name)
    except ConfigError as exc:
        out["notes"].append(str(exc))
        return out
    out["project"] = prj_path.stem

    win = window_mod.window_from(campaign, schedule)
    csv_path = Path(str(campaign.get("import_path") or store.csv_path_for(campaign["name"])))

    updates: dict[str, object] = {
        # import wiring
        "scheduler::import on": True,
        "scheduler::import file": str(csv_path),
        "scheduler::import del on": True,
        # exports (paths; the `on` flags follow)
        "scheduler::export format": int(schedule.get("export_format") or 1),
    }
    exports = {
        "scheduler::export sent on": ("sent_export", "sent"),
        "scheduler::export failed on": ("failed_export", "failed"),
        "scheduler::export filtered on": ("filtered_export", "filtered"),
    }
    for key, (field_name, kind) in exports.items():
        target = campaign.get(field_name) or str(store.data_dir() / f"export_{kind}_{campaign['id']}.csv")
        updates[key] = True
        updates[key.replace(" on", " file")] = target
        if not campaign.get(field_name):
            store.update_campaign(int(campaign["id"]), **{field_name: target})
            campaign[field_name] = target
    if campaign.get("control"):
        updates["scheduler::start other prj on"] = True
        updates["scheduler::start other prj"] = str(campaign["control"])
    # The sender window LAST, so it only opens once everything above is true.
    updates.update(window_mod.gsa_sender_keys(win))

    try:
        res = project_io.apply_settings(updates, prj_path)
        out["written"] = bool(res.get("changed"))
        out["result"] = res
    except (ConfigError, OSError) as exc:
        out["notes"].append(f"prj write failed: {exc}")
        return out

    if switch and schedule.get("start_other_prj"):
        out["switched"] = _ensure_project_active(out["project"], notes=out["notes"])
    return out


def _ensure_project_active(project_stem: str, *, notes: list[str]) -> bool:
    """
    Make GSA actually be running the intended project.

    With one occupied project this is a no-op. `start other prj` is the documented
    way GSA switches, but its semantics under a single project are unverified, so
    this reports rather than guesses when the app is not running at all.
    """
    st = process.status()
    if not st.running:
        notes.append("GSA not running — launch it or press Start")
        return False
    return True


# --------------------------------------------------------------------------
# refill
# --------------------------------------------------------------------------
def _copy_slot(campaign_id: int) -> dict | None:
    """The campaign's single copy holder. Kept as a hidden one-row `step` so the
    variations FK stays valid; the UI no longer exposes it as a 'step'."""
    return store.first_step(campaign_id)


def ensure_copy_slot(campaign_id: int) -> dict:
    """The holder for a campaign's variations, created on first use."""
    slot = store.first_step(campaign_id)
    if slot:
        return slot
    slot = store.add_step(campaign_id, day_offset=0, name="Copy")
    store.add_variation(int(slot["id"]), label="A", body_tpl="")
    return slot


def _variations_for(campaign_id: int) -> list[dict]:
    slot = store.first_step(campaign_id)
    if not slot:
        return []
    return store.list_variations(int(slot["id"]), enabled_only=False)


def _split_variations(campaign: dict) -> list[dict]:
    """Enabled variations with the weight the split mode implies.

    `split_even` (default) ignores stored weights so every enabled variation gets
    an equal share; turning it off uses the per-variation weights.
    """
    return _copy_inputs(int(campaign["id"]), bool(campaign.get("split_even", 1)))[0]


def _snippets_for(campaign_id: int) -> dict[str, str]:
    """``{name: body}`` for the campaign's snippets (project-wide ones included)."""
    return _copy_inputs(int(campaign_id), True)[1]


_COPY_CACHE: dict[tuple[int, bool], tuple[int, list[dict], dict[str, str]]] = {}
_COPY_LOCK = threading.RLock()
_COPY_CACHE_MAX = 64


def _copy_inputs(campaign_id: int, split_even: bool
                 ) -> tuple[list[dict], dict[str, str]]:
    """The rendered inputs for a campaign - memoised until the copy changes.

    ``render_one`` used to run four SELECTs per lead, three of which returned rows
    that only change when an operator edits the copy. Keyed on both the campaign's
    copy generation (so an edit lands on the next lead) and the split mode.
    """
    key = (campaign_id, split_even)
    gen = store.copy_gen()
    with _COPY_LOCK:
        hit = _COPY_CACHE.get(key)
        if hit is not None and hit[0] == gen:
            return hit[1], hit[2]
        slot = store.first_step(campaign_id)
        if not slot:
            vars_: list[dict] = []
        else:
            vars_ = store.list_variations(int(slot["id"]), enabled_only=True)
            if split_even:
                vars_ = [{**v, "weight": 1} for v in vars_]
        snippets = {s["name"]: s["body"]
                    for s in store.list_snippets(campaign_id) if s.get("name")}
        if len(_COPY_CACHE) >= _COPY_CACHE_MAX:
            _COPY_CACHE.clear()
        _COPY_CACHE[key] = (gen, vars_, snippets)
        return vars_, snippets


def has_copy(campaign_id: int) -> bool:
    """True when at least one enabled variation has non-blank copy."""
    return any(str(v.get("body_tpl") or "").strip()
               for v in _copy_inputs(int(campaign_id), True)[0])


def render_one(campaign: dict, lead: dict, *, variation: dict | None = None) -> render.Rendered:
    variations = _split_variations(campaign)
    snippets = _snippets_for(int(campaign["id"]))
    data = store.lead_data(int(lead["id"]))
    return render.render(
        lead=lead, data=data, variations=variations,
        tz_name=str(campaign.get("tz") or "UTC"), snippets=snippets,
        variation=variation, ordinal=lead.get("variation_ordinal"),
    )


def _project_message(campaign: dict) -> dict[str, str]:
    """Deprecated wrapper: the copy no longer falls back to the project file.
    Kept for any caller still importing it."""
    name = campaign.get("prj_path") or campaign["name"]
    try:
        summary = project_io.read_summary(name)
    except (ConfigError, RuntimeError, OSError):
        return {}
    return {"subject": summary.get("message", {}).get("subject", ""),
            "body": summary.get("message", {}).get("body", "")}


def refill(campaign: dict, schedule: dict, report: TickReport, *, ts: float | None = None,
           max_rows: int | None = None) -> int:
    """
    Top the buffer up to `buffer_size`. Returns the number of rows appended.

    `max_rows` (when given) is a hard ceiling on how many rows this call may add
    — the proxy-pool share's remaining budget. Escalating gap: if a lead fails to
    render the loop stops rather than spinning, and `min_gap_secs` is applied to
    the next lead's `next_due_at`.
    """
    cid = int(campaign["id"])
    ts = ts if ts is not None else time.time()
    buffer_size = max(1, int(schedule.get("buffer_size") or 60))
    have = live_buffer_rows(campaign)
    deficit = buffer_size - have
    if max_rows is not None:
        deficit = min(deficit, int(max_rows))
    if deficit <= 0:
        return 0

    win = window_mod.window_from(campaign, schedule)
    interval = window_mod.spread_interval(win, queued_now=have)

    due = store.due_leads(cid, limit=deficit, now_ts=ts)
    if not due:
        return 0

    path = Path(str(campaign.get("import_path") or store.csv_path_for(campaign["name"])))
    extra_cols = _identity_extra_columns(campaign)
    if not path.exists():
        _write_header(path, columns=_buffer_columns(campaign))

    rows: list[dict] = []
    appended: list[tuple[int, render.Rendered, dict]] = []
    for i, lead in enumerate(due):
        try:
            rendered = render_one(campaign, lead)
        except Exception as exc:                      # keep the loop alive
            report.errors.append(f"{campaign['name']}: render {lead['url']}: {exc}")
            continue
        row = {"URL": lead["url"], "Message": rendered.body, "Subject": rendered.subject}
        if extra_cols:
            data = store.lead_data(int(lead["id"]))
            for c in extra_cols:
                row[c] = str(data.get(c, ""))
        rows.append(row)
        appended.append((int(lead["id"]), rendered, lead))
        lead["_next_due"] = ts + interval * (i + 1)

    if not rows:
        return 0

    _append_rows(path, rows)
    slot = store.first_step(cid)
    slot_id = int(slot["id"]) if slot else None
    for lead_id, rendered, lead in appended:
        log_id = store.log_queue(
            cid, lead_id,
            step_id=slot_id, variation_id=rendered.variation_id,
            subject=rendered.subject, body=rendered.body,
            raw_line="\t".join(str(lead.get(c, "")) for c in OUTPUT_COLUMNS),
        )
        _ = log_id
        store.set_lead_status(lead_id, "queued",
                              current_step=slot_id,
                              next_due_at=lead.get("_next_due"))
        lead.pop("_next_due", None)

    report.queued += len(rows)
    store.event("refill", f"{campaign['name']}: +{len(rows)} row(s) (buffer {have}->{have + len(rows)})",
                campaign_id=cid, data={"buffer_before": have, "appended": len(rows),
                                       "buffer_size": buffer_size})
    return len(rows)


# --------------------------------------------------------------------------
# tick
# --------------------------------------------------------------------------
def pool_cap_for(campaign: dict) -> dict | None:
    """
    The hard per-campaign daily cap implied by its proxy pool's capacity share.

    Only applies when the campaign is pinned to a pool with a real (non-zero)
    capacity; otherwise the campaign's own `daily_limit` is the only cap and this
    returns None. Share is proportional, so the sum across a pool can never exceed
    the pool's capacity, however many campaigns point at it.
    """
    slug = campaign.get("proxy_pool_slug")
    if not slug:
        return None
    pool = store.get_pool(slug)
    if not pool:
        return None
    cap = pools.pool_capacity(pool)
    if not cap.get("sends_per_day"):
        return None
    sharers = store.campaigns_for_pool_with_limit(slug)
    split = pools.split_capacity(pool, sharers)
    mine = next((s for s in split if s["campaign_id"] == int(campaign["id"])), None)
    if not mine:
        return None
    own = int((store.get_schedule(int(campaign["id"])).get("daily_limit") or 0))
    effective = mine["effective_cap"]
    if own:
        effective = min(own, effective)
    return {"slug": slug, "pool_label": pool.get("label") or slug,
            "pool_capacity_per_day": cap["sends_per_day"],
            "share_per_day": mine["effective_cap"], "effective_cap": effective,
            "own_daily_limit": own, "sharers": len(sharers)}


def _apply_pool_cap_to_prj(campaign: dict, cap: dict, seen: dict) -> None:
    """Write a matching `send limit` into the .prj so GSA paces to the share too."""
    slug, value = cap["slug"], int(cap["effective_cap"])
    if seen.get(slug) == value:
        return
    try:
        keys = {"scheduler::send limit on": True, "scheduler::send limit": value,
                "scheduler::send limit type": 0}
        project_io.apply_settings(keys, project_io._path(campaign.get("prj_path") or campaign["name"]))
        seen[slug] = value
    except (ConfigError, OSError):
        pass


def identity_blocked(campaign: dict) -> list[str]:
    """
    Required identity fields still unset, so a queue would send GSA's own random
    value. `tick` refuses to refill while this is non-empty (unless force).
    """
    cid = int(campaign["id"])
    return ident_mod.missing_required(store.identity_map(cid))


def copy_blocked(campaign: dict) -> list[str]:
    """Reason list for "no copy to send". Empty list == copy is present."""
    return [] if has_copy(int(campaign["id"])) else ["copy"]


def tick(*, campaign_id: int | None = None, force: bool = False,
         allow_unset: bool = False, ts: float | None = None, prime: bool = True) -> TickReport:
    ts = ts if ts is not None else time.time()
    report = TickReport(ts=ts)

    campaigns = ([store.get_campaign(campaign_id)] if campaign_id
                 else [c for c in store.list_campaigns() if c["status"] == "active"])
    campaigns = [c for c in campaigns if c]
    if not campaigns:
        store.state_set("last_tick", str(ts))
        return report

    prj_cap_seen: dict = {}
    for campaign in campaigns:
        cid = int(campaign["id"])
        schedule = store.get_schedule(cid)
        win = window_mod.window_from(campaign, schedule)

        # 0. hard proxy-pool share: a campaign may never queue past its slice of
        #    the pool's capacity, whatever its own daily_limit says.
        cap = pool_cap_for(campaign)
        budget = None

        # 1. reopen the buffer if the window is shut and force was asked for
        opened = window_mod.is_open(win, ts) or force
        sent_today = _sent_today(cid, win, ts)
        capped = bool(win.daily_limit) and sent_today >= win.daily_limit and not force
        if cap:
            # `allow` = rows still permitted today; the buffer may not exceed it,
            # so sent_today + queued_now can never pass the pool share.
            allow = max(0, cap["effective_cap"] - sent_today)
            budget = max(0, allow - store.queued_count(cid))
            if allow <= 0 and not force:
                capped = True

        # 2. hard identity block: an unset required field means GSA fills its
        #    own random value. Refuse to queue unless allow_unset was asked for
        #    (note: `force` does NOT bypass this — operator chose "always block").
        #    Copy block (no enabled variation with any text) is a sibling: a send
        #    with empty copy is worse than no send, and `force` never bypasses it.
        id_missing = identity_blocked(campaign) if not allow_unset else []
        cp_missing = copy_blocked(campaign)
        blocked = id_missing + cp_missing
        is_blocked = bool(blocked)

        entry: dict = {
            "campaign": campaign["name"], "id": cid, "open": opened, "capped": capped,
            "queued": 0, "reconciled": 0, "buffer": live_buffer_rows(campaign),
        }
        if is_blocked:
            entry["blocked"] = blocked
            entry["identity_blocked"] = bool(id_missing)
            entry["copy_blocked"] = bool(cp_missing)
        if cap:
            entry["pool_cap"] = {"slug": cap["slug"], "effective_cap": cap["effective_cap"],
                                 "share_per_day": cap["share_per_day"],
                                 "pool_capacity_per_day": cap["pool_capacity_per_day"],
                                 "sharers": cap["sharers"], "budget": budget}

        # 5. reconcile first, so freed slots are visible before refilling
        try:
            for res in feedback.reconcile(campaign):
                entry["reconciled"] += res.matched
                report.reconciled += res.matched
                store.event("reconcile", f"{campaign['name']}: {res.kind} +{res.matched}",
                            campaign_id=cid, data=res.to_dict())
        except Exception as exc:
            report.errors.append(f"{campaign['name']}: reconcile: {exc}")

        if is_blocked:
            report.skipped += 1
            reason = []
            if cp_missing:
                reason.append("no copy — add message text to a variation")
            if id_missing:
                reason.append("required form field unset: " + ", ".join(id_missing))
            entry["reason"] = "; ".join(reason)
            # Copy blanked mid-flight: an active campaign can only send empties
            # now, so the tick itself takes it off the air. (Identity gaps don't
            # auto-pause — they already block the queue, same as before.)
            if cp_missing and str(campaign.get("status")) == "active":
                # Same contract as a manual pause: status off, buffer cleared,
                # so the next Start re-queues the pending leads with fresh copy.
                store.set_campaign_status(cid, "paused")
                try:
                    reset_buffer(campaign)
                except Exception as exc:
                    report.errors.append(f"{campaign['name']}: auto-pause buffer reset: {exc}")
                store.event("auto_pause",
                            f"{campaign['name']}: auto-paused — copy emptied mid-flight",
                            campaign_id=cid, data={"reason": "no enabled variation with copy"})
                entry["auto_paused"] = True
            report.campaigns.append(entry)
            continue

        if not (opened and not capped):
            report.skipped += 1
            entry["reason"] = "window closed" if not opened else "daily cap reached"
            report.campaigns.append(entry)
            continue

        if lane_mode(campaign) == "browser":
            # Lane B: the browser pool. Detached worker processes do the sending
            # (they re-claim from the DB themselves), so the tick's job here is
            # to SUPERVISE them — spawn/replace workers to match the campaign's
            # desired count, honouring the same window/cap computed above.
            # `lane_workers_desired` == 0 means "run inline in the panel" (a
            # single-worker setup, handy on a dev box / small volume).
            if not (opened and not capped):
                entry["reason"] = "window closed" if not opened else "daily cap reached"
                report.campaigns.append(entry)
                continue
            try:
                lb = _lane_b_send(campaign, inline=(int(campaign.get("lane_workers_desired") or 0) <= 0))
                entry["lane_b"] = {k: lb.get(k) for k in
                                   ("attempted", "submitted", "ready", "failed",
                                    "captured", "desired", "live", "spawned")}
                report.native_sent += int(lb.get("submitted", 0))
                report.captured += int(lb.get("ready", 0))
                report.queued += int(lb.get("attempted", 0))
                if lb.get("error"):
                    report.errors.append(f"{campaign['name']}: {lb['error']}")
            except Exception as exc:
                report.errors.append(f"{campaign['name']}: lane_b: {exc}")
        elif engine_mode() == "clone":
            # native path: no WebContact.exe, no CSV buffer. The runner pulls
            # due leads straight from the DB and sends them, respecting the same
            # daily window + cap (room) computed above.
            sent_today_n = _sent_today(cid, win, ts)
            daily_room = max(0, int(win.daily_limit) - sent_today_n) if win.daily_limit else None
            if budget is not None:
                daily_room = budget if daily_room is None else min(daily_room, budget)
            if daily_room == 0 and not force:
                entry["native"] = {"skipped": "daily cap reached"}
            else:
                native = _native_send(campaign, batch=daily_room if daily_room else 50)
                entry["native"] = native
                report.native_sent += int(native.get("sent", 0))
                report.captured += int(native.get("captured", 0))
                report.queued += int(native.get("attempted", 0))
                if native.get("error"):
                    report.errors.append(f"{campaign['name']}: {native['error']}")
                if native.get("errors"):
                    report.errors.extend(f"{campaign['name']}: {e}" for e in native["errors"])
        else:
            # 3. prime, then refill (order matters)
            if prime:
                try:
                    entry["prime"] = prime_project(campaign, schedule)
                except Exception as exc:
                    report.errors.append(f"{campaign['name']}: prime: {exc}")

            try:
                entry["queued"] = refill(campaign, schedule, report, ts=ts, max_rows=budget)
            except Exception as exc:
                report.errors.append(f"{campaign['name']}: refill: {exc}")
            entry["buffer"] = live_buffer_rows(campaign)
            if cap:
                _apply_pool_cap_to_prj(campaign, cap, prj_cap_seen)
        report.campaigns.append(entry)

    store.state_set("last_tick", str(ts))
    store.event("tick", f"{len(report.campaigns)} campaign(s), +{report.queued} queued, "
                        f"{report.captured} captured, {report.reconciled} reconciled",
                data=report.to_dict())
    return report


def engine_mode() -> str:
    """Active submit engine: 'clone' (GSA V2 native) or 'exe' (WebContact.exe).

    Defaults to 'clone' — GSA V2 IS the product now; the .exe wrap is a spare
    fallback you can flip to from the panel. Env ``PANEL_ENGINE`` overrides the
    stored value (used by tests/CI so they don't need to poke the DB).
    """
    val = (os.environ.get("PANEL_ENGINE") or store.state_get("engine", "clone") or "clone").strip().lower()
    return val if val in ("exe", "clone") else "clone"


def lane_mode(campaign: dict) -> str:
    """Which submission LANE this campaign uses: 'http' (Lane A, default) or
    'browser' (Lane B, the Playwright pool). Per-campaign so both can run side by
    side; env ``PANEL_LANE`` forces one for tests."""
    env = (os.environ.get("PANEL_LANE") or "").strip().lower()
    if env in ("http", "browser"):
        return env
    val = str((campaign or {}).get("lane") or "http").strip().lower()
    return val if val in ("http", "browser") else "http"


def _lane_b_send(campaign: dict, *, inline: bool = False) -> dict:
    """Drive a browser-lane campaign: supervise its worker processes, or run one
    inline drain (when the campaign asks for 0 detached workers)."""
    from . import lane_b_runner as _lb
    cid = int(campaign["id"])
    desired = int(campaign.get("lane_workers_desired") or 0)
    if inline or desired <= 0:
        return _lb.run_inline(cid, batch=25, respect_window=True)
    return _lb.ensure(cid, workers=desired)


def sent_today_for(campaign: dict, win, ts: float) -> int:
    """Public alias so the V2 runner can read the same cap number."""
    return _sent_today(int(campaign["id"]), win, ts)


def _campaign_proxy(campaign: dict) -> str | None:
    """The campaign's first pool proxy, as an ``http://user:pass@host:port`` URL.

    The pool is the campaign's ``proxy_pool_slug``; its endpoints live in the
    pool file. Returns None when there is no pool (send direct), so a pool-less
    campaign is unaffected.
    """
    slug = campaign.get("proxy_pool_slug")
    if not slug:
        return None
    try:
        from gsa_wrap import proxies as _px
        pool = store.get_pool(str(slug))
        if not pool or not pool.get("file"):
            return None
        entries = _px.read_pool(pool["file"]).entries
        if not entries:
            return None
        return "http://" + entries[0].to_gsa()
    except Exception:
        return None


def _native_send(campaign: dict, *, batch: int = 50) -> dict:
    """Drive this campaign's due leads through the durable HTTP lane (Lane A).

    This used to call ``gsa_v2.runner.process_campaign`` directly with a single
    proxy (the pool's first IP) and the store's due leads — which bypassed the
    production machinery. It now routes through ``http_lane`` /
    ``http_runner`` so every tick gets the whole thing:

      * atomic claim + crash-safe ``reclaim_stale`` (no double-sends, resumable),
      * the A2 prescreen negative-cache (cached-dead hosts settled, not re-fetched),
      * the A1 byte ceiling + tokenless-first captcha (cost brakes),
      * per-domain / per-hour pacing,
      * full-pool rotation with poisoned-proxy banning (not a single IP).

    Default is ONE inline drain (the panel already runs tick off the event loop).
    Set ``lane_workers_desired > 0`` to fan out into that many detached worker
    processes instead — crash isolation and core fan-out, same as Lane B.
    """
    try:
        from . import http_runner as _hr
    except Exception as exc:
        return {"error": f"http_runner import failed: {exc}"}
    cid = int(campaign["id"])
    desired = int(campaign.get("lane_workers_desired") or 0)
    try:
        if desired > 0:
            rep = _hr.ensure(cid, workers=desired)
            rep.setdefault("sent", 0)
            rep.setdefault("attempted", 0)
            return rep
        return _hr.run_inline(cid, batch=batch, respect_window=True,
                              health_test=(os.environ.get("GSA_HEALTH_TEST", "1") == "1"))
    except Exception as exc:
        return {"error": str(exc)}


def _sent_today(campaign_id: int, win, ts: float) -> int:
    """Confirmed sends since the campaign's local midnight (cap accounting)."""
    local = win.local(ts)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = store.q(
        "SELECT COUNT(*) AS n FROM send_logs WHERE campaign_id=? AND result_code='success_confirmed' "
        "AND confirmed_at>=?", (campaign_id, midnight.timestamp()))
    return int(rows[0]["n"] if rows else 0)


def status(*, ts: float | None = None) -> dict:
    """What the panel's scheduler strip shows. Read-only."""
    ts = ts if ts is not None else time.time()
    camps = []
    for campaign in store.list_campaigns():
        cid = int(campaign["id"])
        schedule = store.get_schedule(cid)
        win = window_mod.window_from(campaign, schedule)
        counters = store.lead_counters(cid)
        camps.append({
            "id": cid,
            "campaign": campaign["name"],
            "status": campaign["status"],
            "tz": campaign["tz"],
            **window_mod.describe(win, ts, queued_now=store.queued_count(cid),
                                  sent_today=_sent_today(cid, win, ts)),
            "leads": counters,
        })
    return {
        "running": bool(store.state_get("loop_running", "")),
        "last_tick": float(store.state_get("last_tick", "0") or 0) or None,
        "interval_secs": int(store.state_get("loop_interval", "20") or 20),
        "campaigns": camps,
    }
