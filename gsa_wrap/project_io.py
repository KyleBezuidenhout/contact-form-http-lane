"""
Reader / writer for GSA Website Contact project files (`*.prj`).

Why this exists
---------------
`config.ini` is only half the story. The things that actually decide *what gets
done* live in the project file (.prj), not the global config:

    [misc]                      <- scraping + proxy + filter behaviour
        proxies for se/parse/sending
        se/parse/sending proxy type
        skip root domains, collect social, max pages, ...
    [keywords]                  <- 0=1:robotics outbound
    [se]                        <- 2500 search engines, flag=1 means enabled
    [ident url]/[ident anchor]/[ident]  <- field-matching language lists
    [scheduler]                 <- per-project timers + import/export

The project file is written by GSA in plain ANSI text with CRLF, exactly like
config.ini, so we reuse the same byte-faithful parse/render approach. The big
indexed sections ([se], [ident], [ident url]) are the bulk of the file and are
left untouched unless the caller asks to change them.

Evidence
--------
All keys below were read from the live `robotics outbound.prj` and cross-checked
against strings in the unpacked binary (WebContact_unpacked.exe), which contains
the literal tokens "se proxy type", "parse proxy type", "sending proxy type",
"ImportSend", "import file", "import min", "import del on", "collect social",
"keyword add". Nothing here is invented.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from . import config_io
from .config_io import ConfigError, Entry, ParsedConfig, _render

PROJECTS_SUBPATH = Path("GSA_WebsiteContact") / "projects"

# ---------------------------------------------------------------------------
# Proxy types. The binary ships the literal labels "None" / "HTTP" / "Socks4"
# / "Socks5" and the dialog reports the setting as `... proxy type`. The live
# file stores 3 for "no proxy" on all three roles. So:
#   * 3 is PROVEN (it is what a freshly licensed install writes as "off").
#   * the other three are INFERRED from the four shipped labels and from the
#     binary's `Socks4)` / `Socks5)` strings next to "Please choose the proxy
#     type." They must be re-verified by toggling the Proxy dialog by hand once.
# ---------------------------------------------------------------------------
PROXY_TYPES: dict[int, str] = {0: "none", 1: "http", 2: "socks4", 3: "socks5"}
PROXY_TYPE_IDS: dict[str, int] = {v: k for k, v in PROXY_TYPES.items()}
PROXY_TYPE_PROVEN = {3}

# Boolean/int project settings we are willing to touch. Everything else in
# [misc] is preserved as-is.
PROXY_ROLE_KEYS = ("proxies for se", "proxies for parse", "proxies for sending")
PROXY_TYPE_KEYS = ("se proxy type", "parse proxy type", "sending proxy type")
BOOL_KEYS = (
    "only root domains", "remember keyword history", "repeat search",
    "skip root domains", "collect social", "skip sublink parsing",
    "accept duplicate domains", "filter language on", "filter country on",
    "filter url on", "filter content on", "retry failed", "parse css",
    "skip external contact forms", "filter comment forms", "keyword mod on",
)
INT_KEYS = ("start page", "max pages", "delay before submit",
            "delay before submit rnd", "unknown form field fill type")
SCHED_BOOL_KEYS = ("scraper on", "sender on", "send limit on", "import on",
                   "import del on", "export failed on", "export checked on",
                   "export sent on", "export filtered on", "start other prj on",
                   "sender workday", "sender weekend", "sender holidays")
SCHED_STR_KEYS = ("import file", "export failed file", "export checked file",
                  "export sent file", "export filtered file", "start other prj",
                  "sender start", "sender stop")
SCHED_INT_KEYS = ("send limit", "import min", "send limit type", "export format",
                  "start other prj flags")

KNOWN_KEYS: dict[str, set[str]] = {
    "misc": set(PROXY_ROLE_KEYS) | set(PROXY_TYPE_KEYS) | set(BOOL_KEYS) | set(INT_KEYS),
    "scheduler": set(SCHED_BOOL_KEYS) | set(SCHED_STR_KEYS) | set(SCHED_INT_KEYS),
}


def projects_dir() -> Path:
    from .config_io import appdata_root
    appdata = appdata_root()
    if not appdata:
        raise RuntimeError("APPDATA is not set; pass an explicit project path")
    return Path(appdata) / PROJECTS_SUBPATH


def list_projects() -> list[dict]:
    d = projects_dir()
    if not d.exists():
        return []
    out = []
    for p in sorted(d.glob("*.prj")):
        st = p.stat()
        sender_on = False
        try:
            sched = {e.key: e.value for e in config_io.parse_text(p.read_bytes()).entries
                     if e.section == "scheduler"}
            sender_on = sched.get("sender on", "0").strip() == "1"
        except Exception:
            pass
        out.append({
            "name": p.stem,
            "path": str(p),
            "size": st.st_size,
            "modified": st.st_mtime,
            "sending": sender_on,
        })
    return out


def _path(arg: Path | str) -> Path:
    """Accept an absolute path, a bare project name, or a relative path."""
    p = Path(arg)
    if p.is_absolute() and p.exists():
        return p
    if p.exists() and p.suffix.lower() == ".prj":
        return p.resolve()
    stem = Path(arg).stem
    cand = projects_dir() / f"{stem}.prj"
    if cand.exists():
        return cand
    # The shipped "construction - website cta .prj" has a trailing space before
    # the extension; a bare-name lookup for "construction - website cta" must
    # still find it. Match by stripped stem, preferring an exact hit.
    try:
        want = stem.strip().lower()
        for f in projects_dir().glob("*.prj"):
            if f.stem.strip().lower() == want:
                return f
    except OSError:
        pass
    raise ConfigError(f"project not found: {arg!r} (looked for {cand})")


def load(path: Path | str) -> ParsedConfig:
    return config_io.parse_text(_path(path).read_bytes())


def _indexed(cfg: ParsedConfig, section: str) -> dict[int, tuple[int, str]]:
    """{index: (line_no, name)} for a `N=flag:name` style section."""
    out: dict[int, tuple[int, str]] = {}
    sec = cfg.find_section(section)
    for e in cfg.entries:
        if e.section != section:
            continue
        try:
            idx = int(e.key)
        except ValueError:
            continue
        name = e.value.split(":", 1)[1] if ":" in e.value else e.value
        out[idx] = (e.line_no, name)
    return out


def read_summary(path: Path | str) -> dict:
    """Everything our UI needs to show about a project, without the bulk."""
    p = _path(path)
    cfg = config_io.parse_text(p.read_bytes())
    misc = {e.key: e.value for e in cfg.entries if e.section == "misc"}
    sched = {e.key: e.value for e in cfg.entries if e.section == "scheduler"}

    kws = []
    for e in cfg.entries:
        if e.section == "keywords" and ":" in e.value:
            flag, _, name = e.value.partition(":")
            kws.append({"name": name, "enabled": flag.strip() == "1"})

    se_total = len(_indexed(cfg, "se"))
    se_on = [n for (_, n) in _indexed_vals(cfg, "se") if n]

    subject_ref, body_ref = _find_message_keys(cfg)

    return {
        "name": p.stem,
        "path": str(p),
        "proxies": {k: misc.get(k, "0") == "1" for k in PROXY_ROLE_KEYS},
        "proxy_types": {k: int(misc.get(k, "3") or 3) for k in PROXY_TYPE_KEYS},
        "proxy_type_names": {k: PROXY_TYPES.get(int(misc.get(k, "3") or 3), "?")
                             for k in PROXY_TYPE_KEYS},
        "proxy_type_options": PROXY_TYPES,
        "keywords": kws,
        "search_engines_total": se_total,
        "search_engines_enabled": len(se_on),
        "search_engines_enabled_sample": se_on[:40],
        "misc": misc,
        "scheduler": sched,
        "schedule": _schedule_view(sched),
        "message": _message_view(cfg, subject_ref, body_ref),
    }


# Candidate .prj keys for the submission text. The exact names are inferred from
# the live file + binary strings, so we probe across sections and report which
# one matched rather than hard-coding a single guess.
_SUBJECT_CANDIDATES = ("message subject", "subject", "submit subject", "mail subject")
_BODY_CANDIDATES = ("message body", "body", "submit message", "message", "mail body")


def _find_message_keys(cfg) -> tuple[str | None, str | None]:
    """Return (subject_ref, body_ref) as 'section::key' refs, or (None, None)."""
    def _probe(cands: tuple[str, ...], avoid: str | None = None) -> str | None:
        for e in cfg.entries:
            if e.key in cands and e.value and e.section not in ("keywords", "se", "ident", "ident url"):
                ref = f"{e.section}::{e.key}"
                if ref != avoid:
                    return ref
        return None

    subj = _probe(_SUBJECT_CANDIDATES)
    body = _probe(_BODY_CANDIDATES, avoid=subj)
    return subj, body


def _message_view(cfg, subject_ref: str | None, body_ref: str | None) -> dict:
    def _val(ref: str | None) -> str:
        if not ref or "::" not in ref:
            return ""
        sec, key = ref.split("::", 1)
        e = cfg.find(sec, key)
        return e.value if e else ""
    return {
        "subject_ref": subject_ref,
        "body_ref": body_ref,
        "subject": _val(subject_ref),
        "body": _val(body_ref),
        "note": ("message key names are inferred — confirm once by checking the project in GSA"
                 if (subject_ref or body_ref) else
                 "no message keys found in this project yet"),
    }


def _schedule_view(sched: dict[str, str]) -> dict:
    """
    Typed view of the [scheduler] block for the UI.

    All keys were read from the live project file; the meaning of `send limit`
    and `import min` cadence is flagged unproven elsewhere. Booleans come back as
    real bools, times as 'HH:MM' strings, counts as ints.
    """
    def _bool(key: str) -> bool:
        return sched.get(key, "0").strip() == "1"

    def _int(key: str, default: int = 0) -> int:
        try:
            return int(sched.get(key, str(default)) or default)
        except ValueError:
            return default

    return {
        "send_enabled": _bool("sender on"),
        "workdays": _bool("sender workday"),
        "weekends": _bool("sender weekend"),
        "skip_holidays": _bool("sender holidays"),
        "start_time": sched.get("sender start", "") or "",
        "stop_time": sched.get("sender stop", "") or "",
        "rate_cap_enabled": _bool("send limit on"),
        "rate_cap": _int("send limit"),
        "rate_unit": _int("send limit type"),
        "import_enabled": _bool("import on"),
        "import_file": sched.get("import file", "") or "",
        "import_delete_after": _bool("import del on"),
        "import_every_min": _int("import min"),
        "export_failed": _bool("export failed on"),
        "export_failed_file": sched.get("export failed file", "") or "",
        "unproven_keys": ["send limit type unit", "import min cadence semantics"],
    }


def _indexed_vals(cfg: ParsedConfig, section: str) -> list[tuple[int, str]]:
    out = []
    for e in cfg.entries:
        if e.section != section:
            continue
        try:
            int(e.key)
        except ValueError:
            continue
        if e.value.startswith("1:"):
            out.append((int(e.key), e.value.split(":", 1)[1]))
    return out


# Minimal but structurally-correct `.prj` used when there is nothing to clone
# from (first ever campaign, or the user picked "— start blank —"). Field/key
# names mirror a real GSA project so downstream readers (read_summary,
# _schedule_view, _find_message_keys) work against it unchanged.
BLANK_PRJ_TEMPLATE = """[misc]
message subject=%csv-Subject%
message body=Hi,

