"""
Read, validate and normalise proxy-pool files for the split test.

Where this sits
---------------
The split test (roadmap §6-§8) hands over one file per arm in `proxy-pools/`:

    proxy-pools/arm-a-cheap.txt      arm A  — shared datacenter (cheap)
    proxy-pools/arm-b-clean.txt      arm B  — dedicated static ISP (clean)
    proxy-pools/arm-b-prime-aa.txt   arm B' — A/A control, same grade as B

Those files are pasted out of a provider dashboard, so the parser has to be
forgiving about shape but strict about what it accepts, and it must never
invent a proxy. Anything unparseable is reported, not silently dropped.

Accepted line forms (GSA's own documented paste format, quoted on its proxy
dialog and mirrored in `proxy-pools/README.md`):

    host:port                          (IP-authed / open)
    login:password@host:port           (user/pass authed)
    host:port:login:password           (Webshare dashboard download — the vendor
                                        the pool file was measured against)

Also tolerated, because dashboards emit them: a leading `scheme://`, a private
port, and `#`/blank comment lines. The scheme is *not* stored — GSA keeps the
protocol in the separate `... proxy type` project keys (`PROXY_TYPE_KEYS`).

The four-field colon form is read in the dashboard's own order (host:port first);
if its second field is not a port the line is read as the mirror
`login:password:host:port`. Both are strict: a field that is not a valid host or
port rejects the line rather than inventing an endpoint.

Evidence for the format, not assumed:
  * `proxy-pools/README.md` documents `host:port` and `login:password@host:port`
    as "GSA's own documented paste format".
  * The binary carries `Proxy-Authorization: Basic %s` (HTTP(S) auth header).
  * Protocol lives in per-role type keys (`se/parse/sending proxy type`), so a
    pool file is endpoints only — no scheme column to preserve.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config_io import ConfigError

# Arms, in the order the roadmap names them. `b-prime` is the A/A control.
ARMS: dict[str, str] = {
    "a": "arm-a-cheap.txt",
    "b": "arm-b-clean.txt",
    "b-prime": "arm-b-prime-aa.txt",
}

ARM_LABELS: dict[str, str] = {
    "a": "CHEAP — shared datacenter",
    "b": "CLEAN — dedicated static ISP",
    "b-prime": "A/A CONTROL — dedicated static ISP (noise floor)",
}

_HOST = r"[A-Za-z0-9._-]+"
_SCHEME = r"(?:[A-Za-z][A-Za-z0-9+.-]*://)?"

# host:port, with an OPTIONAL user:pass@ credential block in front.
_LINE_RE = re.compile(
    rf"^{_SCHEME}(?:(?P<user>[^:@\s]+):(?P<pw>[^@\s]*)@)?"
    rf"(?P<host>{_HOST}):(?P<port>\d{{1,5}})$"
)
_SCHEME_STRIP = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_HOST_FULL = re.compile(rf"^{_HOST}$")


def _is_port(tok: str) -> bool:
    return tok.isdigit() and 1 <= int(tok) <= 65535


def _parse_colon_only(raw: str) -> "Proxy | None":
    """`host:port:login:password` — the shape a provider dashboard downloads in.

    Read in that order, or as its mirror `login:password:host:port` when the
    second field is not a port (a password may contain `:`; the trailing fields
    then join back into it). Returns None, never raises, so a line that fits
    neither shape is reported once with the full accepted set.
    """
    parts = _SCHEME_STRIP.sub("", raw).split(":")
    if len(parts) < 4:
        return None
    host, port, user, pw = parts[0], parts[1], parts[2], ":".join(parts[3:])
    if _is_port(port) and _HOST_FULL.match(host):
        return Proxy(host=host, port=int(port), username=user or None, password=pw or None)
    if _is_port(pw) and _HOST_FULL.match(user):
        return Proxy(host=user, port=int(pw), username=host or None, password=port or None)
    return None


def pools_dir() -> Path:
    """`proxy-pools/` in the workspace root (repo root, two levels up from here)."""
    return Path(__file__).resolve().parent.parent / "proxy-pools"


@dataclass(frozen=True)
class Proxy:
    host: str
    port: int
    username: str | None = None
    password: str | None = None

    @property
    def authenticated(self) -> bool:
        return self.username is not None

    def to_gsa(self) -> str:
        """Canonical GSA paste line: `login:password@host:port` or `host:port`."""
        if self.username is not None:
            return f"{self.username}:{self.password or ''}@{self.host}:{self.port}"
        return f"{self.host}:{self.port}"

    def key(self) -> str:
        """De-dupe key: host:port plus credentials when present."""
        return self.to_gsa().lower()

    def to_dict(self) -> dict:
        return {
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "password": self.password,
            "authenticated": self.authenticated,
            "line": self.to_gsa(),
        }


def parse_line(line: str) -> Proxy:
    """Parse one proxy line. Raises ConfigError with the offending text."""
    raw = line.strip()
    if not raw:
        raise ConfigError("empty line")
    m = _LINE_RE.match(raw)
    if m is not None:
        port = int(m.group("port"))
        if not 1 <= port <= 65535:
            raise ConfigError(f"port out of range in {raw!r}: {port}")
        return Proxy(host=m.group("host"), port=port,
                     username=m.group("user"), password=m.group("pw"))
    colon = _parse_colon_only(raw)
    if colon is not None:
        return colon
    raise ConfigError(
        f"unrecognised proxy line: {raw!r} (want host:port, "
        f"login:password@host:port or host:port:login:password)")


@dataclass
class PoolResult:
    """Parsed pool: kept entries plus exactly what was rejected and why."""

    entries: list[Proxy] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    invalid: list[dict] = field(default_factory=list)
    source: str | None = None

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def authenticated_count(self) -> int:
        return sum(1 for e in self.entries if e.authenticated)

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "count": self.count,
            "authenticated_count": self.authenticated_count,
            "duplicates": self.duplicates,
            "duplicates_count": len(self.duplicates),
            "invalid": self.invalid,
            "invalid_count": len(self.invalid),
            "entries": [e.to_dict() for e in self.entries],
            "lines": [e.to_gsa() for e in self.entries],
        }


def parse_pool(text: str, *, source: str | None = None) -> PoolResult:
    """
    Parse a whole pool file body. `#` comment lines and blank lines are ignored;
    duplicates (host:port+creds) are collapsed but recorded; unparseable lines
    are collected in `invalid` with their line number.
    """
    result = PoolResult(source=source)
    seen: set[str] = set()
    for n, raw in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            p = parse_line(line)
        except ConfigError as exc:
            result.invalid.append({"line_no": n, "text": line, "reason": str(exc)})
            continue
        k = p.key()
        if k in seen:
            result.duplicates.append(p.to_gsa())
            continue
        seen.add(k)
        result.entries.append(p)
    return result


def read_pool(path: Path | str) -> PoolResult:
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"pool file not found: {p}")
    return parse_pool(p.read_text(encoding="utf-8", errors="replace"), source=str(p))


def read_arm(arm: str, *, directory: Path | None = None) -> PoolResult:
    """Read one named arm ('a' | 'b' | 'b-prime') from the pools directory."""
    if arm not in ARMS:
        raise ConfigError(f"unknown arm {arm!r} (use one of: {', '.join(ARMS)})")
    d = directory or pools_dir()
    return read_pool(d / ARMS[arm])


def read_all_arms(*, directory: Path | None = None) -> dict:
    """Read every arm file that exists, with per-arm counts and cross-arm dupes."""
    d = directory or pools_dir()
    out: dict[str, dict] = {}
    seen_across: dict[str, str] = {}
    for arm, fname in ARMS.items():
        p = d / fname
        if not p.is_file():
            out[arm] = {"label": ARM_LABELS[arm], "file": str(p), "present": False}
            continue
        res = read_pool(p)
        cross = [e.to_gsa() for e in res.entries
                 if e.key() in seen_across]
        for e in res.entries:
            seen_across.setdefault(e.key(), arm)
        out[arm] = {
            "label": ARM_LABELS[arm],
            "file": str(p),
            "present": True,
            "count": res.count,
            "authenticated_count": res.authenticated_count,
            "duplicates": res.duplicates,
            "invalid": res.invalid,
            "cross_arm_duplicates": cross,
            "lines": [e.to_gsa() for e in res.entries],
        }
    return out


def format_pool(entries: list[Proxy]) -> str:
    """Render entries back to the GSA paste format, one per line, CRLF (Windows tool)."""
    return "\r\n".join(e.to_gsa() for e in entries) + ("\r\n" if entries else "")


# ---------------------------------------------------------------------------
# The GSA global proxy list (the file the app itself loads)
# ---------------------------------------------------------------------------
# GSA keeps ONE proxy list for all projects. The `.prj` only carries on/off flags
# and a per-role proxy TYPE; the endpoints live in a file under the app's APPDATA
# folder. The binary names `proxy.dat` (and, for the optional Proxy Scraper addon,
# `..\GSA Proxy Scraper\proxy.dat`); a licensed build ships the aliases below as
# same-content siblings. Verified on the live box: all six held identical bytes.
# We write them all, so GSA finds the list whichever name it resolves.
#
# Format is the app's own documented paste format, one per line, CRLF, latin-1:
#   host:port                 (IP-authed / open)
#   login:password@host:port  (user/pass authed)
GSA_LIST_FILENAMES: tuple[str, ...] = (
    "proxy.dat", "proxies.dat", "proxies.ini", "proxies.txt", "proxylist.txt", "data.dat",
)


def gsa_appdata_dir() -> Path | None:
    """`%APPDATA%\\GSA_WebsiteContact` — where GSA keeps its state, or None."""
    from .config_io import appdata_root
    root = appdata_root()
    return (Path(root) / "GSA_WebsiteContact") if root else None


def read_gsa_global_list() -> dict:
    """What the app's own list currently holds, read from the first file that exists."""
    d = gsa_appdata_dir()
    if d is None:
        return {"dir": None, "file": None, "entries": [], "count": 0}
    for name in GSA_LIST_FILENAMES:
        p = d / name
        if p.is_file():
            res = parse_pool(p.read_text(encoding="latin-1", errors="replace"), source=str(p))
            return {"dir": str(d), "file": str(p), "entries": [e.to_gsa() for e in res.entries],
                    "count": res.count, "invalid_count": len(res.invalid)}
    return {"dir": str(d), "file": None, "entries": [], "count": 0}


