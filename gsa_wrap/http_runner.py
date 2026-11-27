"""Lane A (HTTP) runner — supervision for HTTP-lane workers (spawn / keep / stop).

Mirror of :mod:`gsa_wrap.lane_b_runner` for the *curl_cffi* lane. The panel calls
this from ``scheduler.tick``:

* ``ensure(campaign_id, workers=…)`` — make exactly N workers run for a campaign,
  spawning more when asked and replacing any that died. Idempotent and cheap, so
  the drip loop can call it every tick.
* ``stop(campaign_id)`` — drop a stop-file so every worker drains then exits.
* ``status(campaign_id)`` — how many are actually alive (from the pid registry).

Windows reality: the panel is launched under a Scheduled Task with no console, so
a spawned child must survive on its own — workers are started with
``CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS`` and record
their pid in a small registry file. A worker that dies is simply respawned; the
durable queue means a half-finished lead is reclaimed, never lost.

There is also an **inline** path (:func:`run_inline`) for the single-worker case
(the default) and for tests — it runs one durable drain cycle in the caller.
HTTP is lighter than the browser lane, so a *single* inline worker is a perfectly
good default: the panel already runs ``tick`` off the event loop via
``asyncio.to_thread``. Spawn detached workers only when you want crash isolation
or to fan out across cores.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

from . import http_lane as q
from . import store
from .http_worker import _stop_path

# Windows spawn flags (harmless/ignored on POSIX).
_DETACHED = 0x00000008        # DETACHED_PROCESS
_NEW_GROUP = 0x00000200       # CREATE_NEW_PROCESS_GROUP
_NO_WINDOW = 0x08000000       # CREATE_NO_WINDOW


def _default_threads(campaign: dict | None = None) -> int:
    """Concurrent sends per worker.

    Priority: GSA_MAX_THREADS env > per-campaign override > panel setting
    (auto-derived from live proxies/CPU when set to 'auto'). See
    gsa_wrap.settings.lane_params.
    """
    v = os.environ.get("GSA_MAX_THREADS")
    if v:
        try:
            return max(1, int(v))
        except ValueError:
            pass
    try:
        from gsa_wrap import settings as _settings
        proxies_live = None
        if campaign:
            slug = campaign.get("proxy_pool_slug")
            if slug:
                pool = store.get_pool(str(slug))
                if pool:
                    proxies_live = int(pool.get("live") or 0) or None
        return int(_settings.lane_params("http", campaign=campaign,
                                         proxies_live=proxies_live)["threads"])
    except Exception:
        return 10


# ---------------------------------------------------------------------------
# pid registry — {campaign_id: {pids: [...]}} on disk (separate from Lane B's).
# ---------------------------------------------------------------------------
def _registry_path() -> str:
    return os.path.join(str(store.data_dir()), "http_workers.json")


def _read_registry() -> dict:
    try:
        with open(_registry_path(), "r", encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def _write_registry(data: dict) -> None:
    tmp = _registry_path() + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, _registry_path())
    except Exception:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            PROCESS_QUERY_LIMITED = 0x1000
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED, False, pid)
            if not h:
                return False
            code = ctypes.c_ulong(0)
            ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(h)
            return bool(ok) and code.value == 259     # STILL_ACTIVE
        try:
            waiter, _ = os.waitpid(pid, os.WNOHANG)
            if waiter == pid:
                return False                          # reaped a zombie
        except (ChildProcessError, OSError):
            pass
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _live_pids(campaign_id: int) -> list[int]:
    reg = _read_registry()
    pids = (reg.get(str(campaign_id)) or {}).get("pids") or []
    live = [int(p) for p in pids if _pid_alive(int(p))]
    if live != [int(p) for p in pids]:
        reg.setdefault(str(campaign_id), {})["pids"] = live
        _write_registry(reg)
    return live


def _track(campaign_id: int, pid: int) -> None:
    reg = _read_registry()
    slot = reg.setdefault(str(campaign_id), {"pids": []})
    slot.setdefault("pids", [])
    if pid not in slot["pids"]:
        slot["pids"].append(pid)
        slot.setdefault("started", {})[str(pid)] = time.time()
    _write_registry(reg)


# ---------------------------------------------------------------------------
# spawn / ensure / stop
# ---------------------------------------------------------------------------
def _worker_argv(campaign_id: int, *, threads: int, arm: str | None) -> list[str]:
    argv = [sys.executable, "-m", "gsa_wrap.http_worker",
            "--campaign", str(campaign_id), "--threads", str(threads)]
    if arm:
        argv += ["--arm", str(arm)]
    return argv


def _spawn(campaign_id: int, *, threads: int, arm: str | None = None,
           log_dir: str | None = None) -> int:
    """Start ONE detached worker; return its pid. Stdout/err go to a per-campaign
    log so a crash is inspectable (the panel has no console to inherit)."""
    log_dir = log_dir or str(store.data_dir())
    try:
        os.makedirs(log_dir, exist_ok=True)
    except Exception:
        pass
    log_path = os.path.join(log_dir, f"http_worker_{campaign_id}.log")
    argv = _worker_argv(campaign_id, threads=threads, arm=arm)

    env = dict(os.environ)
    env.setdefault("PYTHONPATH", str(store.REPO_ROOT))
    env["PYTHONUNBUFFERED"] = "1"

    creationflags = _DETACHED | _NEW_GROUP | _NO_WINDOW if os.name == "nt" else 0

    with open(log_path, "ab") as log:
        log.write(f"\n=== spawn {time.strftime('%Y-%m-%d %H:%M:%S')} {argv} ===\n".encode())
        log.flush()
        proc = subprocess.Popen(
            argv, cwd=str(store.REPO_ROOT), env=env,
            stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            creationflags=creationflags, close_fds=True,
        )
    _track(campaign_id, proc.pid)
    try:
        store.event("http_worker_spawn", f"pid={proc.pid} threads={threads}",
                    campaign_id=campaign_id)
    except Exception:
        pass
    return proc.pid


def ensure(campaign_id: int, *, workers: int, threads: int | None = None,
           arm: str | None = None, force_restart: bool = False) -> dict:
    """Make exactly `workers` live workers run for this campaign. Spawns the
    shortfall; if `workers` == 0 it calls :func:`stop`. Returns a small report."""
    if workers <= 0:
        return stop(campaign_id)

    threads = int(threads or _default_threads(store.get_campaign(campaign_id)))

    stop_file = _stop_path(campaign_id)
    if os.path.exists(stop_file) and not _live_pids(campaign_id):
        try:
            os.unlink(stop_file)
        except OSError:
            pass

    if force_restart:
        stop(campaign_id, wait_secs=10.0)

    live = _live_pids(campaign_id)
    shortfall = workers - len(live)
    spawned: list[int] = []
    for _ in range(max(0, shortfall)):
        try:
            pid = _spawn(campaign_id, threads=threads, arm=arm)
            _track(campaign_id, pid)
            spawned.append(pid)
        except Exception as exc:
            try:
                store.event("http_worker_spawn_error", str(exc)[:200], campaign_id=campaign_id)
            except Exception:
                pass
            break
    store.update_campaign(campaign_id, lane_workers=len(_live_pids(campaign_id)))
    return {"campaign_id": campaign_id, "desired": workers, "threads": threads,
            "live_before": len(live), "spawned": spawned,
            "live": len(_live_pids(campaign_id))}


def stop(campaign_id: int, *, wait_secs: float = 20.0, force: bool = True) -> dict:
    """Ask every worker to drain-and-exit (stop-file), then clear the registry.

    Workers see the shared flag and exit at their next loop top. Any that are
    still alive after the grace period are force-killed (force=True) — the queue
    reclaims their rows."""
    stop_file = _stop_path(campaign_id)
    try:
        with open(stop_file, "w", encoding="utf-8") as fh:
            fh.write(str(time.time()))
    except Exception:
        pass
    deadline = time.time() + max(0.0, wait_secs)
    while time.time() < deadline and _live_pids(campaign_id):
        time.sleep(0.5)
    left = _live_pids(campaign_id)
    if left and force:
        for pid in left:
            _kill(pid)
        t2 = time.time() + 5.0
        while time.time() < t2 and _live_pids(campaign_id):
            time.sleep(0.3)
        left = _live_pids(campaign_id)
    if not left:
        try:
            os.unlink(stop_file)
        except OSError:
            pass
        reg = _read_registry()
        reg.pop(str(campaign_id), None)
        _write_registry(reg)
    store.update_campaign(campaign_id, lane_workers=0)
    try:
        store.event("http_worker_stop", f"remaining={left}", campaign_id=campaign_id)
    except Exception:
        pass
    return {"campaign_id": campaign_id, "stopped": True, "remaining": left}


def _kill(pid: int) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, check=False)
        else:
            os.kill(pid, signal.SIGTERM)
    except Exception:
        pass


def reap(campaign_id: int) -> int:
    return len(_live_pids(campaign_id))


def status(campaign_id: int) -> dict:
    camp = store.get_campaign(campaign_id) or {}
    live = _live_pids(campaign_id)
    return {"campaign_id": campaign_id,
            "lane": camp.get("lane", "http"),
            "desired": int(camp.get("lane_workers_desired") or 0),
            "threads": _default_threads(),
            "live": len(live), "pids": live,
            "log": os.path.join(str(store.data_dir()), f"http_worker_{campaign_id}.log")}


# ---------------------------------------------------------------------------
# inline path — one durable drain in the calling process (the default)
# ---------------------------------------------------------------------------
def run_inline(campaign_id: int, *, batch: int = 25, threads: int | None = None,
               arm: str | None = None, per_domain: int | None = None,
               per_hour: int | None = None, spacing: float | None = None,
               solve_captcha: bool = True, prescreen: bool = True,
               reclaim_first: bool = True, respect_window: bool = True,
               health_test: bool = False) -> dict:
    """Run one HTTP-lane drain cycle in THIS process. Used by scheduler.tick when
    the campaign runs a single worker, and by tests. Egress = the campaign's
    pinned pool (resolved inside ``drain`` when ``arm`` is None)."""
    return q.drain(campaign_id, limit=batch, submit=True, solve_captcha=solve_captcha,
                   arm=arm, per_domain=per_domain, threads=threads, prescreen=prescreen,
                   reclaim_first=reclaim_first, respect_window=respect_window,
                   per_hour=per_hour, spacing_secs=spacing, health_test=health_test)


def main(argv=None) -> int:
    """Tiny control CLI so operators can drive the supervisor by hand."""
    import argparse
    ap = argparse.ArgumentParser(description="Lane A worker supervisor")
    ap.add_argument("cmd", choices=["ensure", "stop", "status", "reap", "inline"])
    ap.add_argument("--campaign", required=True)
    ap.add_argument("--workers", type=int, default=0)
    ap.add_argument("--threads", type=int, default=None)
    ap.add_argument("--batch", type=int, default=25)
    ap.add_argument("--arm", default=None)
    args = ap.parse_args(argv)

    store.migrate()
    camp = store.get_campaign(args.campaign)
    if not camp:
        raise SystemExit(f"campaign not found: {args.campaign!r}")
    cid = int(camp["id"])

    if args.cmd == "ensure":
        print(json.dumps(ensure(cid, workers=args.workers, threads=args.threads,
                                arm=args.arm), default=str))
    elif args.cmd == "stop":
        print(json.dumps(stop(cid), default=str))
    elif args.cmd == "status":
        print(json.dumps(status(cid), default=str))
    elif args.cmd == "reap":
        print(json.dumps({"live": reap(cid)}, default=str))
    elif args.cmd == "inline":
        print(json.dumps(run_inline(cid, batch=args.batch, threads=args.threads,
                                    arm=args.arm), default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
