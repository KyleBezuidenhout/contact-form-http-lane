"""
Message renderer: turns a (lead, step, variation) into final plain text.

This is the piece that makes the panel a control plane rather than a passthrough.
GSA can only do its own literal `%macros%` and a blunt `{a|b|c}`; the panel does
the sequencing-grade work — variable fallbacks, snippet includes,
weighted variation picks — and hands GSA text that is already finished.

Resolution order (deliberate, each step is safe against the next):

    1. snippets      {{>name}}                     -> snippet body
    2. variables     {{token}}, {{token|fallback}} -> lead data / static values
    3. csv columns   %csv-Header%, %Header%        -> the row's cell (GSA-compatible)
    4. spintax       {a|b|c}                       -> one alternative

Snippets first means a snippet may itself contain tokens. Spintax last means a
variable *value* may contain spintax. `{{ }}` is gone before spintax runs, so the
double braces never collide with spintax's single braces.

Determinism: the spintax seed is derived from (lead, step, variation), so a
re-render of the same lead+step produces identical text — which matters when the
buffer is rebuilt after a restart, and when a split test demands a fixed spin seed.

GSA-native macros that we do not own (`%domain%`, `%url%`, `%mail_from_name%`, …)
are left **verbatim** for GSA to fill at send time. Known columns are resolved.
"""

from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

# `{{>snippet}}`, `{{token}}`, `{{token|fallback}}`
_SNIPPET_RE = re.compile(r"\{\{\s*>\s*([A-Za-z0-9_. -]+?)\s*\}\}")
_TOKEN_RE = re.compile(r"\{\{\s*([A-Za-z0-9_. -]+?)\s*(?:\|(.*?))?\s*\}\}", re.DOTALL)
_CSV_RE = re.compile(r"%csv-([^%]+)%", re.IGNORECASE)
_COL_RE = re.compile(r"%([A-Za-z][A-Za-z0-9_. -]*)%")

MAX_PASSES = 6

# Day/date tokens (`{{date}}`, `{{day_of_week}}`, …) were removed: they are
# evaluated at QUEUE time, and the buffer can hold rows across day boundaries,
# so a baked date can be wrong by the time GSA submits the row. They now
# surface in the `missing` list like any unsourced token — visible, never stale.


class RenderError(Exception):
    pass


@dataclass
class Rendered:
    subject: str = ""
    body: str = ""
    variation_id: int | None = None
    step_id: int | None = None
    missing: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "subject": self.subject,
            "body": self.body,
            "variation_id": self.variation_id,
            "step_id": self.step_id,
            "missing": self.missing,
        }


# --------------------------------------------------------------------------
# spintax
# --------------------------------------------------------------------------
def _split_top_level(alt: str, sep: str = "|") -> list[str]:
    """Split on `sep` only at brace depth 0 (so nested spintax survives)."""
    parts, depth, cur, i = [], 0, [], 0
    while i < len(alt):
        ch = alt[i]
        if ch == "\\" and i + 1 < len(alt):
            cur.append(alt[i:i + 2]); i += 2; continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(cur)); cur = []; i += 1; continue
        cur.append(ch)
        i += 1
    parts.append("".join(cur))
    return parts


def _unescape(s: str) -> str:
    return s.replace("\\{", "{").replace("\\}", "}").replace("\\|", "|").replace("\\\\", "\\")


def spin(text: str, rng: random.Random, *, depth: int = 0) -> str:
    """Resolve `{a|b|c}` (nested-safe) to one alternative using `rng`."""
    if depth > 32 or "{" not in text:
        return _unescape(text)
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            out.append(text[i:i + 2]); i += 2; continue
        if ch == "{":
            depth_i, j = 1, i + 1
            while j < n and depth_i:
                if text[j] == "\\":
                    j += 2; continue
                if text[j] == "{":
                    depth_i += 1
                elif text[j] == "}":
                    depth_i -= 1
                j += 1
            if depth_i:                       # unbalanced: literal
                out.append(text[i:]); break
            inner = text[i + 1:j - 1]
            opts = _split_top_level(inner)
            pick = opts[rng.randrange(len(opts))] if opts else ""
            out.append(spin(pick, rng, depth=depth + 1))
            i = j
        else:
            out.append(ch)
            i += 1
    return _unescape("".join(out))