def write_gsa_global_list(entries: list[Proxy], *, files: tuple[str, ...] | None = None) -> dict:
    """
    Write `entries` as GSA's global proxy list, to every name the app may read.

    Overwrites in place (the list is global, so this IS the app's pool). Returns
    what was written so a caller can show a before/after. latin-1 + CRLF matches
    the live files byte-for-byte.
    """
    d = gsa_appdata_dir()
    if d is None:
        raise ConfigError("APPDATA is not set; cannot locate the GSA appdata folder")
    d.mkdir(parents=True, exist_ok=True)
    body = format_pool(entries).encode("latin-1", errors="replace")
    written: list[dict] = []
    for name in (files or GSA_LIST_FILENAMES):
        p = d / name
        p.write_bytes(body)
        written.append({"file": str(p), "bytes": len(body)})
    return {"dir": str(d), "count": len(entries), "lines": [e.to_gsa() for e in entries],
            "written": written}


def gsa_list_status() -> dict:
    """One-call health check: does the app's list exist, how many, and is it authable."""
    cur = read_gsa_global_list()
    authed = sum(1 for l in cur["entries"] if "@" in l)
    return {**cur, "authenticated_count": authed,
            "present": cur["file"] is not None and cur["count"] > 0,
            "filenames_checked": list(GSA_LIST_FILENAMES)}


