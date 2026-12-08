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


def test_judging_timeout_defaults_to_three_hours(monkeypatch):
    """A judging run is given three hours unless told otherwise."""
    monkeypatch.delenv("JUDGING_TIMEOUT_SECONDS", raising=False)

    assert Settings(_env_file=None).judging_timeout_seconds == 10800


def test_judging_timeout_is_read_from_the_environment(monkeypatch):
    """JUDGING_TIMEOUT_SECONDS sets the limit."""
    monkeypatch.setenv("JUDGING_TIMEOUT_SECONDS", "600")

    assert Settings(_env_file=None).judging_timeout_seconds == 600


@pytest.mark.parametrize("seconds", ["0", "-1"])
def test_judging_timeout_must_be_positive(monkeypatch, seconds):
    """A limit that every run would pass at once does not load."""
    monkeypatch.setenv("JUDGING_TIMEOUT_SECONDS", seconds)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize("seconds", ["inf", "86401"])
def test_judging_timeout_is_at_most_a_day(monkeypatch, seconds):
    """A limit that never comes, or comes after a day, does not load."""
    monkeypatch.setenv("JUDGING_TIMEOUT_SECONDS", seconds)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_archive_cap_defaults_to_the_backends(monkeypatch):
    """The arbiter downloads an archive up to the backend's own default cap, 200 MiB."""
    monkeypatch.delenv("ARCHIVE_MAX_BYTES", raising=False)

    assert Settings(_env_file=None).archive_max_bytes == 200 * 1024 * 1024


def test_archive_cap_is_read_from_the_environment(monkeypatch):
    """ARCHIVE_MAX_BYTES sets the cap."""
    monkeypatch.setenv("ARCHIVE_MAX_BYTES", "1024")

    assert Settings(_env_file=None).archive_max_bytes == 1024


@pytest.mark.parametrize("size", ["0", "-1"])
def test_archive_cap_must_be_positive(monkeypatch, size):
    """A cap that refuses every archive does not load."""
    monkeypatch.setenv("ARCHIVE_MAX_BYTES", size)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)
