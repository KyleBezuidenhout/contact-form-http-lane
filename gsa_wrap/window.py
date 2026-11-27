"""
Timezone-aware send-window math.

GSA's own `[scheduler]` has no timezone and no per-day windows — only `sender
workday/weekend/start/stop`, resolved in the PC's local clock. This module does
the real work and translates the result into those four keys, so the panel owns
the schedule and GSA stays a dumb executor.

Everything here is pure: give it a schedule dict, a tz name and an instant, get a
verdict back. That makes DST testable without a Windows box (the ambiguous hour of
a fall-back transition genuinely happens twice; `fold` is respected).

The panel window is kept **inside** the GSA window, so if the two ever drift GSA
simply drains the buffer and the panel stops refilling — a safe failure.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

# GSA's own keys are the union of these two groups; it cannot express per-day.
WORKDAY_KEYS = ("mon", "tue", "wed", "thu", "fri")
WEEKEND_KEYS = ("sat", "sun")


@dataclass
class Window:
    """A parsed, tz-aware schedule. All instants are tz-aware datetimes."""

    tz: str
    days: tuple[bool, ...]          # Mon..Sun
    start: _dt.time                 # local wall clock
    end: _dt.time                   # local wall clock; may be <= start (overnight)
    daily_limit: int = 0            # 0 = unlimited
    min_gap_secs: int = 0
    starts_on: _dt.date | None = None
    ends_on: _dt.date | None = None

    @property
    def overnight(self) -> bool:
        return self.end <= self.start

    def zone(self) -> _dt.tzinfo:
        try:
            return ZoneInfo(self.tz or "UTC")
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            return _dt.timezone.utc

    def local(self, ts: float) -> _dt.datetime:
        return _dt.datetime.fromtimestamp(ts, self.zone())

    def day_enabled(self, d: _dt.date) -> bool:
        return bool(self.days[d.weekday()])

    def in_date_range(self, d: _dt.date) -> bool:
        if self.starts_on and d < self.starts_on:
            return False
        if self.ends_on and d > self.ends_on:
            return False
        return True


def _parse_time(value: str | _dt.time | None, default: _dt.time) -> _dt.time:
    if isinstance(value, _dt.time):
        return value
    if not value:
        return default
    txt = str(value).strip()
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return _dt.datetime.strptime(txt, fmt).time()
        except ValueError:
            continue
    return default


def _parse_date(value: str | _dt.date | None) -> _dt.date | None:
    if isinstance(value, _dt.date):
        return value
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d %b %Y"):
        try:
            return _dt.datetime.strptime(str(value).strip(), fmt).date()
        except ValueError:
            continue
    return None


def window_from(campaign: dict, schedule: dict) -> Window:
    return Window(
        tz=str(campaign.get("tz") or "UTC"),
        days=tuple(bool(schedule.get(k)) for k in DAY_KEYS),
        start=_parse_time(schedule.get("window_start"), _dt.time(8, 30)),
        end=_parse_time(schedule.get("window_end"), _dt.time(16, 30)),
        daily_limit=int(schedule.get("daily_limit") or 0),
        min_gap_secs=int(schedule.get("min_gap_secs") or 0),
        starts_on=_parse_date(campaign.get("starts_on")),
        ends_on=_parse_date(campaign.get("ends_on")),
    )


def is_open(win: Window, ts: float) -> bool:
    """
    Is the panel allowed to refill at this instant?

    Overnight windows (end <= start) are split into the evening tail of the
    current day and the morning head of the *next* day, checked against the
    enabling day, so a Mon 22:00-02:00 window does not send on Tue evening.
    """
    if not any(win.days):
        return False
    local = win.local(ts)
    d, t = local.date(), local.time()
    if not win.in_date_range(d):
        return False

    if not win.overnight:
        return win.day_enabled(d) and win.start <= t < win.end

    if t >= win.start:
        return win.day_enabled(d)
    if t < win.end:
        prev = d - _dt.timedelta(days=1)
        return win.in_date_range(prev) and win.day_enabled(prev)
    return False


def next_open(win: Window, ts: float, *, horizon_days: int = 21) -> float | None:
    """Epoch seconds of the next window opening strictly after `ts`."""
    if not any(win.days):
        return None
    zone = win.zone()
    start_local = _dt.datetime.fromtimestamp(ts, zone)
    for offset in range(horizon_days):
        d = start_local.date() + _dt.timedelta(days=offset)
        if not win.in_date_range(d) or not win.day_enabled(d):
            continue
        cand = _dt.datetime.combine(d, win.start, tzinfo=zone)
        cand_ts = cand.timestamp()
        if cand_ts > ts:
            return cand_ts
    return None


def next_close(win: Window, ts: float, *, horizon_days: int = 21) -> float | None:
    """Epoch seconds of the current window's close (None when already closed)."""
    if not is_open(win, ts):
        return None
    local = win.local(ts)
    t = local.time()
    d = local.date()
    if win.overnight and t >= win.start:
        d = d + _dt.timedelta(days=1)
    close = _dt.datetime.combine(d, win.end, tzinfo=win.zone())
    close_ts = close.timestamp()
    if close_ts <= ts:
        close_ts = _dt.datetime.combine(d + _dt.timedelta(days=1), win.end,
                                        tzinfo=win.zone()).timestamp()
    return close_ts


