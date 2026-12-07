"""
Unit tests for the settings the service starts with.
"""

import pytest
from pydantic import ValidationError

from app.config import Settings


def test_settings_load_without_the_listing_endpoint(monkeypatch):
    """Settings load without BACKEND_APPROVED_TASKS_ENDPOINT."""
    monkeypatch.delenv("BACKEND_APPROVED_TASKS_ENDPOINT", raising=False)

    settings = Settings(_env_file=None)

    assert not hasattr(settings, "backend_approved_tasks_endpoint")


def test_claim_poll_defaults_to_a_minute(monkeypatch):
    """The arbiter asks for a claim once a minute unless told otherwise."""
    monkeypatch.delenv("CLAIM_POLL_SECONDS", raising=False)

    assert Settings(_env_file=None).claim_poll_seconds == 60


@pytest.mark.parametrize("seconds", ["1", "inf", "86400"])
def test_claim_poll_outside_its_bounds_is_refused(monkeypatch, seconds):
    """A poll faster than the backend's claim limit, or one that never comes, does not load."""
    monkeypatch.setenv("CLAIM_POLL_SECONDS", seconds)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)
