"""
Settings and model lists for the live LiteLLM tests.

The live tests run only when the environment (or .env, which app.config loads into it) holds
real, well-formed LiteLLM settings; otherwise they are skipped with the reason. The models they
cover are the configured ones plus a list of other models the arbiter is expected to run with.
"""

import os
import re
from urllib.parse import urlparse

import httpx

from app.config import Settings, config
from app.core.litellm_client import LITELLM_API_KEY_HEADER

# Other models each stage is checked against, besides the configured and the default one. A
# model the LiteLLM server does not serve is skipped; set LITELLM_LIVE_EVALUATION_MODELS or
# LITELLM_LIVE_DEDUPLICATION_MODELS (comma-separated) to check a different list.
EXTRA_EVALUATION_MODELS = [
    "anthropic/claude-opus-4-8",
    "anthropic/claude-opus-5",
    "anthropic/claude-opus-5-5",
    "anthropic/claude-sonnet-5-5",
]
EXTRA_DEDUPLICATION_MODELS = [
    "gemini/gemini-3.8-flash",
    "gemini/gemini-4-neon",
]

# Hosts under these top-level domains never resolve (RFC 2606), so a URL using one is a
# placeholder, like CI's http://litellm.test.
_PLACEHOLDER_TLDS = (".test", ".example", ".invalid")
_MODEL_KEY = re.compile(r"^[\w.-]+/[\w.:-]+$")
_THINKING_LEVELS = {"minimal", "low", "medium", "high"}


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _check_number(name: str, low: float, high: float | None, integer: bool) -> str | None:
    """Describe why the optional numeric variable `name` is invalid, or None if unset or valid."""
    raw = _env(name)
    if not raw:
        return None
    try:
        value = int(raw) if integer else float(raw)
    except ValueError:
        return f"{name}={raw!r} is not a number"
    if value < low or (high is not None and value > high):
        return f"{name}={raw!r} is outside [{low}, {high if high is not None else 'inf'}]"
    return None


def live_settings_problems() -> list[str]:
    """List what keeps the live tests from running: missing, placeholder or malformed settings."""
    problems = []

    url = _env("LITELLM_SERVER_URL")
    parsed = urlparse(url)
    if not url:
        problems.append("LITELLM_SERVER_URL is not set")
    elif parsed.scheme not in {"http", "https"} or not parsed.hostname:
        problems.append(f"LITELLM_SERVER_URL={url!r} is not an http(s) URL")
    elif parsed.hostname.endswith(_PLACEHOLDER_TLDS):
        problems.append(f"LITELLM_SERVER_URL={url!r} is a placeholder")

    key = _env("LITELLM_API_KEY")
    if not key:
        problems.append("LITELLM_API_KEY is not set")
    elif any(c.isspace() for c in key) or "..." in key:
        problems.append("LITELLM_API_KEY is malformed")

    for name in ("EVALUATION_MODEL", "DEDUPLICATION_MODEL"):
        model = _env(name)
        if not model:
            problems.append(f"{name} is not set")
        elif not _MODEL_KEY.match(model):
            problems.append(f"{name}={model!r} is not a <provider>/<model> LiteLLM key")

    thinking_level = _env("DEDUPLICATION_THINKING_LEVEL")
    if thinking_level and thinking_level not in _THINKING_LEVELS:
        problems.append(
            f"DEDUPLICATION_THINKING_LEVEL={thinking_level!r} is not one of "
            f"{sorted(_THINKING_LEVELS)}"
        )

    for problem in (
        _check_number("EVALUATION_MAX_TOKENS", 1, None, integer=True),
        _check_number("DEDUPLICATION_MAX_TOKENS", 1, None, integer=True),
        _check_number("EVALUATION_TEMPERATURE", 0.0, 1.0, integer=False),
        _check_number("DEDUPLICATION_TEMPERATURE", 0.0, 2.0, integer=False),
    ):
        if problem:
            problems.append(problem)

    return problems


def _models(configured: str, default: str, override_variable: str, extra: list[str]) -> list[str]:
    """The configured model, the default one and the extra ones, in that order, without repeats."""
    override = _env(override_variable)
    if override:
        extra = [m.strip() for m in override.split(",") if m.strip()]
    return list(dict.fromkeys([configured, default, *extra]))


def evaluation_models() -> list[str]:
    """The evaluation models the live tests cover."""
    return _models(
        config.evaluation_model,
        Settings.model_fields["evaluation_model"].default,
        "LITELLM_LIVE_EVALUATION_MODELS",
        EXTRA_EVALUATION_MODELS,
    )


def deduplication_models() -> list[str]:
    """The deduplication models the live tests cover."""
    return _models(
        config.deduplication_model,
        Settings.model_fields["deduplication_model"].default,
        "LITELLM_LIVE_DEDUPLICATION_MODELS",
        EXTRA_DEDUPLICATION_MODELS,
    )


def fetch_served_models() -> set[str] | None:
    """The model keys the LiteLLM server lists at /models, or None when it cannot be listed."""
    try:
        response = httpx.get(
            f"{config.litellm_server_url.rstrip('/')}/models",
            headers={
                LITELLM_API_KEY_HEADER: config.litellm_api_key,
                "Authorization": f"Bearer {config.litellm_api_key}",
            },
            timeout=10.0,
        )
        response.raise_for_status()
        return {entry["id"] for entry in response.json()["data"]}
    except httpx.HTTPError, KeyError, TypeError, ValueError:
        return None


def is_served(model: str, served: set[str] | None) -> bool:
    """Whether `model` is among the served keys, counting wildcard routes such as `gemini/*`."""
    if served is None:
        return True
    return any(
        key == model or key == "*" or (key.endswith("/*") and model.startswith(key[:-1]))
        for key in served
    )