def seconds_left(win: Window, ts: float) -> float:
    close = next_close(win, ts)
    return max(0.0, close - ts) if close else 0.0


def spread_interval(win: Window, *, queued_now: int = 0) -> float:
    """
    Seconds between rows at the current point of the window.

    Pacing is derived from the window, not guessed: spread the remaining
    capacity over the remaining seconds, then never go below `min_gap_secs`.
    This is what makes a 5,000/day target actually spread out instead of
    front-loading (the live config's `send limit on=0` problem).
    """
    if win.min_gap_secs:
        floor = float(win.min_gap_secs)
    else:
        floor = 1.0
    if win.daily_limit <= 0:
        return floor
    left = seconds_left(win, _dt.datetime.now(tz=win.zone()).timestamp())
    if left <= 0:
        return floor
    remaining = max(0, win.daily_limit - queued_now)
    if remaining <= 0:
        return floor
    return max(floor, left / remaining)


def gsa_sender_keys(win: Window, ts: float | None = None, *,
                    local: _dt.tzinfo | None = None) -> dict[str, object]:
    """
    Translate the panel window into the four `[scheduler]` keys GSA can hold.

    `sender workday` is on when any weekday is enabled; `sender weekend` when any
    weekend day is. GSA cannot split further, which is exactly why the panel
    re-checks the day before refilling.

    The start/stop are rendered on the **PC's** clock (see :func:`pc_local_span`):
    the operator picks a window in the campaign's tz, but GSA has no tz and reads
    these against its own machine clock, so passing the raw campaign-tz bytes would
    open the window at the wrong wall-clock hour whenever the two zones differ.
    """
    workday = any(win.days[i] for i in range(5))
    weekend = any(win.days[i] for i in range(5, 7))
    at = ts if ts is not None else _dt.datetime.now(tz=win.zone()).timestamp()
    start_s, stop_s = pc_local_span(win, at, local=local)
    return {
        "scheduler::sender on": True,
        "scheduler::sender workday": workday,
        "scheduler::sender weekend": weekend,
        "scheduler::sender start": start_s,
        "scheduler::sender stop": stop_s,
    }