def seed_for(*parts: Any) -> int:
    h = hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return int(h[:12], 16)


# --------------------------------------------------------------------------
# context
# --------------------------------------------------------------------------
def _norm_key(name: Any) -> str:
    """A column header as a token key: lower-cased, non-alphanumerics to `_`."""
    return re.sub(r"[^A-Za-z0-9_]+", "_", str(name)).strip("_").lower()


def build_context(lead_row: Mapping[str, Any] | None, data: Mapping[str, str] | None,
                  tz_name: str = "UTC", ts: float | None = None) -> dict[str, str]:
    """
    Flatten lead + its mapped data into a case-insensitive token map.

    Also exposes convenience aliases (`url`, `domain`, `first_name`, `last_name`,
    `company`) derived from the column data, so a template can use a friendly
    token without the operator naming a custom var for it.
    """
    ctx: dict[str, str] = {}
    if lead_row:
        ctx["url"] = str(lead_row.get("url") or "")
        ctx["id"] = str(lead_row.get("id") or "")
    for k, v in (data or {}).items():
        val = "" if v is None else str(v)
        ctx[str(k)] = val
        ctx[_norm_key(k)] = val
    url = ctx.get("url", "")
    if url:
        host = re.sub(r"^https?://", "", url).split("/")[0]
        ctx.setdefault("domain", host)
        ctx.setdefault("host", host)
        ctx.setdefault("website", url)
    # Alias on the NORMALISED key, so a `Company Name` column reaches
    # `%company%` — matching on the spaced source ("company name") never hit a
    # header, which lands in the map as "Company Name"/"company_name".
    for src, dst in (("first name", "first_name"), ("firstname", "first_name"),
                     ("last name", "last_name"), ("lastname", "last_name"),
                     ("company name", "company"), ("business", "company"),
                     ("email", "email")):
        key = _norm_key(src)
        if dst not in ctx and ctx.get(key):
            ctx[dst] = ctx[key]
    return ctx


def _lookup(ctx: Mapping[str, str], token: str) -> str | None:
    if token in ctx:
        return ctx[token]
    key = token.strip()
    if key in ctx:
        return ctx[key]
    lowered = key.lower()
    for k, v in ctx.items():
        if k.lower() == lowered:
            return v
    underscored = re.sub(r"[^A-Za-z0-9_]+", "_", key).strip("_").lower()
    for k, v in ctx.items():
        if re.sub(r"[^A-Za-z0-9_]+", "_", k).strip("_").lower() == underscored:
            return v
    return None


# --------------------------------------------------------------------------
# render
# --------------------------------------------------------------------------
def render_body(text: str, ctx: Mapping[str, str], rng: random.Random,
                *, snippets: Mapping[str, str] | None = None,
                resolve_columns: bool = True) -> tuple[str, list[str]]:
    """
    Resolve one template string. Returns (text, missing_tokens).

    `missing_tokens` is what the UI surfaces as "this token has no data source",
    so an unstuffed template is visible rather than silently blank.
    """
    snippets = snippets or {}
    missing: list[str] = []
    out = text or ""

    # 1 + 2: snippets then variables, iterated so a snippet may contain tokens.
    for _ in range(MAX_PASSES):
        before = out
        out = _SNIPPET_RE.sub(lambda m: snippets.get(m.group(1), ""), out)
        out = _TOKEN_RE.sub(lambda m: _resolve_token(m, ctx, missing), out)
        if out == before:
            break

    # 3: columns GSA would otherwise fill. A known column resolves to its cell;
    #    an unknown one is left exactly as it was (`%csv-Foo%` stays
    #    `%csv-Foo%`) so GSA's own macro survives for it to fill at send time.
    if resolve_columns:
        out = _CSV_RE.sub(lambda m: _column(m.group(0), m.group(1), ctx), out)
        out = _COL_RE.sub(lambda m: _column(m.group(0), m.group(1), ctx), out)

    # 4: spintax last, so values may contain spintax.
    out = spin(out, rng)
    return out, missing


