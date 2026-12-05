"""Task B — the typed sub-reason map is frozen and matches the classifier.

Pins gsa_clone.sender.typed_reason_for to the frozen table in
reference_test/TYPED-REASONS.md so a code edit can't silently drift from the spec.
Reads the real campaign-6 detail strings (the exact ones the live run produced).
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gsa_clone import sender  # noqa: E402

DOC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "reference_test", "TYPED-REASONS.md")


# (detail, expected typed reason) — the real sub-causes from campaign 6.
CASES = [
    ("no matching form", "no_form"),
    ("no matching form (widget: search)", "no_form"),
    ("un-modelled JS form, no action", "no_form"),
    ("submit http 403", "waf_403"),
    ("fetch http 403", "fetch_403"),
    ("prescreen dead_domain: [Errno 8] nodename nor servname provided", "dead_domain"),
    ("prescreen unreachable: http 404", "endpoint_404"),
    ("fetch failed: connection timed out", "timeout"),
    ("submit http 429", "waf_403"),
    ("submit http 404", "endpoint_404"),
    ("submit http 405", "endpoint_404"),
    ("submit http 400", "validation_reject"),
    ("submit http 422", "http_422"),
    ("submit http 200; json ok=false", "validation_reject"),
    ("submit http 200; json status=spam", "json_reject"),
    ("submit http 200; json status=validation_failed", "validation_reject"),
    ("submit http 200; json status=mail_failed", "json_reject"),
    ("submit http 200; reject marker: 'anti-spam by cleantalk'", "validation_reject"),
    ("submit http 401", "contract_401"),
    ("submit http 419", "contract_401"),
    ("submit http 423", "contract_401"),
    ("submit http 500", "transient_5xx"),
    ("submit http 503", "transient_5xx"),
    ("submit failed: connection reset", "transient_5xx"),
    ("", "other"),
]


def test_classifier_matches_frozen_cases():
    for detail, want in CASES:
        got = sender.typed_reason_for("failed_unknown", detail, None)
        assert got == want, f"{detail!r}: got {got!r}, want {want!r}"


def test_field_not_found_maps_too():
    # the same detail must classify identically whether it arrived as
    # failed_unknown OR field_not_found (map both codes at origin).
    for detail, want in CASES:
        for code in ("failed_unknown", "field_not_found"):
            assert sender.typed_reason_for(code, detail, None) == want


def test_typed_stamped_on_failure_not_on_success():
    from gsa_clone import status
    f = sender._verdict("https://x", status.FAILED, "submit http 403")
    assert f.typed_reason == "waf_403"
    s = sender.SendResult(url="u", bit=status.SENT, status_text="Sent", detail="ok")
    assert sender._typed(s).typed_reason is None


def test_doc_and_code_agree():
    """Every typed reason the classifier can emit appears in the frozen doc."""
    emitted = {name for name, _ in sender.TYPED_REASON_RULES} | {"other"}
    with open(DOC, encoding="utf-8") as fh:
        doc = fh.read()
    for name in emitted:
        assert f"`{name}`" in doc, f"typed reason {name!r} missing from TYPED-REASONS.md"


def _store_path():
    """Locate store.py in either layout: Mac mirror (pc_mirror/) or PC (gsa_wrap/)."""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for cand in (os.path.join(root, "pc_mirror", "store.py"),
                 os.path.join(root, "gsa_wrap", "store.py")):
        if os.path.exists(cand):
            return cand
    raise FileNotFoundError("store.py not found in pc_mirror/ or gsa_wrap/")


def test_new_codes_in_result_codes():
    """Every typed reason is a valid store.RESULT_CODES value (confirm_log guards)."""
    src = open(_store_path(), encoding="utf-8").read()
    block = src[src.index("RESULT_CODES = ("):]
    block = block[:block.index("\n)")]
    codes = set(re.findall(r'"([a-z0-9_]+)"', block))
    for name in (n for n, _ in sender.TYPED_REASON_RULES):
        assert name in codes, f"{name!r} not in RESULT_CODES"
    assert "no_form" in codes and "waf_403" in codes


if __name__ == "__main__":
    test_classifier_matches_frozen_cases()
    test_field_not_found_maps_too()
    test_typed_stamped_on_failure_not_on_success()
    test_doc_and_code_agree()
    test_new_codes_in_result_codes()
    print("ok")
