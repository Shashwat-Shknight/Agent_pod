"""Unit tests run against the local JSON backend so they never touch the shared database.

Snowflake integration tests opt in explicitly (see test_snowflake_integration.py).
"""

import os

import pytest

from app.db import settings

os.environ["STORAGE_BACKEND"] = "json"
# Unit tests price from the 2025 chargemaster; the 2026 charge sheet has its own tests.
os.environ.setdefault("CHARGE_SHEET", "off")
settings.reset_cache()


@pytest.fixture(autouse=True)
def _json_backend(monkeypatch):
    monkeypatch.setenv("STORAGE_BACKEND", "json")
    settings.reset_cache()
    # Unit tests exercise the Coforge client; a developer's personal GROK_API_KEY in .env must not reroute them.
    from app import llm_client

    monkeypatch.setattr(llm_client, "_grok_settings", lambda: None)
    yield
    settings.reset_cache()


@pytest.fixture(autouse=True)
def _rcm_ledger(tmp_path, monkeypatch):
    """Each test writes its RCM ledger to a private file, and the simulated payer pays per contract."""
    monkeypatch.setenv("RCM_LEDGER_PATH", str(tmp_path / "rcm_ledger.jsonl"))
    monkeypatch.delenv("PAYER_SIMULATION", raising=False)
    yield
