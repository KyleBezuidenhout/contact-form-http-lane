"""
Feedback loop: read GSA's export files back and advance leads.

GSA writes an export file per outcome (`export sent file`, `export failed file`,
`export filtered file`) when the matching `export ... on` is set. We tail those,
map each line back to a lead, write a `send_log`, and move the lead on.

The one genuinely unverified thing on this side is the **exact export line
format** (GSA is a Windows app and its export columns are configurable). So rather
than hard-coding a shape, the parser:

  * tries CSV/TSV/semicolon first, using the header row as the column map;
  * falls back to "find a URL anywhere in the line";
  * records the header it saw so the on-box check can confirm it.

Consumption is offset-based: we remember a byte offset per file, and only ingest
the new tail. If the file shrank (GSA rotated or truncated it) we restart from 0 —
so a rotation is a recoverable event, not a duplicate storm. A short hash of each
raw line is stored so re-reading the same line cannot double-log.
"""

from __future__ import annotations

import csv
import io
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import store

# Map GSA's own words onto our result vocabulary. Order matters: the first hit
# wins, so the more specific patterns come first.
RESULT_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\b(duplicate|dupe|already)\b", re.I), "duplicate"),
    (re.compile(r"\b(filter|skipped?|blacklist|ignore)\b", re.I), "filtered"),
    (re.compile(r"\b(captcha|captcha_unsolved|nocaptcha)\b", re.I), "captcha_unsolved"),
    (re.compile(r"\b(no ?(contact ?)?form|form not found|field_not_found|nofield)\b", re.I), "field_not_found"),
    (re.compile(r"\b(proxy|dead ?proxy|proxy_dead|no proxy)\b", re.I), "proxy_dead"),
    (re.compile(r"\b(timeout|timed ?out)\b", re.I), "timeout"),
    (re.compile(r"\b(blocked|waf|403|forbidden|cloudflare|bot)\b", re.I), "blocked_waf"),
    (re.compile(r"\b(silent|dropped|rejected)\b", re.I), "silent_drop"),
    (re.compile(r"\b(ok|success|sent|confirmed|submitted)\b", re.I), "success_confirmed"),
]

URL_RE = re.compile(r"https?://[^\s,;\"'\t<>]+", re.I)
HEADER_HINTS = ("url", "website", "site", "domain", "status", "result", "message", "time", "date")
NON_RETRYABLE = {"duplicate", "filtered"}


@dataclass
class IngestResult:
    file: str
    kind: str
    lines: int = 0
    matched: int = 0
    unmatched: int = 0
    advanced: int = 0
    completed: int = 0
    failed: int = 0
    bounced: int = 0
    skipped: int = 0
    rotated: bool = False
    header: list[str] = field(default_factory=list)
    codes: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "file": self.file, "kind": self.kind, "lines": self.lines,
            "matched": self.matched, "unmatched": self.unmatched,
            "advanced": self.advanced, "completed": self.completed,
            "failed": self.failed, "bounced": self.bounced, "skipped": self.skipped,
            "rotated": self.rotated, "header": self.header, "codes": self.codes,
        }


def classify(line: str) -> str:
    for pattern, code in RESULT_PATTERNS:
        if pattern.search(line):
            return code
    return "failed_unknown"


def extract_url(line: str, header: list[str] | None = None) -> str | None:
    if header:
        cells = _cells(line)
        for i, name in enumerate(header):
            if name.strip().lower() in ("url", "website", "site", "domain", "link") and i < len(cells):
                cell = cells[i].strip()
                if cell:
                    return cell if "://" in cell else f"http://{cell}"
    m = URL_RE.search(line)
    if m:
        return m.group(0)
    # a bare "domain.com,..." first cell
    first = _cells(line)[0].strip() if _cells(line) else ""
    if first and "." in first and " " not in first:
        return first if "://" in first else f"http://{first}"
    return None


def _cells(line: str) -> list[str]:
    delim = "\t" if "\t" in line else (";" if line.count(";") > line.count(",") else ",")
    try:
        return next(csv.reader([line], delimiter=delim), [])
    except (csv.Error, StopIteration):
        return [line]


def _looks_like_header(line: str) -> bool:
    cells = [c.strip().strip('"').lower() for c in _cells(line)]
    if not cells:
        return False
    hits = sum(1 for c in cells if c in HEADER_HINTS)
    return hits >= 2 and not URL_RE.search(line)


def read_tail(path: Path, *, cursor_key: str, reset_guard_bytes: int = 4096) -> tuple[list[str], IngestResult]:
    """
    Return only the newly-appended complete lines from `path`.

    Offset is persisted per file. A shrink means rotation/truncation -> re-read
    from 0 and flag it. Only whole lines are consumed, so a half-flushed line is
    left for the next tick.
    """
    res = IngestResult(file=str(path), kind=cursor_key)
    if not path.exists():
        return [], res

    st = path.stat()
    cur = store.cursor_get(cursor_key)
    offset = int(cur["offset"]) if cur else 0
    if cur and st.st_size == offset and offset > 0:
        # Nothing new by size — but if the file changed underneath a full tail
        # (an equal-length rewrite), treat it as a rotation. Re-reading is safe:
        # a duplicate line just re-confirms an already-confirmed log.
        if abs(float(cur.get("mtime") or 0) - st.st_mtime) > 1e-6:
            res.rotated = True
            offset = 0
    elif cur and st.st_size < offset:
        res.rotated = True
        offset = 0

    if st.st_size == offset:
        return [], res

    with path.open("rb") as fh:
        fh.seek(offset)
        chunk = fh.read()
    consumed = 0
    lines: list[str] = []
    buf = chunk.split(b"\n")
    for raw in buf[:-1]:                      # keep the last (maybe partial) piece
        consumed += len(raw) + 1
        text = raw.decode("utf-8", "replace").rstrip("\r")
        if text.strip():
            lines.append(text)
    store.cursor_set(cursor_key, offset + consumed, st.st_size, st.st_mtime)
    res.lines = len(lines)
    return lines, res