def _resolve_token(match: re.Match, ctx: Mapping[str, str], missing: list[str]) -> str:
    token = match.group(1).strip()
    fallback = match.group(2)
    val = _lookup(ctx, token)
    if val not in (None, ""):
        return val
    if fallback is not None:
        # a fallback may itself reference a token
        inner = fallback
        for _ in range(MAX_PASSES):
            new = _TOKEN_RE.sub(lambda m: _resolve_token(m, ctx, missing), inner)
            if new == inner:
                break
            inner = new
        return inner
    if _lookup(ctx, token) is None:
        missing.append(token)
    return val if val is not None else ""


def _column(full: str, name: str, ctx: Mapping[str, str]) -> str:
    """Resolve a `%column%` macro if we know the column; else leave it verbatim."""
    val = _lookup(ctx, name)
    return val if val is not None else full


def pick_for_ordinal(variations: list[dict], ordinal: int | None) -> dict | None:
    """
    Weighted round-robin over the enabled variations, keyed by import order.

    Lead #0 gets the first, #1 the second, #2 the third, #3 wraps to the first…
    So N leads split evenly across the enabled variations (weight w = w slices
    in the cycle). Deterministic: re-rendering the same lead after a restart
    picks the exact same variation, which is what keeps re-queued rows from
    double-sending different text.
    """
    live = [v for v in variations if v.get("enabled", 1)]
    if not live:
        live = list(variations)
    if not live:
        return None
    o = int(ordinal or 0)
    if o < 0:
        o = 0
    cycle: list[dict] = []
    for v in live:
        cycle.extend([v] * max(1, int(v.get("weight") or 1)))
    return cycle[o % len(cycle)]


def render(*, lead: Mapping[str, Any] | None, data: Mapping[str, str] | None,
           variations: list[dict],
           tz_name: str = "UTC", ts: float | None = None,
           variation: Mapping[str, Any] | None = None,
           snippets: Mapping[str, str] | None = None,
           ordinal: int | None = None) -> Rendered:
    """
    Render the (single) campaign message for one lead.

    Either pass `variation` (forced — the preview editor does this while a tab
    is dirty/unselected) or let the import-order round-robin pick one by
    `ordinal`. No fallbacks of any kind: the variations ARE the copy, and an
    empty pick is an empty message — the panel's start/tick blocks are what
    stop a send with no copy.
    """
    rng = random.Random(seed_for(lead.get("id") if lead else "x",
                                 "_".join(str(v.get("id")) for v in variations)))
    chosen = variation
    if chosen is None and variations:
        chosen = pick_for_ordinal(variations, ordinal)

    tpl_subj = (chosen or {}).get("subject_tpl") or ""
    tpl_body = (chosen or {}).get("body_tpl") or ""
    ctx = build_context(lead, data, tz_name, ts)
    # Subject FIRST: when it is empty it draws nothing off `rng`, so a
    # subject-less variation renders its body bit-identically to before.
    subject, miss_s = render_body(tpl_subj, ctx, rng, snippets=snippets)
    body, miss_b = render_body(tpl_body, ctx, rng, snippets=snippets)

    return Rendered(
        subject=subject.strip(),
        body=body.strip(),
        variation_id=int(chosen["id"]) if chosen and chosen.get("id") is not None else None,
        step_id=None,
        missing=sorted(set(miss_b) | set(miss_s)),
    )


def used_tokens(text: str) -> dict[str, list[str]]:
    """Tokens/vars a template references — drives the UI's 'unstuffed' warnings."""
    return {
        "tokens": sorted({m.group(1).strip() for m in _TOKEN_RE.finditer(text or "")}),
        "snippets": sorted({m.group(1).strip() for m in _SNIPPET_RE.finditer(text or "")}),
        "columns": sorted({m.group(1).strip() for m in _CSV_RE.finditer(text or "")}),
    }
