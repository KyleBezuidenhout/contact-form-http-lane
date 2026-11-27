"""
Writer / reader for a project's `[ident]` form-field table.

What this is
------------
This is the table that decides *what GSA types into a contact form's boxes*.
Without it a form has nothing to submit, so the sequence text alone is not enough
to make outreach land. GSA ships a default `[ident]` block; this module lets the
panel set individual fields to a fixed value or to a per-lead CSV column, without
disturbing the pattern lists GSA matches field names against.

Format (proven, not invented)
-----------------------------
Each field is a **section header** of the literal shape

    [ident <label>|<type>|<source>|<value>]

followed by the label-pattern lines GSA matches form inputs against:

    [ident email|Text|Random E-Mail]
    *mail*
    *@*.com
    ...

so the patterns are the section body and belong to the header above them. When
the value slot is empty GSA omits the trailing `|`
(`[ident first name|Text|Random First Name]`).

Every literal above was read out of the `payload.exe` embedded template
(offsets ~6.70M, section starting `[ident Empty|All|Self-defined]`). The full
shipped field set, its types and its sources are mirrored in SHIPPED_FIELDS.

Why replace the header line in place
------------------------------------
The pattern body under each `[ident]` header is long (email has 66 alternatives).
Rewriting whole sections risks losing them or reordering the file. Replacing just
the header line keeps the body byte-identical, is trivially idempotent, and is the
same change-list spirit as `project_io.set_keywords`. A write always backs up
first and re-reads to verify.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .config_io import ConfigError, norm_newlines

# ---------------------------------------------------------------------------
# Vocabulary, mirrored from the shipped template.
# ---------------------------------------------------------------------------
TYPES = ("Text", "Memo", "All", "CheckBox")
SOURCES = (
    "Self-defined",
    "All",
    "Random First Name", "Random Last Name", "Random Name",
    "Random E-Mail", "Random Phone", "Random Street", "Random City",
    "Random State", "Random Country", "Random PostalCode", "Random Question Spell",
)

# label -> (type, default source) exactly as GSA ships them.
SHIPPED_FIELDS: dict[str, tuple[str, str]] = {
    "Empty": ("All", "Self-defined"),
    "first name": ("Text", "Random First Name"),
    "last name": ("Text", "Random Last Name"),
    "Company": ("Text", "Random Name"),
    "Title": ("All", "Self-defined"),
    "email": ("Text", "Random E-Mail"),
    "phone": ("Text", "Random Phone"),
    "fax": ("Text", "Random Phone"),
    "Website": ("Text", "Self-defined"),
    "street": ("Text", "Random Street"),
    "city": ("Text", "Random City"),
    "zip": ("Text", "Random PostalCode"),
    "county": ("Text", "Self-defined"),
    "state": ("Text", "Random State"),
    "country": ("Text", "Random Country"),
    "subject": ("Text", "Self-defined"),
    "message": ("Memo", "Self-defined"),
    "Newsletter": ("CheckBox", "Self-defined"),
    "name": ("Text", "Self-defined"),
    "%textcaptcha%": ("Text", "Self-defined"),
}

# Factory values for the fields the panel force-resets, read verbatim from the
# shipped template:
#   [ident subject|Text|Self-defined|{Hello|Hi|Dear|To the} %domain% {Owner|Webmaster|Admin|Administrator}{.|!}]
#   [ident message|Memo|Self-defined]
# (no value tail on message). An empty-value field round-trips without the
# trailing pipe per the header grammar, so "" IS "what GSA ships".
SHIPPED_VALUES: dict[str, str] = {
    "message": "",
    "subject": "{Hello|Hi|Dear|To the} %domain% {Owner|Webmaster|Admin|Administrator}{.|!}",
}

# The fields the operator is offered in the identity card, in display order.
# `required` fields raise a "block the queue" flag when neither mapped nor typed
# (GSA would otherwise fill its own random value). `subject` is required because
# a form that wants one must get a real value; the message body is the Copy.
IDENTITY_FIELDS: tuple[tuple[str, str, bool], ...] = (
    # personal / contact / company are required (random-by-default satisfies them)
    ("name", "Full name", True),
    ("email", "Email", True),
    ("phone", "Phone", True),
    ("Company", "Company", True),
    ("first name", "First name", False),
    ("last name", "Last name", False),
    ("Title", "Title", False),
    ("Website", "Website", False),
    # address block - required so a quote form asking it always gets a value;
    # random-by-default fills them from one coherent row anchored on `country`.
    ("country", "Country", True),
    ("state", "State", True),
    ("city", "City", True),
    ("zip", "ZIP / Postal code", True),
    ("street", "Street", True),
    ("county", "County", False),
    ("fax", "Fax", False),
    ("subject", "Subject", True),
)

MODES = ("map", "fixed", "random")


def missing_required(rows_by_field: dict[str, dict]) -> list[str]:
    """
    Required identity fields that are neither mapped nor typed nor hand-owned.

    One definition of "unset", shared by the API warn-flag and the scheduler's
    hard block. `rows_by_field` is a `store.identity_map()` result: field -> row
    with `mode` / `column_name` / `value` / `manual`.
    """
    missing: list[str] = []
    for field, _label, required in IDENTITY_FIELDS:
        if not required:
            continue
        r = rows_by_field.get(field) or {}
        if int(r.get("manual") or 0):
            continue
        mode = str(r.get("mode") or "")
        if mode in ("map", "random"):
            continue
        if mode == "fixed" and str(r.get("value") or "") != "":
            continue
        missing.append(field)
    return missing

# Two header shapes ship in GSA:
#   `[ident <label>|<type>|<source>]`      with an optional `|<value>` tail
#   `[ident <label>]`                       pipe-less, a pure section header
# The pipe-less pair GSA ships is `[ident contact url]` / `[ident contact anchor]`,
# whose bodies are the contact-page URL/anchor hint patterns (see CONTACT_SECTIONS).
# A bare `[ident <label>]` is also how a field with no type/source is written back.
# Label and value may contain spaces/quotes/braces; type and source are single
# tokens. `[ident` inside a value (e.g. a brace list) is why label is non-greedy.
_HEADER_RE = re.compile(
    r"^\[ident (?:(?P<label>.*?)\|(?P<type>[^|]+)\|(?P<source>[^|]*)(?:\|(?P<value>.*))?"
    r"|(?P<plain>[^|\]]+))\]$")

# Section headers GSA ships that carry a body of patterns, not a fillable field.
# Kept so `read()`/`write()` index them and never mistake them for a field.
CONTACT_SECTIONS: tuple[str, ...] = ("contact url", "contact anchor")


def _type_for(label: str) -> str:
    return SHIPPED_FIELDS.get(label, ("Text", "Self-defined"))[0]


def csv_macro(column: str) -> str:
    """The per-lead macro GSA expands from a CSV header cell (`%csv-<column>%`)."""
    return f"%csv-{str(column).strip()}%"


@dataclass
class IdentEntry:
    label: str
    type: str
    source: str
    value: str = ""

    def header(self) -> str:
        # A pipe-less header (`[ident contact url]`) round-trips as itself: there
        # is no type/source to write. Otherwise the shipped 2/3/4-field form.
        if not self.type and not self.source:
            return f"[ident {self.label}]"
        base = f"[ident {self.label}|{self.type}|{self.source}"
        return f"{base}|{self.value}]" if self.value else f"{base}]"

    def to_dict(self) -> dict:
        return {"label": self.label, "type": self.type,
                "source": self.source, "value": self.value}


def build_entries(rows) -> list[IdentEntry]:
    """
    Turn campaign_identity rows into entries to write.

    Each row: {field, mode, column, value, manual}.
      * `manual` set -> left alone (the operator edits it in GSA by hand)
      * mode == "map"   -> Self-defined + `%csv-<column>%`
      * mode == "fixed" -> Self-defined + the literal
      * anything else (unset) -> omitted, so GSA's own default stands

    `message` is ALWAYS written back to its factory state (SHIPPED_VALUES, byte-
    identical to the shipped template), regardless of the DB: the Copy renders
    the body into the import's Message column, so an [ident] value there would
    compete. `subject` is honoured like any other field (mapped or fixed) so a
    form that wants a subject gets the operator's; when unset it falls back to
    the shipped factory default. Resetting `message` on every write also
    self-heals a legacy value that may already sit in a project file.
    """
    out: list[IdentEntry] = [
        IdentEntry("message", _type_for("message"), "Self-defined", "")
    ]
    seen_subject = False
    for r in rows or []:
        field = str(r.get("field") or "").strip()
        if not field or field == "message":
            continue
        if int(r.get("manual") or 0):
            continue
        mode = str(r.get("mode") or "").strip()
        if mode == "map":
            column = str(r.get("column") or r.get("column_name") or "").strip()
            if not column:
                continue
            out.append(IdentEntry(field, _type_for(field), "Self-defined", csv_macro(column)))
            if field == "subject":
                seen_subject = True
        elif mode == "fixed":
            value = str(r.get("value") or "")
            if value == "":
                continue
            out.append(IdentEntry(field, _type_for(field), "Self-defined", value))
            if field == "subject":
                seen_subject = True
        elif mode == "random":
            # restore GSA's own per-field random source for this header; a field
            # with a shipped macro (subject) also carries that macro
            shipped_src = SHIPPED_FIELDS.get(field, ("Text", "Self-defined"))[1]
            shipped_val = SHIPPED_VALUES.get(field, "")
            out.append(IdentEntry(field, _type_for(field), shipped_src, shipped_val))
            if field == "subject":
                seen_subject = True
    if not seen_subject:   # keep a subject header even if the operator left it unset
        out.append(IdentEntry("subject", _type_for("subject"), "Self-defined",
                              SHIPPED_VALUES.get("subject", "")))
    return out


def render_block(entries: list[IdentEntry]) -> bytes:
    """Just the header lines (no pattern bodies), CRLF, for a fresh block."""
    return ("\r\n".join(e.header() for e in entries) + ("\r\n" if entries else "")).encode("latin-1")


def parse_headers(text: str) -> dict[str, IdentEntry]:
    """{label: IdentEntry} for every `[ident ...]` header in a file body."""
    out: dict[str, IdentEntry] = {}
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        m = _HEADER_RE.match(line.strip())
        if not m:
            continue
        if m.group("plain") is not None:
            label = m.group("plain").strip()
            out[label] = IdentEntry(label, "", "", "")
        else:
            out[m.group("label")] = IdentEntry(
                m.group("label"), m.group("type"), m.group("source"), m.group("value") or "")
    return out


def _label_of(m: re.Match) -> str:
    """The label from a `_HEADER_RE` match, whichever branch matched."""
    return (m.group("plain") or m.group("label") or "").strip()


def read(prj_path: Path | str) -> dict[str, IdentEntry]:
    """Every `[ident]` field currently in the project (or {} when absent)."""
    p = Path(prj_path)
    if not p.is_file():
        return {}
    return parse_headers(p.read_bytes().decode("latin-1", errors="replace"))


def _split_lines(raw: bytes) -> tuple[list[str], str]:
    text = raw.decode("latin-1")
    newline = "\r\n" if "\r\n" in text else "\n"
    return text.split(newline), newline


def write(prj_path: Path | str, entries: list[IdentEntry], *,
          backup: bool = True, verify: bool = True) -> dict:
    """
    Replace (or append) the header line for each entry, keeping pattern bodies.

    Idempotent: applying the same entries twice changes nothing the second time.
    Existing matching headers are rewritten in place; a field with no header yet
    is inserted before the section that follows the last `[ident ...]` block, so
    its (absent) pattern body stays adjacent and tidy.
    """
    p = Path(prj_path)
    if not p.is_file():
        raise ConfigError(f"project not found: {p}")

    lines, newline = _split_lines(p.read_bytes())
    want = {e.label: e for e in entries}

    changed: list[str] = []
    added: list[str] = []
    matched: set[str] = set()

    # 1. in-place header rewrite
    for i, line in enumerate(lines):
        m = _HEADER_RE.match(line.strip())
        if not m:
            continue
        label = _label_of(m)
        matched.add(label)
        e = want.get(label)
        if e is None:
            continue
        fresh = e.header()
        if line.strip() != fresh:
            lines[i] = fresh
            changed.append(label)

    # 2. append fields we manage but the file has no header for
    missing = [e for label, e in want.items() if label not in matched]
    if missing:
        insert_at = len(lines)
        # land just before the section header that follows the last ident block
        last_ident = max((i for i, l in enumerate(lines)
                          if _HEADER_RE.match(l.strip())), default=None)
        if last_ident is not None:
            for i in range(last_ident + 1, len(lines)):
                s = lines[i].strip()
                if s.startswith("[") and s.endswith("]"):
                    insert_at = i
                    break
        new_lines = [e.header() for e in missing]
        lines[insert_at:insert_at] = new_lines
        added = [e.label for e in missing]
        changed += added

    if not changed:
        return {"changed": [], "added": [], "updated": [],
                "verified": True, "bounced": [], "backup_path": None}

    backup_path = None
    if backup:
        backup_path = p.with_suffix(p.suffix + ".bak")
        shutil.copy2(p, backup_path)

    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_bytes(newline.join(lines).encode("latin-1"))
    os.replace(tmp, p)

    bounced: list[str] = []
    if verify:
        after = read(p)
        for e in want.values():
            got = after.get(e.label)
            if got is None or norm_newlines(got.header()) != norm_newlines(e.header()):
                bounced.append(e.label)

    return {
        "changed": changed,
        "added": added,
        "updated": [l for l in changed if l not in added],
        "verified": not bounced,
        "bounced": bounced,
        "backup_path": str(backup_path) if backup_path else None,
    }


def columns_from_rows(rows: list[dict]) -> list[str]:
    """Ordered, de-duped column names present across imported lead rows."""
    seen: list[str] = []
    for r in rows or []:
        for k in r:
            if k not in seen:
                seen.append(k)
    return seen
