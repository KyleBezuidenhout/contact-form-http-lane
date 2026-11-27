"""Panel settings — the panel's OWN settings store (source of truth).

Historically the panel read/wrote its global settings from the GSA desktop app's
`config.ini` (%APPDATA%\\GSA_WebsiteContact\\config.ini). That file is not needed
by either lane to send — it was just a convenient place that happened to exist.
This module replaces it with a DB table so the panel is fully self-contained and
the desktop app is deletable.

Design:
  * Safe defaults for every known key (from the schema), so nothing is ever blank.
  * One-time import of an existing config.ini so behaviour does not change.
  * A few keys are AUTO: their effective value is DERIVED per lane from the
    resources that actually bind that lane (proxies for HTTP, CPU/RAM for the
    browser lane), with a per-campaign override. This is why one global number
    would be wrong: the two lanes have opposite bottlenecks.
  * Never crash on a bad stored value — fall back to the default.
"""
from __future__ import annotations

import contextlib
import os

from . import store
from .schema import SCHEMA

# --------------------------------------------------------------------------
# safe defaults
# --------------------------------------------------------------------------
# Every GSA-schema key defaults to its schema default. These few are overridden
# with a safer value than the schema carries (the schema mirrors the app, which
# is tuned for a desktop GUI, not a headless pipeline).
SAFE_OVERRIDES: dict[str, object] = {
    "misc::stop project on no proxy": True,
    "misc::global send dupecheck": True,
}

# Panel-only runtime knobs (our own namespace; no GSA equivalent).
PANEL_DEFAULTS: dict[str, object] = {
    "panel::http_threads": "auto",       # parallel sends per HTTP worker
    "panel::browser_contexts": "auto",   # browser contexts per browser worker
    "panel::browser_workers": "auto",    # detached browser workers
    "panel::page_timeout_secs": 120,     # per-page hard timeout
    "panel::max_retries": 3,             # attempts before a lead is parked failed
    "panel::ban_timeout_min": 10,        # proxy cooldown after a ban
    "panel::solve_captcha": True,
    "panel::lane_b_low_success_rate": 0.15,       # browser auto-brake threshold (see metrics)
    "panel::lane_b_low_success_min_attempts": 20, # min tries before judging the rate
    "panel::mirror_prj": False,          # also write the legacy .prj (exe engine)
    # Manual safety ceilings: 0 = use the built-in default. Set these once to the
    # TRUE capacity of a shared/throttled host (auto can't see noisy neighbours).
    "panel::max_http_threads": 0,
    "panel::max_browser_contexts": 0,
    "panel::max_browser_workers": 0,
}

# App keys the runner reads that are NOT in the schema (so they were only ever in
# config.ini). Registering them here makes them settable + readable from the DB.
EXTRA_APP_DEFAULTS: dict[str, object] = {
    "Google::ban timeout": 10,
    "misc::ban timeout": 10,
}

AUTO = "auto"
_AUTO_REFS = {"panel::http_threads", "panel::browser_contexts", "panel::browser_workers"}

# bounds (mirror the schema clamps so auto can never exceed a proven ceiling)
_MAX_THREADS = 200
_MAX_CONTEXTS = 8
_MAX_WORKERS = 8


def _all_defaults() -> dict[str, object]:
    d: dict[str, object] = {ref: f.default for ref, f in SCHEMA.items()}
    d.update(EXTRA_APP_DEFAULTS)
    d.update(SAFE_OVERRIDES)
    d.update(PANEL_DEFAULTS)
    return d


DEFAULTS: dict[str, object] = _all_defaults()


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------
def _raw(key: str) -> str | None:
    try:
        r = store.one("SELECT value FROM panel_settings WHERE key=?", (key,))
    except Exception:
        return None
    return None if r is None else str(r["value"])


def get_raw(key: str) -> str | None:
    return _raw(key)


def _coerce(key: str, raw: object) -> object:
    default = DEFAULTS.get(key)
    if isinstance(default, bool):
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(default, int):
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return default
    return raw