%csv-Message%

Best
proxies for se=0
proxies for parse=0
proxies for sending=0
max pages=100

[keywords]

[se]

[scheduler]
scraper on=0
sender on=0
sender start=09:00
sender stop=17:00
sender workday=1
sender weekend=0
import on=0
import del on=1
import min=0
send limit on=0
send limit=0
export format=1
export sent on=0
export failed on=0
export filtered on=0
"""


def blank_template_bytes() -> bytes:
    """A ready-to-write minimal `.prj`, CRLF-terminated like GSA's own files."""
    lines = BLANK_PRJ_TEMPLATE.rstrip("\n").split("\n")
    return ("\r\n".join(lines) + "\r\n").encode("latin-1")


# Sentinel the UI's "— start blank —" option sends, so we can tell "explicitly
# blank" apart from "no preference" (which auto-picks the newest project).
SOURCE_BLANK = "__blank__"


def create_project(name: str, *, source: str | None = None) -> dict:
    """
    Create a new `<name>.prj` for a campaign.

    Three modes:
      * `source` = a project name that resolves  -> clone it byte-for-byte, then
        blank the per-campaign bits (sender/import switches) so it starts clean.
        The message and the 2500-engine [se] list are inherited.
      * `source` = SOURCE_BLANK or "" (the "— start blank —" option) -> write the
        minimal built-in template, no clone. `copied_from` is None.
      * `source` = None -> auto: clone the most recently modified project, or the
        template if none exist yet.
    A non-empty `source` that does NOT resolve falls back to auto (never a hard
    error) so a stale dropdown entry can't block campaign creation.
    """
    safe = "".join(c for c in name if c not in '<>:"/\\|?*').strip()
    if not safe:
        raise ConfigError("give the campaign a name (letters/numbers)")

    dest = projects_dir() / f"{safe}.prj"
    if dest.exists():
        raise ConfigError(f"a project named {safe!r} already exists")

    explicit_blank = source is not None and (
        str(source).strip() == SOURCE_BLANK or str(source).strip() == "")

    # Pick a source unless the caller explicitly asked for blank:
    #   * a named source that resolves  -> that file
    #   * a named source that vanished  -> fall back to newest
    #   * no preference (None)          -> newest
    src: Path | None = None
    if not explicit_blank:
        if source and str(source).strip():
            try:
                candidate = _path(source)
                src = candidate if candidate.exists() else None
            except ConfigError:
                src = None
        if src is None:
            existing = sorted(projects_dir().glob("*.prj"),
                              key=lambda p: p.stat().st_mtime, reverse=True)
            src = existing[0] if existing else None

    if src is not None and src.exists():
        shutil.copy2(src, dest)
        copied_from = src.stem
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blank_template_bytes())
        copied_from = None

    # reset per-campaign state. Booleans write GSA's 1/0 via coerce_project_value.
    # The message and the engine/field structure are inherited on purpose.
    reset: dict[str, object] = {
        "scheduler::sender on": False,
        "scheduler::import on": False,
        "scheduler::import del on": True,
    }
    apply_settings(reset, dest, backup=False)
    return {"name": dest.stem, "path": str(dest), "copied_from": copied_from}