def pc_tz() -> str:
    """The PC's local zone *name* when one is available, else a fixed-offset label.

    Kept for display/back-compat; :func:`pc_zone` is what the math uses.
    """
    override = __import__("os").environ.get("PANEL_PC_TZ")
    if override:
        return override
    tzinfo = _dt.datetime.now().astimezone().tzinfo
    key = getattr(tzinfo, "key", None)
    if key:
        return str(key)
    off = _dt.datetime.now().astimezone().utcoffset() or _dt.timedelta(0)
    total = int(off.total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"UTC{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}"


def pc_zone() -> _dt.tzinfo:
    """
    The PC's local zone as a tzinfo, resolved the safe way.

    On Windows ``datetime.now().astimezone().tzinfo`` is a bare ``timezone`` with a
    correct ``utcoffset`` but **no ``.key``** — and its repr ("South Africa Standard
    Time") is not a zoneinfo name. So prefer an explicit ``PANEL_PC_TZ`` IANA name,
    then a real ``.key``, and finally the OS tzinfo object itself (exact offset).
    The old ``.key or "UTC"`` silently returned UTC on Windows, which is precisely
    the bug that put a New York window onto GSA as 09:00-17:00 *SAST*.
    """
    override = __import__("os").environ.get("PANEL_PC_TZ")
    if override:
        try:
            return ZoneInfo(override)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            pass
    tzinfo = _dt.datetime.now().astimezone().tzinfo
    key = getattr(tzinfo, "key", None)
    if key:
        try:
            return ZoneInfo(str(key))
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            pass
    return tzinfo or _dt.timezone.utc


def pc_local_span(win: Window, ts: float, *, widen_mins: int = 0,
                  local: _dt.tzinfo | None = None) -> tuple[str, str]:
    """
    The window's start/stop times as they read on the *PC's* clock.

    GSA stores no timezone and no per-day windows — it resolves `sender start/stop`
    against the machine's own clock. But the operator picks the window in the
    *campaign's* tz (e.g. 09:00-17:00 America/New_York). Writing those raw bytes
    makes a SAST PC send 09:00-17:00 *SAST*, eight hours early. So take the window's
    real start/end instants for today (in the campaign tz), render them PC-local,
    and hand *those* to GSA.

    A `stop` landing on 00:00 is clamped to 23:59: GSA reads 00:00 as an ambiguous
    boundary, and one minute is invisible next to the panel's own per-tick re-check.

    `local` overrides the PC zone (tests); otherwise :func:`pc_zone` is used.
    """
    zone = win.zone()
    pc = local or pc_zone()
    pad = _dt.timedelta(minutes=max(0, widen_mins))
    ref_day = _dt.datetime.fromtimestamp(ts, zone).date()
    start_dt = _dt.datetime.combine(ref_day, win.start, zone)
    end_day = ref_day + _dt.timedelta(days=1) if win.overnight else ref_day
    end_dt = _dt.datetime.combine(end_day, win.end, zone)
    start = start_dt.astimezone(pc) - pad
    end = end_dt.astimezone(pc) + pad
    start_s, end_s = start.strftime("%H:%M"), end.strftime("%H:%M")
    if end_s == "00:00":
        end_s = "23:59"
    return start_s, end_s


def describe(win: Window, ts: float, *, queued_now: int = 0, sent_today: int = 0) -> dict:
    """The scheduler status strip's data."""
    opened = is_open(win, ts)
    return {
        "tz": win.tz,
        "window": f"{win.start.strftime('%H:%M')}-{win.end.strftime('%H:%M')}",
        "overnight": win.overnight,
        "days": [k for k, on in zip(DAY_KEYS, win.days) if on],
        "open": opened,
        "next_open_at": None if opened else next_open(win, ts),
        "closes_at": next_close(win, ts) if opened else None,
        "seconds_left": seconds_left(win, ts) if opened else 0.0,
        "daily_limit": win.daily_limit,
        "sent_today": sent_today,
        "remaining_today": max(0, win.daily_limit - sent_today) if win.daily_limit else None,
        "queued_now": queued_now,
        "interval_secs": spread_interval(win, queued_now=queued_now),
    }
