"""
Live round trips through the real LiteLLM server.

They check that the server and each provider accept the production requests (for deduplication,
strict json_schema with minLength and $defs; for evaluation, the EvaluationResult tool offered
with tool_choice="auto") and that the reply parses into the Pydantic result. They spend real
tokens, so they run only when the environment or .env holds real settings for
LITELLM_SERVER_URL, LITELLM_API_KEY, EVALUATION_MODEL and DEDUPLICATION_MODEL; the optional
EVALUATION_MAX_TOKENS, EVALUATION_TEMPERATURE, DEDUPLICATION_MAX_TOKENS,
DEDUPLICATION_THINKING_LEVEL and DEDUPLICATION_TEMPERATURE apply when set. See live_settings for
the checks and the list of models covered besides the configured ones:

    uv run pytest tests/live -v

For deduplication, a method marked "production" is the one the arbiter uses; the other result
tells whether switching STRUCTURED_OUTPUT_METHOD in deduplication_model is an option.
"""

import pytest

from app.config import config
from app.core import deduplication_model, evaluation_model
from app.core.deduplication_model import DeduplicationResult, create_deduplication_model
from app.core.evaluation_model import EvaluationResult, create_evaluation_model
from app.core.litellm_client import model_base_name
from tests.live.live_settings import (
    deduplication_models,
    evaluation_models,
    fetch_served_models,
    is_served,
    live_settings_problems,
)

_PROBLEMS = live_settings_problems()

pytestmark = [
    pytest.mark.external,
    pytest.mark.skipif(
        bool(_PROBLEMS), reason="Live LiteLLM calls need real settings: " + "; ".join(_PROBLEMS)
    ),
]

METHODS = ["function_calling", "json_schema"]

EVALUATION_PROMPT = """
You are a smart contract security expert. Evaluate this single finding.

Finding ID: f-1
Title: Reentrancy in withdraw()
Description: withdraw() sends ETH with call() before setting balances[msg.sender] = 0, so a
malicious contract can re-enter withdraw() and drain the vault.

Return exactly one result for finding_id "f-1", by calling the EvaluationResult tool once.
"""

DEDUPLICATION_PROMPT = """
You group duplicate security findings. These two findings describe the same bug.

Finding ID: f-1
Title: Reentrancy in withdraw()
Description: withdraw() sends ETH before zeroing the balance, allowing re-entry.

Finding ID: f-2
Title: withdraw() can be re-entered
Description: The external call in withdraw() happens before the balance update.

Mark f-2 as a duplicate of f-1, with a one-sentence explanation.
"""


@pytest.fixture(scope="module")
def served_models() -> set[str] | None:
    """The model keys the LiteLLM server lists, or None when it does not list them."""
    return fetch_served_models()


def require_served(model: str, configured: str, served: set[str] | None) -> None:
    """Skip a non-configured model the server does not serve; the configured one must work."""
    if model != configured and not is_served(model, served):
        pytest.skip(f"{model} is not served by the LiteLLM server")


def _served_model(response: dict) -> str:
    """The model name the LiteLLM server reports for a structured reply."""
    return response["raw"].response_metadata.get("model_name", "")


@pytest.mark.parametrize("model_name", evaluation_models())
async def test_evaluation_model_round_trip(model_name, served_models):
    """The evaluation model calls the EvaluationResult tool for one finding through the proxy."""
    require_served(model_name, config.evaluation_model, served_models)
    model = create_evaluation_model(model_name=model_name)
    if model_base_name(model_name).startswith(evaluation_model._TEMPERATURE_INCOMPATIBLE_PREFIXES):
        # Extended thinking: the factory leaves the temperature out of the request.
        assert model.temperature is None

    response = await evaluation_model.create_structured_evaluation_model(model).ainvoke(
        EVALUATION_PROMPT
    )

    assert model_base_name(model_name) in _served_model(response)
    assert response["parsing_error"] is None, response["raw"]
    parsed = response["parsed"]
    assert isinstance(parsed, EvaluationResult), response["raw"]
    assert [r.finding_id for r in parsed.results] == ["f-1"]
    assert parsed.results[0].severity in {"High", "Medium", "Low", "Info"}


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("model_name", deduplication_models())
async def test_deduplication_model_round_trip(model_name, method, served_models):
    """The deduplication model returns a DeduplicationResult for two duplicates through the proxy."""
    require_served(model_name, config.deduplication_model, served_models)
    production = method == deduplication_model.STRUCTURED_OUTPUT_METHOD
    model = create_deduplication_model(model_name=model_name)
    if model_base_name(model_name).startswith(deduplication_model._THINKING_MODEL_PREFIXES):
        # A thinking model gets the thinking level, never a temperature.
        assert model.temperature is None
        assert model.reasoning_effort == config.deduplication_thinking_level

    response = await model.with_structured_output(
        DeduplicationResult, method=method, include_raw=True
    ).ainvoke(DEDUPLICATION_PROMPT)

    assert model_base_name(model_name) in _served_model(response)
    assert response["parsing_error"] is None, f"production={production}"
    parsed = response["parsed"]
    assert isinstance(parsed, DeduplicationResult), f"production={production}: {response['raw']}"
    assert [(r.findingId, r.duplicateOf) for r in parsed.results] == [("f-2", "f-1")]


async def test_production_factories_round_trip():
    """The structured models main.py builds, from the settings alone, parse a real reply."""
    evaluation = await evaluation_model.create_structured_evaluation_model().ainvoke(
        EVALUATION_PROMPT
    )
    deduplication = await deduplication_model.create_structured_deduplication_model().ainvoke(
        DEDUPLICATION_PROMPT
    )

    assert isinstance(evaluation["parsed"], EvaluationResult)
    assert isinstance(deduplication["parsed"], DeduplicationResult)