def get(key: str, default: object | None = None) -> object:
    """Effective value for a key: stored → schema/default → caller default."""
    if key in DEFAULTS:
        raw = _raw(key)
        return _coerce(key, raw) if raw is not None else DEFAULTS[key]
    if default is not None:
        return default
    raw = _raw(key)
    return raw


def set_many(updates: dict[str, object]) -> dict:
    """Write {key: value}. Idempotent. Returns {changed, verified, bounced}.

    The panel DB is the source of truth. As a best-effort courtesy we ALSO mirror
    GSA-schema keys into config.ini when one resolves, so a legacy exe-engine
    fallback (or any other reader of that file) stays in step. A mirror failure
    never fails the write.
    """
    changed, bounced = [], []
    ini_updates: dict[str, object] = {}
    for key, value in updates.items():
        if "::" in key:
            section, k = key.split("::", 1)
            known = f"{section}::{k}" in SCHEMA or key in PANEL_DEFAULTS or key in EXTRA_APP_DEFAULTS
        else:
            known = key in PANEL_DEFAULTS or key in EXTRA_APP_DEFAULTS
        if not known:
            bounced.append(key)
            continue
        cur = _raw(key)
        new = _render(key, value)
        if cur == new:
            continue
        with store.tx() as c:
            c.execute(
                "INSERT INTO panel_settings(key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, new, store.now()),
            )
        if key in SCHEMA:
            ini_updates[key] = value
        changed.append(key)
    if ini_updates:
        with contextlib.suppress(Exception):
            from . import config_io
            config_io.apply(ini_updates)
    return {"changed": changed, "verified": True, "bounced": bounced,
            "backup_path": None, "added": [], "updated": []}


def _render(key: str, value: object) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def all_values() -> dict[str, dict[str, object]]:
    """{section: {key: value}} merged with stored overrides — the /settings shape."""
    out: dict[str, dict[str, object]] = {}
    for ref in DEFAULTS:
        if "::" not in ref:
            continue
        section, key = ref.split("::", 1)
        out.setdefault(section, {})[key] = get(ref)
    return out


def plan(updates: dict[str, object]) -> list[dict]:
    """Diff {key: value} against current — for the UI's preview.

    `old`/`new` are the raw stored string forms, matching the legacy plan shape.
    """
    out = []
    for key, value in updates.items():
        cur = get(key, None)
        cur_s = "" if cur is None else _render(key, cur)
        new_s = _render(key, value)
        if cur_s == new_s:
            continue
        out.append({"section": key.split("::", 1)[0] if "::" in key else "panel",
                    "key": key.split("::", 1)[1] if "::" in key else key,
                    "ref": key, "old": cur_s, "new": new_s})
    return out


# --------------------------------------------------------------------------
# one-time import from the legacy config.ini (so nothing changes on upgrade)
# --------------------------------------------------------------------------
def import_config_ini_once() -> int:
    """Copy any existing config.ini values into the DB the first time only."""
    if _raw("panel::_imported_ini"):
        return 0
    n = 0
    try:
        from . import config_io
        typed = config_io.read_typed()
        for section, keys in typed.items():
            for k, v in keys.items():
                ref = f"{section}::{k}"
                if ref in DEFAULTS and _raw(ref) is None:
                    with store.tx() as c:
                        c.execute("INSERT OR IGNORE INTO panel_settings(key,value,updated_at) "
                                  "VALUES (?,?,?)", (ref, _render(ref, v), store.now()))
                    n += 1
    except Exception:
        pass
    with store.tx() as c:
        c.execute("INSERT OR REPLACE INTO panel_settings(key,value,updated_at) VALUES (?,?,?)",
                  ("panel::_imported_ini", "1", store.now()))
    return n


# --------------------------------------------------------------------------
# resource probes + AUTO derivation
#
# These ask the CURRENT HOST what it has, so auto-derivation follows the machine
# when the deployment moves. Probes fail safe (conservative guess) and never
# raise. Container/cgroup limits are respected so a small container on a big host
# does not over-subscribe.
# --------------------------------------------------------------------------
def _clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(v)))