@dataclass
class ProjectChange:
    section: str
    key: str
    old: str | None
    new: str
    added: bool = False

    def __str__(self) -> str:
        return f"[{self.section}] {self.key}: {self.old!r} -> {self.new!r}"


def apply_settings(updates: dict[str, object], path: Path | str, *, backup: bool = True,
                   verify: bool = True) -> dict:
    """
    Apply a flat {section::key: value} map to a .prj.

    Keys are coerced by simple, explicit rules (no schema object here because the
    .prj is a different namespace from config.ini):
        * PROXY_ROLE_KEYS / BOOL_KEYS  -> "1"/"0"
        * PROXY_TYPE_KEYS              -> int, must be a known proxy type id
        * INT_KEYS / SCHED_INT_KEYS    -> int
        * str keys                     -> verbatim
    Unknown sections/keys are appended, never guessed at.
    """
    p = _path(path)
    cfg = config_io.parse_text(p.read_bytes())
    changes = plan_settings(cfg, updates)
    if not changes:
        return {"changed": [], "verified": True, "bounced": [], "backup_path": None,
                "added": [], "updated": []}

    backup_path = None
    if backup:
        backup_path = p.with_suffix(p.suffix + ".bak")
        shutil.copy2(p, backup_path)

    for ch in changes:
        e = cfg.find(ch.section, ch.key)
        if e is not None:
            config_io._replace_entry(cfg, e, ch.new)
            e.value = config_io.norm_newlines(ch.new)
        else:
            config_io._append_key(cfg, ch.section, ch.key, ch.new)
            e2 = cfg.find(ch.section, ch.key)
            if e2 is not None:
                e2.value = config_io.norm_newlines(ch.new)

    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_bytes(_render(cfg))
    os.replace(tmp, p)

    bounced: list[str] = []
    if verify:
        after = config_io.parse_text(p.read_bytes())
        for ch in changes:
            e = after.find(ch.section, ch.key)
            if e is None or config_io.norm_newlines(e.value) != config_io.norm_newlines(ch.new):
                bounced.append(f"[{ch.section}] {ch.key}")

    return {
        "changed": [str(c) for c in changes],
        "added": [f"[{c.section}] {c.key}" for c in changes if c.added],
        "updated": [f"[{c.section}] {c.key}" for c in changes if not c.added],
        "verified": not bounced,
        "bounced": bounced,
        "backup_path": str(backup_path) if backup_path else None,
    }