def write_pool(entries: list[Proxy], path: Path | str, *, header: str | None = None) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    body = format_pool(entries)
    text = (f"# {header}\r\n" if header else "") + body
    try:
        p.write_text(text, encoding="utf-8", newline="")
    except TypeError:                        # Python 3.9: write_text has no newline kw
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
    return p


def handover_status(*, directory: Path | None = None) -> dict:
    """
    What the roadmap's handover step checks before wiring arms into projects.

    Blocking vs warning: arm A and arm B are REQUIRED (they are the actual
    contrast), so a missing/empty/unparseable A or B blocks the run. Arm B'
    (the A/A control) is optional on a first pass, so it only warns. Any two
    arms sharing an IP is always blocking — it confounds the comparison.
    """
    arms = read_all_arms(directory=directory)
    blocking: list[str] = []
    warnings: list[str] = []
    for arm, v in arms.items():
        required = arm in ("a", "b")
        target = blocking if required else warnings
        if not v.get("present"):
            target.append(f"arm {arm}: file missing ({Path(v['file']).name})")
        elif not v.get("count"):
            target.append(f"arm {arm}: file present but has no valid proxies")
        elif v.get("invalid"):
            target.append(f"arm {arm}: {len(v['invalid'])} unparseable line(s)")
        if v.get("cross_arm_duplicates"):
            blocking.append(f"arm {arm}: {len(v['cross_arm_duplicates'])} IP(s) also in another arm")
    return {
        "pools_dir": str(directory or pools_dir()),
        "arms": arms,
        "ready_arms": [a for a, v in arms.items() if v.get("present") and v.get("count")],
        "blocking": blocking,
        "warnings": warnings,
        "problems": blocking + warnings,
        "ready": not blocking,
        "note": ("Both arms must be the SAME COUNTRY, or geography becomes a second variable."),
    }


def template_files(directory: Path | None = None) -> dict:
    """The three pool files the roadmap expects, and whether each exists yet."""
    d = directory or pools_dir()
    return {arm: {"file": str(d / fname), "exists": (d / fname).is_file()}
            for arm, fname in ARMS.items()}