def _cgroup_limit(path_file: str) -> float | None:
    """Read a cgroup v2/v1 limit file -> value, or None if unset/'max'."""
    try:
        with open(path_file) as fh:
            raw = fh.read().strip()
    except Exception:
        return None
    if raw in ("", "max"):
        return None
    try:
        v = int(raw)
    except ValueError:
        return None
    return None if v <= 0 or v >= (1 << 60) else float(v)


def _effective_cpu() -> int:
    """CPUs available to THIS process, honouring cgroup/affinity limits.

    A container's `cpu.max`/`cpu.quota` beats os.cpu_count(), which reports the
    host. Falls back to affinity, then cpu_count().
    """
    # cgroup v2: "<quota> <period>" or "max <period>"
    try:
        with open("/sys/fs/cgroup/cpu.max") as fh:
            parts = fh.read().split()
        if len(parts) == 2 and parts[0] != "max":
            period = float(parts[1])
            if period > 0:
                return max(1, int(float(parts[0]) / period))
    except Exception:
        pass
    # cgroup v1: quota / period
    quota = _cgroup_limit("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
    period = _cgroup_limit("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
    if quota is not None and period:
        return max(1, int(quota / period))
    # affinity (Linux) / cpu_count
    try:
        n = len(os.sched_getaffinity(0))       # type: ignore[attr-defined]
        if n:
            return n
    except Exception:
        pass
    return os.cpu_count() or 4


def _cgroup_ram_gb() -> float | None:
    """Memory limit from cgroup v2/v1, in GB, or None when unset."""
    v = _cgroup_limit("/sys/fs/cgroup/memory.max")          # v2
    if v is None:
        v = _cgroup_limit("/sys/fs/cgroup/memory/memory.limit_in_bytes")  # v1
    return (v / 1e9) if v is not None else None


def _total_ram_gb() -> float:
    """Total RAM in GB from the most authoritative source available."""
    try:
        import psutil
        return psutil.virtual_memory().total / 1e9
    except Exception:
        pass
    cg = _cgroup_ram_gb()
    if cg is not None:
        return cg
    if os.name == "nt":
        try:
            import ctypes

            class _MEMSTATUS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong),
                            ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            st = _MEMSTATUS()
            st.dwLength = ctypes.sizeof(_MEMSTATUS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))  # type: ignore[attr-defined]
            return st.ullTotalPhys / 1e9
        except Exception:
            pass
    try:  # Linux
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemTotal"):
                    return int(line.split()[1]) / 1e6
    except Exception:
        pass
    if sys_platform() == "darwin":
        try:
            import subprocess
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True,
                                 text=True, timeout=2).stdout.strip()
            return int(out) / 1e9
        except Exception:
            pass
    return 8.0


def _avail_ram_gb() -> float:
    """RAM currently AVAILABLE (falls back to total), so a busy box under-commits."""
    try:
        import psutil
        return psutil.virtual_memory().available / 1e9
    except Exception:
        pass
    cg = _cgroup_ram_gb()
    if cg is not None:
        return cg
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable"):
                    return int(line.split()[1]) / 1e6
    except Exception:
        pass
    return _total_ram_gb()


def sys_platform() -> str:
    import sys
    return sys.platform


def _cpu() -> int:
    """Back-compat alias used by tests."""
    return _effective_cpu()


def _ram_gb() -> float:
    """Back-compat alias: available RAM (what auto should respect)."""
    return _avail_ram_gb()


def host_profile() -> dict:
    """A small, honest picture of what this host can actually do. For the UI."""
    cpu = _effective_cpu()
    total, avail = _total_ram_gb(), _avail_ram_gb()
    in_container = _cgroup_ram_gb() is not None or os.path.exists("/.dockerenv")
    return {
        "platform": sys_platform(),
        "cpus": cpu,
        "ram_total_gb": round(total, 1),
        "ram_available_gb": round(avail, 1),
        "container": bool(in_container),
        "derived": {
            "http_threads": auto_http_threads(),
            "browser_contexts": auto_browser_contexts(),
            "browser_workers": auto_browser_workers(),
        },
    }


def _ceiling(ref: str, default: int) -> int:
    """A manual safety ceiling, or the built-in default when unset ('0')."""
    try:
        v = int(get(ref))
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


