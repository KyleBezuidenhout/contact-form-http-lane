"""gsa_clone — a 1:1 reimplementation of the GSA Website Contact engine.

Every behaviour here is derived ONLY from the verified spec artefacts in
``gsa_extract/spec/*.json`` (which themselves cite raw-binary VAs/offsets and
pass ``verify_decompiled.py``). Nothing is invented: where the binary left a
value unset the spec says so and we mirror it.

Layout:
    specs.py     — load + validate the JSON specs (single source of truth)
    status.py    — status bitmask render/assemble/pre-send/export
    discovery.py — contact-link discovery, scoring, asset filter, URL normalise
    forms.py     — HTML form parser, field-precedence winner rule, value fill
    simulator.py — platform AJAX simulator dispatch + token lifters
    proxy.py     — proxy timing clamps, rotation seed, validator
    pipeline.py  — glue: url -> discover -> fetch -> parse -> submit -> status
    wire.py      — HTTP client behaviour (headers, encodings, proxy, transport)
    submit.py    — build the outgoing submit request (encodings, captcha fields)
    sender.py    — live: url -> find form -> submit -> status bit
"""

from . import specs  # noqa: F401
from . import (  # noqa: F401
    discovery, forms, geo_pool, pipeline, proxy, sender, simulator, status, submit, wire,
)

__all__ = ["specs", "status", "discovery", "forms", "simulator", "proxy",
           "pipeline", "wire", "submit", "sender", "geo_pool"]
__version__ = "0.1.0"
