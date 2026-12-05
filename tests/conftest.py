"""Repo-root test bootstrap: `gsa_wrap` importable, DB isolated per session.

Run: ``python3 -m pytest tests gsa_clone/tests -q`` from the repo root.
"""

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "gsa_clone")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """Every test gets its own SQLite file; nothing touches ./data."""
    monkeypatch.setenv("PANEL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PANEL_DB_PATH", str(tmp_path / "data" / "panel.db"))
    from gsa_wrap import store
    store.close()
    store.migrate()
    yield store
    store.close()


@pytest.fixture
def campaign(_isolated_db):
    return _isolated_db.create_campaign(name="t")
