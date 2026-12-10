"""Smoke test: every dashboard view renders without errors on a seeded database."""

import os

import pytest

from tests.conftest import TEST_DB
from tests.test_phase2 import test_signals_run_and_alerts_to_discord as seed


@pytest.mark.parametrize("page", ["Movers", "Card", "Legends", "Review", "Alerts and health"])
def test_view_renders(conn, http, page, monkeypatch):
    AppTest = pytest.importorskip("streamlit.testing.v1").AppTest
    seed(conn, http)
    monkeypatch.setenv("DATABASE_URL", TEST_DB)
    at = AppTest.from_file(os.path.join(os.path.dirname(__file__), "..", "src", "rbt", "dashboard", "app.py"), default_timeout=60)
    at.run()
    at.sidebar.radio[0].set_value(page).run()
    assert not at.exception, [e.value for e in at.exception]
