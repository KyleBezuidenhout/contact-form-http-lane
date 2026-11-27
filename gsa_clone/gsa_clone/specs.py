"""Load + validate the verified JSON specs. Single source of truth.

The engine never hard-codes behaviour that lives in a spec; it reads the spec.
Specs live in ``gsa_extract/spec`` (override with ``GSA_SPEC_DIR``).
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

_PKG = Path(__file__).resolve().parent
_DEFAULT_SPEC_DIR = (_PKG.parent.parent / "gsa_extract" / "spec")
SPEC_DIR = Path(os.environ.get("GSA_SPEC_DIR", _DEFAULT_SPEC_DIR))

# quote characters used by Delphi's BitBtn defaults; kept for fidelity
_KNOWN = {
    "status-bitmask": ["render", "assemble", "pre_send_ready", "export_filter_bits", "export_formats"],
    "contact-discovery": ["asset_filter", "scorer", "dedup", "crawl_driver", "url_normaliser"],
    "form-parse": ["parser", "fill", "input_type_enum", "geo_source_enum", "captcha_field_names"],
    "simulator-dispatch": ["prepass", "dispatch_order", "captcha_response_fields", "hard_fail"],
    "proxy-timing": ["timing_loader", "rotation_seed", "proxy_validator"],
}


def spec_path(name: str) -> Path:
    return SPEC_DIR / f"{name}.json"


@lru_cache(maxsize=None)
def load(name: str) -> dict:
    """Load a spec by stem (e.g. "status-bitmask"). Raises if missing."""
    p = spec_path(name)
    if not p.exists():
        raise FileNotFoundError(f"spec not found: {p}")
    with p.open() as fh:
        data = json.load(fh)
    data.setdefault("_name", name)
    return data


def provenance_ok(name: str, data: dict) -> bool:
    """The status/proxy/discovery specs carry an image sha256 we can echo."""
    return bool(data.get("sha256"))


def expected_spec_sha256() -> str:
    """The single image every spec was extracted from (matches the live install)."""
    return "1ed16a54164bc5156671b5c808aefe14a00a4b5fbb62d4def167476a0448ac49"


@lru_cache(maxsize=None)
def load_ident_table(kind: str) -> list[str]:
    """Load a shipped ident contact table (kind: 'url' | 'anchor').

    Source: ``gsa_extract/ident/patterns.txt`` — a tab-separated
    ``<label>\\t<token>`` dump of the shipped ident dictionaries (url=112,
    anchor=240 for the contact tables). Tokens are matched case-insensitively.
    """
    if kind not in ("url", "anchor"):
        raise ValueError("kind must be 'url' or 'anchor'")
    path = SPEC_DIR.parent / "ident" / "patterns.txt"
    if not path.exists():
        return []
    wanted = f"contact {kind}"
    out: list[str] = []
    for raw in path.read_text(errors="ignore").splitlines():
        if not raw:
            continue
        cols = raw.split("\t")
        if len(cols) >= 2 and cols[0] == wanted:
            tok = cols[1].strip()
            if tok:
                out.append(tok)
    return out
