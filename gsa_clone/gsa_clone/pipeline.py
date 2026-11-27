"""End-to-end glue: url -> discover -> fetch -> parse -> submit-decision -> bit.

Reproduces the documented stage machine (MASTER-SPEC §7) using only the
verified specs. Network I/O is injected so the whole flow is testable offline.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import discovery, forms, simulator, status


@dataclass
class StageResult:
    bit: int
    status_text: str
    detail: str = ""
    matched_platform: str | None = None
    candidate: str | None = None
    form_action: str | None = None


@dataclass
class Crawl:
    """Small holder so we can walk a discovered candidate chain."""

    fetcher: object  # callable(url) -> (status_code, html) | None
    max_depth: int = 3
    visited: set = field(default_factory=set)


def classify_page(html: str, url: str, fetch=None, _depth: int = 0) -> StageResult:
    """Classify one page to a single status bit, mirroring the binary flow.

    Order: discover candidate contact links on the CURRENT page; a direct
    contact page usually carries its own form, so parse the current page first
    and only follow the best candidate link if no form is present here.
    fetch(url) -> (status, html) lets us follow a discovered contact link.
    """
    disc = discovery.discover(html, url)

    # 1. does THIS page carry a submittable form?
    win = forms.winner(forms.parse(html))

    # 2. if not, follow the best discovered contact link once
    if win is None and disc.candidates and fetch is not None and _depth < 3:
        best = disc.candidates[0]
        got = fetch(best.url)
        if got:
            _code, sub_html = got
            res = classify_page(sub_html, best.url, fetch, _depth + 1)
            res.candidate = res.candidate or best.url
            return res

    # 3. no form anywhere
    if win is None:
        if not disc.candidates:
            return StageResult(status.NO_LINKS, status.render(status.NO_LINKS), "no candidate links")
        return StageResult(status.NO_FORM, status.render(status.NO_FORM), "no matching form")

    # 4. try the JS/AJAX simulator on the page that carries the form
    match = simulator.dispatch(html, url)
    if match is None:
        return StageResult(status.FAILED_JS, status.render(status.FAILED_JS),
                           "un-modelled JS form", candidate=(disc.candidates[0].url if disc.candidates else None),
                           form_action=win.action)
    return StageResult(status.FORM_FOUND, status.render(status.FORM_FOUND),
                       f"dispatched {match.platform}", matched_platform=match.platform,
                       candidate=(disc.candidates[0].url if disc.candidates else None),
                       form_action=win.action)


def status_from_predicates(predicates: list[int]) -> tuple[int, str]:
    """Thin wrapper so callers can use the assembler path too."""
    bit = status.assemble(predicates)
    return bit, status.render(bit)
