"""Per-URL result status model — the exact bitmask the binary uses.

Proven from ``spec/status-bitmask.json`` (renderer FUN_007a625c, assembler
FUN_007ba590, ready table FUN_007b63a8, export FUN_007bc335). Exactly one bit
is set per row at a time; the renderer tests low-to-high and first hit wins.
"""

from __future__ import annotations

from . import specs

# --- result bits (values are the ONLY thing not read from the spec: the spec
# stores them under render.test_order[].value; we build both from there) ---

_SPEC = specs.load("status-bitmask")

# ordered low-to-high exactly as the binary tests them
_RENDER_ORDER = sorted(_SPEC["render"]["test_order"], key=lambda r: r["value"])


class Status:
    """Bitmask constants, mirrored from the spec."""

    BUSY = 0x001
    FAILED = 0x002
    NO_LINKS = 0x004
    NO_FORM = 0x008
    FILTERED = 0x010
    NONE = 0x020  # export-filter only
    FORM_FOUND = 0x040
    SENT = 0x080
    FAILED_JS = 0x100

    ALL = BUSY | FAILED | NO_LINKS | NO_FORM | FILTERED | NONE | FORM_FOUND | SENT | FAILED_JS


# module-level mirrors so callers can use ``status.SENT`` directly
BUSY = Status.BUSY
FAILED = Status.FAILED
NO_LINKS = Status.NO_LINKS
NO_FORM = Status.NO_FORM
FILTERED = Status.FILTERED
NONE = Status.NONE
FORM_FOUND = Status.FORM_FOUND
SENT = Status.SENT
FAILED_JS = Status.FAILED_JS


def render(code: int) -> str:
    """Reproduce FUN_007a625c: code -> human status string.

    ``code == 0`` -> empty string (mirrors the string_clear path). A nonzero
    mask with no known bit -> the spec fallthrough "N/A".
    """
    if code == 0:
        return ""
    for row in _RENDER_ORDER:
        if code & row["value"]:
            return row["string"]
    return _SPEC["render"]["fallthrough"]["string"]


# predicates in the exact order FUN_007ba590 tests them (first > 0 wins)
_PREDICATE_BITS = [r["returns"] for r in _SPEC["assemble"]["predicate_order"]]


def assemble(predicates: list[int]) -> int:
    """Reproduce FUN_007ba590: ordered predicate results -> exactly one bit.

    ``predicates`` is a list of integers in the spec's predicate order
    (index 1 == sent/success first). The first value > 0 wins; all zero -> 0x00.
    """
    for value, bit in zip(predicates, _PREDICATE_BITS):
        if value and value > 0:
            return int(bit, 16) if isinstance(bit, str) else int(bit)
    return 0x00


def pre_send_ready(token: str) -> str:
    """Reproduce FUN_007b63a8: '~X' token -> pre-send ready string.

    Input must be length 2 and start with '~'; the second char must be a digit
    in 0x30..0x30+0x3f. Anything else is echoed unchanged.
    """
    table = _SPEC["pre_send_ready"]["table"]
    if len(token) == 2 and token[0] == "~":
        idx = ord(token[1]) - 0x30
        if 0 <= idx <= 0x3F:
            key = f"~{token[1]}"
            if key in table:
                return table[key]
    return token


def export_matches(export_mask: int, row_code: int) -> bool:
    """A row is exported iff any of its set bits is in the export mask."""
    return bool(export_mask & row_code)


def export_checkbox_value(label: str) -> int:
    for cb in _SPEC["export_filter_bits"]["checkboxes"]:
        if cb["label"] == label:
            return int(cb["value"], 16)
    raise KeyError(label)


def export_format_for(index: int) -> dict:
    """Reproduce FUN_007bc335 jump table: combo index -> (ext, mode)."""
    ef = _SPEC["export_formats"]
    exts = ef["extensions"]
    if 0 <= index < len(exts) - 1:
        ext = exts[index]
    else:
        return {"index": index, "ext": None, "mode": ef["emitted_types"]["default"], "default": True}
    modes = ef["emitted_types"]
    if index in modes["csv_mode"]:
        mode = "csv"
    elif index in modes["txt_mode"]:
        mode = "txt"
    elif index in modes["wcf_mode"]:
        mode = "wcf"
    else:
        mode = "default"
    return {"index": index, "ext": ext, "mode": mode, "default": False}
