"""Panel-side alias for the clone's geo_pool (single implementation lives in
``gsa_clone/gsa_clone/geo_pool.py`` next to its data pools).

Kept as a re-export so the panel and the HTTP engine always agree on the exact
random-identity behaviour.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent / "gsa_clone"  # dir holding the gsa_clone package
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from gsa_clone.geo_pool import (  # noqa: E402,F401
    Person,
    person_for,
    make_subject,
)

__all__ = ["Person", "person_for", "make_subject"]