def auto_http_threads(proxies_live: int | None = None) -> int:
    """Parallel sends for the HTTP lane. Bounded by proxies first, then CPU.

    IO-bound work: with enough proxies you can hold more threads than cores, but
    past ~8/CPU you just thrash. One proxy is needed per live thread or you get
    banned, so the proxy count is the hard ceiling.
    """
    cpu = _effective_cpu()
    cap = _ceiling("panel::max_http_threads", _MAX_THREADS)
    cpu_ceiling = _clamp(cpu * 8, 2, cap)
    if proxies_live and proxies_live > 0:
        return _clamp(min(proxies_live, cpu_ceiling), 1, cap)
    return _clamp(cpu * 2, 2, cap)


def auto_browser_contexts() -> int:
    """Browser contexts per worker. Bounded by AVAILABLE RAM and CPU.

    Each Chromium context costs ~300-500 MB plus core time, so RAM/CPU are the
    real ceilings. AVAILABLE (not total) RAM is used with a ~0.75 GB/context
    budget so a busy host under-commits instead of swapping.
    """
    cpu, ram = _effective_cpu(), _avail_ram_gb()
    cap = _ceiling("panel::max_browser_contexts", _MAX_CONTEXTS)
    by_cpu = _clamp(cpu // 2, 2, cap)
    by_ram = _clamp(int(ram / 0.75), 1, cap)
    return _clamp(min(by_cpu, by_ram), 1, cap)


def auto_browser_workers() -> int:
    """Detached browser workers. Small: each worker is its own process."""
    return _clamp(_effective_cpu() // 4, 1, _ceiling("panel::max_browser_workers", _MAX_WORKERS))


def lane_params(lane: str, *, campaign: dict | None = None,
                proxies_live: int | None = None) -> dict:
    """Concrete, clamped runtime params for a lane. AUTO keys are derived here.

    A per-campaign override (campaign['concurrency']) wins over AUTO. Nothing
    here reads the legacy app.
    """
    lane = (lane or "http").strip().lower()
    override = None
    if campaign:
        try:
            override = int(campaign.get("concurrency") or 0) or None
        except (TypeError, ValueError):
            override = None

    if lane == "browser":
        ctx_raw = get("panel::browser_contexts")
        cap = _ceiling("panel::max_browser_contexts", _MAX_CONTEXTS)
        if override:
            contexts = _clamp(override, 1, _MAX_CONTEXTS)      # explicit pin: schema max
        elif ctx_raw == AUTO:
            contexts = auto_browser_contexts()
        else:
            contexts = _clamp(int(ctx_raw), 1, _MAX_CONTEXTS)
        wrk_raw = get("panel::browser_workers")
        workers = auto_browser_workers() if wrk_raw == AUTO else _clamp(int(wrk_raw), 1, _MAX_WORKERS)
        return {
            "lane": "browser",
            "contexts": _clamp(contexts, 1, _MAX_CONTEXTS),
            "workers": workers,
            "timeout": _clamp(int(get("panel::page_timeout_secs")), 5, 3600),
            "retries": _clamp(int(get("panel::max_retries")), 1, 10),
            "solve_captcha": bool(get("panel::solve_captcha")),
            "derived": override is None and ctx_raw == AUTO,
            "ceiling": cap,
        }

    thr_raw = get("panel::http_threads")
    cap = _ceiling("panel::max_http_threads", _MAX_THREADS)
    if override:
        threads = _clamp(override, 1, _MAX_THREADS)            # explicit pin: schema max
    elif thr_raw == AUTO:
        threads = auto_http_threads(proxies_live)
    else:
        threads = _clamp(int(thr_raw), 1, _MAX_THREADS)
    return {
        "lane": "http",
        "threads": _clamp(threads, 1, _MAX_THREADS),
        "timeout": _clamp(int(get("panel::page_timeout_secs")), 5, 3600),
        "retries": _clamp(int(get("panel::max_retries")), 1, 10),
        "ban_timeout_min": _clamp(int(get("panel::ban_timeout_min")), 1, 1440),
        "stop_on_no_proxy": bool(get("misc::stop project on no proxy")),
        "derived": override is None and thr_raw == AUTO,
        "ceiling": cap,
    }