def coerce_project_value(section: str, key: str, value: object) -> str:
    if key in PROXY_TYPE_KEYS:
        iv = int(value)
        if iv not in PROXY_TYPES:
            raise ConfigError(f"{key}: unknown proxy type id {iv} (use 0..3)")
        return str(iv)
    if key in PROXY_ROLE_KEYS or key in BOOL_KEYS or key in SCHED_BOOL_KEYS:
        if isinstance(value, bool):
            return "1" if value else "0"
        return "1" if str(value).strip().lower() in {"1", "true", "yes", "on"} else "0"
    if key in INT_KEYS or key in SCHED_INT_KEYS:
        return str(int(value))
    return config_io.norm_newlines(str(value)) if isinstance(value, str) else str(value)


def plan_settings(cfg: ParsedConfig, updates: dict[str, object]) -> list[ProjectChange]:
    changes: list[ProjectChange] = []
    for ref, value in updates.items():
        if "::" not in ref:
            raise ConfigError(f"bad ref {ref!r}, expected 'section::key'")
        section, key = ref.split("::", 1)
        new = coerce_project_value(section, key, value)
        existing = cfg.find(section, key)
        if existing is None:
            changes.append(ProjectChange(section=section, key=key, old=None, new=new, added=True))
        elif config_io.norm_newlines(existing.value) != config_io.norm_newlines(new):
            changes.append(ProjectChange(section=section, key=key, old=existing.value, new=new))
    return changes


def set_keywords(cfg: ParsedConfig, keywords: list[str], *, enable: bool = True) -> list[ProjectChange]:
    """
    Replace the [keywords] block with the given list, all enabled (flag 1).
    Existing identical entries are kept with their current flag to stay
    idempotent.
    """
    existing = {e.value.split(":", 1)[1]: e for e in cfg.entries
                if e.section == "keywords" and ":" in e.value}
    changes: list[ProjectChange] = []
    want = [k.strip() for k in keywords if k.strip()]

    # remove keys that are no longer wanted
    for name, e in existing.items():
        if name not in want:
            changes.append(ProjectChange("keywords", name, e.value, "", added=False))

    # add/reflag
    for name in want:
        if name in existing:
            old = existing[name].value
            if old != f"1:{name}":
                changes.append(ProjectChange("keywords", name, old, f"1:{name}"))
        else:
            changes.append(ProjectChange("keywords", name, None, f"1:{name}", added=True))
    return changes
