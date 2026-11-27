"""captcha-bypass: paid HTTP vision solvers (and optional stealth browser).

HTTP-lane standalone note
-------------------------
The HTTP lane only needs the *solver* API (``get_solver`` / ``available_solvers``)
and ``Config``; those pull in **no browser**. The ``Bypass`` facade drives an
optional Playwright stealth flow and is therefore imported **lazily** (via
``__getattr__``) so that ``import captcha_bypass`` / ``from captcha_bypass.solvers
import get_solver`` works even when Playwright is not installed.
"""
from .config import Config
from .solvers import get_solver, available_solvers

__all__ = ["Bypass", "Config", "get_solver", "available_solvers"]
__version__ = "1.0.0"


def __getattr__(name):
    if name == "Bypass":
        from .bypass import Bypass  # noqa: WPS433 — optional, needs Playwright
        return Bypass
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