def ingest_file(campaign: dict, path: Path, kind: str) -> IngestResult:
    """Tail one export file and apply its lines to the campaign's leads."""
    cid = int(campaign["id"])
    cursor_key = f"export:{cid}:{kind}"
    lines, res = read_tail(path, cursor_key=cursor_key)
    if not lines:
        return res

    header: list[str] = []
    pending = list(lines)
    if pending and _looks_like_header(pending[0]):
        header = [c.strip() for c in _cells(pending[0])]
        res.header = header
        pending = pending[1:]
        first_seen_key = f"export_header:{cursor_key}"
        if store.state_get(first_seen_key, "") != "\u0001":
            store.state_set(first_seen_key, "\u0001")
            store.event("export_header_seen", f"{kind}: {header}", campaign_id=cid,
                        data={"file": str(path), "header": header})

    for line in pending:
        _apply_line(campaign, res, line)

    store.cursor_set(f"export_seen:{cursor_key}", 1, 0, time.time())
    return res


def _apply_line(campaign: dict, res: IngestResult, line: str) -> None:
    cid = int(campaign["id"])
    code = classify(line)
    url = extract_url(line, res.header)
    res.codes[code] = res.codes.get(code, 0) + 1

    if not url:
        res.unmatched += 1
        return
    lead = store.find_lead(cid, url=url)
    if not lead:
        res.unmatched += 1
        return
    res.matched += 1

    lid = int(lead["id"])
    log = store.log_for_lead(cid, lid)
    if log:
        store.confirm_log(int(log["id"]), code, detail=line[:400])
    else:
        # exported without us having queued it (e.g. GSA's own RF) — still record
        store.log_queue(cid, lid, step_id=None, variation_id=None, subject="", body="",
                        raw_line=line)
        logs = store.log_for_lead(cid, lid)
        if logs:
            store.confirm_log(int(logs["id"]), code, detail=line[:400])

    _advance(campaign, lead, code, raw_line=line, res=res)


def _advance(campaign: dict, lead: dict, code: str, *, raw_line: str, res: IngestResult) -> None:
    """Move a lead on based on an outcome. A success advances the sequence."""
    cid = int(campaign["id"])
    lid = int(lead["id"])
    attempts = int(lead.get("attempts") or 0) + 1

    if code in NON_RETRYABLE:
        store.set_lead_status(lid, "skipped", bump_attempts=False, last_send_at=time.time())
        res.skipped += 1
        return

    if code == "success_confirmed":
        # Single message per lead: success is terminal (no follow-up step).
        store.set_lead_status(lid, "sent", bump_attempts=True, last_send_at=time.time())
        res.completed += 1
        store.event("lead_completed", lead["url"], campaign_id=cid, data={"lead_id": lid})
        return

    # a failure: retry if budget remains, else mark failed (hard rejects
    # count as terminal failures too — the panel has no separate bounced status)
    max_attempts = int(campaign.get("max_attempts") or 3)
    retry_ok = bool(campaign.get("retry_failed", 1))
    if code == "bounced" or (not retry_ok):
        store.set_lead_status(lid, "failed", bump_attempts=True, last_send_at=time.time())
        if code == "bounced":
            res.bounced += 1
        else:
            res.failed += 1
        return
    if attempts >= max_attempts:
        store.set_lead_status(lid, "failed", bump_attempts=True, last_send_at=time.time())
        res.failed += 1
        store.event("lead_failed", f"{lead['url']} after {attempts} attempts", campaign_id=cid,
                    data={"lead_id": lid, "code": code, "line": raw_line[:300]})
        return
    backoff = min(3600, 60 * attempts)
    store.set_lead_status(lid, "pending", next_due_at=time.time() + backoff,
                          bump_attempts=True, last_send_at=time.time())
    res.failed += 1


def reconcile(campaign: dict) -> list[IngestResult]:
    """Ingest every configured export file for a campaign."""
    out: list[IngestResult] = []
    for kind, key in (("sent", "sent_export"), ("failed", "failed_export"),
                      ("filtered", "filtered_export")):
        raw = campaign.get(key)
        if not raw:
            continue
        p = Path(str(raw))
        if not p.exists():
            continue
        res = ingest_file(campaign, p, kind)
        if res.lines:
            out.append(res)
    return out


def reset_cursors(campaign_id: int) -> int:
    """Forget export offsets (used by 're-read from the start')."""
    n = 0
    for r in store.q("SELECT key FROM cursors WHERE key LIKE ?", (f"export:%{campaign_id}:%",)):
        n += 1
    for r in store.q("SELECT key FROM cursors"):
        if str(r["key"]).startswith(f"export:{campaign_id}:"):
            store.cursor_set(r["key"], 0, 0, 0.0)
    return n
