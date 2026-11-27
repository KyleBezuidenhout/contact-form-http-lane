"""Lane A (HTTP) worker process — one detached broker that drains the HTTP lane.

Mirror of :mod:`gsa_wrap.lane_b_worker` for the *curl_cffi* lane. The panel's
HTTP runner spawns one of these per worker so the lane scales across cores and a
crash takes down only one worker. Windows-safe: spawned with no-console flags,
it is a plain sleep→drain loop that exits cleanly on a stop-file.

Why a separate process (and not the panel's own thread)? Same reason as Lane B:
the panel is one event loop; a heavy concurrent send tick must not block the UI,
and N processes put N cores to work instead of one. The durable queue
(:mod:`gsa_wrap.http_lane`) makes this safe — ``claim_batch`` marks rows
``in_flight`` under a transaction, so N workers never double-claim, and a crash
is healed by ``reclaim_stale`` on the next drain.

Cost brakes ride in the drain call (all opt-in and already built): A1 byte
ceiling, A2 prescreen negative-cache, tokenless-first captcha, per-domain pacing,
global per-hour cap, poisoned-proxy rotation via the campaign's pool.

CLI (normally invoked by ``gsa_wrap.http_runner``, but runnable by hand):

    python -m gsa_wrap.http_worker --campaign NAME --threads 8
"""

from __future__ import annotations

import argparse
import os
import signal
import time

from . import http_lane as q
from . import store

_SVC = "http"


def _stop_path(campaign_id: int) -> str:
    """A file the runner/panel touches to ask the workers to drain-and-exit.

    A file (not a DB flag) so it is visible across processes instantly and
    survives a wedged DB; the worker unlinks it on exit."""
    d = str(store.data_dir())
    return os.path.join(d, f"http_stop_{campaign_id}.flag")


def _poll_once(campaign_id: int, *, batch: int, arm: str | None, threads: int | None,
               per_domain: int | None, per_hour: int | None, spacing: float | None,
               solve_captcha: bool, prescreen: bool, health_test: bool) -> dict:
    """One claim→prescreen→run→writeback cycle. Never raises; returns the summary.

    Egress = the campaign's pinned pool (resolved inside ``drain`` when ``arm`` is
    None), so the whole pool rotates and a dead proxy is banned mid-flight."""
    try:
        return q.drain(
            campaign_id, limit=batch, submit=True, solve_captcha=solve_captcha,
            arm=arm, per_domain=per_domain, threads=threads, prescreen=prescreen,
            reclaim_first=True, respect_window=True, per_hour=per_hour,
            spacing_secs=spacing, health_test=health_test,
        )
    except Exception as exc:                        # a busy/locked DB must not kill us
        try:
            store.event("http_worker_error", str(exc)[:200], campaign_id=campaign_id)
        except Exception:
            pass
        return {"error": str(exc), "attempted": 0, "sent": 0, "failed": 0}


def run_worker(campaign_id: int, *, batch: int = 25, poll_secs: float = 8.0,
               max_cycles: int | None = None, arm: str | None = None,
               threads: int | None = None, per_domain: int | None = None,
               per_hour: int | None = None, spacing: float | None = None,
               solve_captcha: bool = True, prescreen: bool = True,
               health_test: bool = True) -> int:
    """The poll loop. Returns an exit code (0 = clean)."""
    stop = _stop_path(campaign_id)
    try:
        os.unlink(stop)
    except OSError:
        pass

    # A worker must claim at least as many leads as it has threads, or the
    # thread pool starves: with the old batch=25 default and 96 threads, ~70
    # threads sat idle every cycle and throughput scaled with batch, not threads.
    eff_batch = batch
    if threads and int(threads) > eff_batch:
        eff_batch = int(threads)

    _say(f"[lane_a] worker up campaign={campaign_id} threads={threads or 'auto'} "
         f"batch={eff_batch} pid={os.getpid()}")
    cycles = 0
    work_done = 0
    while True:
        if os.path.exists(stop):
            _say(f"[lane_a] stop-file seen; drained {work_done}; exiting")
            try:
                os.unlink(stop)
            except OSError:
                pass
            return 0
        summ = _poll_once(campaign_id, batch=eff_batch, arm=arm, threads=threads,
                          per_domain=per_domain, per_hour=per_hour, spacing=spacing,
                          solve_captcha=solve_captcha, prescreen=prescreen,
                          health_test=health_test)
        n = int(summ.get("attempted") or 0)
        work_done += n
        cycles += 1
        if n:
            _say(f"[lane_a] +{n} attempted, {summ.get('sent', 0)} sent "
                 f"(claimed={summ.get('claimed', 0)}, reason={summ.get('reason', '-')})")
        if max_cycles is not None and cycles >= max_cycles:
            return 0
        # nothing due → sleep the full poll; busy → short breather so siblings get a turn
        time.sleep(poll_secs if n == 0 else min(1.0, poll_secs))


def _say(msg: str) -> None:
    try:
        print(msg, flush=True)
    except Exception:
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Lane A worker (drains the HTTP lane)")
    ap.add_argument("--campaign", required=True, help="campaign name or id")
    ap.add_argument("--batch", type=int, default=25, help="leads per drain cycle")
    ap.add_argument("--poll-secs", type=float, default=8.0)
    ap.add_argument("--cycles", type=int, default=None, help="exit after N cycles (test)")
    ap.add_argument("--arm", default=None, help="proxy arm when no pool is pinned")
    ap.add_argument("--threads", type=int, default=None, help="concurrent sends in THIS worker")
    ap.add_argument("--per-domain", type=int, default=None)
    ap.add_argument("--per-hour", type=int, default=None)
    ap.add_argument("--spacing", type=float, default=None)
    ap.add_argument("--no-prescreen", dest="prescreen", action="store_false")
    ap.add_argument("--no-solve-captcha", dest="solve_captcha", action="store_false")
    args = ap.parse_args(argv)

    store.migrate()
    camp = store.get_campaign(args.campaign)
    if not camp:
        raise SystemExit(f"campaign not found: {args.campaign!r}")
    cid = int(camp["id"])

    try:
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
    except Exception:
        pass
    try:
        return run_worker(cid, batch=args.batch, poll_secs=args.poll_secs,
                          max_cycles=args.cycles, arm=args.arm, threads=args.threads,
                          per_domain=args.per_domain, per_hour=args.per_hour,
                          spacing=args.spacing, solve_captcha=args.solve_captcha,
                          prescreen=args.prescreen)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
