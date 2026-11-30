"""
Live round trips through the real LiteLLM server.

They check that the server and each provider accept the production requests (for deduplication,
strict json_schema with minLength and $defs; for evaluation, the EvaluationResult tool offered
with tool_choice="auto") and that the reply parses into the Pydantic result. They spend real
tokens, so they run only when asked for; the other settings come from the environment or .env:

    LITELLM_LIVE_TESTS=1 uv run pytest tests/live -v

For deduplication, a method marked "production" is the one the arbiter uses; the other result
tells whether switching STRUCTURED_OUTPUT_METHOD in deduplication_model is an option.
"""

import os

import pytest

from app.config import config
from app.core import deduplication_model, evaluation_model
from app.core.deduplication_model import DeduplicationResult, create_deduplication_model
from app.core.evaluation_model import EvaluationResult, create_evaluation_model
from app.core.litellm_client import model_base_name

pytestmark = [
    pytest.mark.external,
    pytest.mark.skipif(
        os.environ.get("LITELLM_LIVE_TESTS") != "1",
        reason="Live LiteLLM calls; set LITELLM_LIVE_TESTS=1 and the real LITELLM_* values",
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


async def test_evaluation_model_round_trip():
    """The evaluation model calls the EvaluationResult tool for one finding through the proxy."""
    model = evaluation_model.create_structured_evaluation_model()

    response = await model.ainvoke(EVALUATION_PROMPT)

    assert response["parsing_error"] is None, response["raw"]
    parsed = response["parsed"]
    assert isinstance(parsed, EvaluationResult), response["raw"]
    assert [r.finding_id for r in parsed.results] == ["f-1"]
    assert parsed.results[0].severity in {"High", "Medium", "Low", "Info"}


@pytest.mark.parametrize("method", METHODS)
async def test_deduplication_model_round_trip(method):
    """The deduplication model returns a DeduplicationResult for two duplicates through the proxy."""
    production = method == deduplication_model.STRUCTURED_OUTPUT_METHOD
    model = create_deduplication_model().with_structured_output(
        DeduplicationResult, method=method, include_raw=True
    )

    response = await model.ainvoke(DEDUPLICATION_PROMPT)

    assert response["parsing_error"] is None, f"production={production}"
    parsed = response["parsed"]
    assert isinstance(parsed, DeduplicationResult), f"production={production}: {response['raw']}"
    assert [(r.findingId, r.duplicateOf) for r in parsed.results] == [("f-2", "f-1")]


async def test_production_factories_round_trip():
    """The structured models main.py builds parse a real reply from each model."""
    evaluation = await evaluation_model.create_structured_evaluation_model().ainvoke(
        EVALUATION_PROMPT
    )
    deduplication = await deduplication_model.create_structured_deduplication_model().ainvoke(
        DEDUPLICATION_PROMPT
    )

    assert isinstance(evaluation["parsed"], EvaluationResult)
    assert isinstance(deduplication["parsed"], DeduplicationResult)


# The model keys the arbiter is meant to run with. The settings (.env) must select them; the
# tests then reach each one through the production factories and structured-output method.
EXPECTED_EVALUATION_MODEL = "anthropic/claude-opus-5-5"
EXPECTED_DEDUPLICATION_MODEL = "gemini/gemini-4-neon"


def _served_model(response: dict) -> str:
    """The model name the LiteLLM server reports for a structured reply."""
    return response["raw"].response_metadata.get("model_name", "")


async def test_expected_evaluation_model_round_trip():
    """The settings select claude-opus-5-5, which answers and whose forced tool call parses."""
    assert config.evaluation_model == EXPECTED_EVALUATION_MODEL
    model = create_evaluation_model()
    # Extended thinking: the factory leaves the temperature out of the request.
    assert model.temperature is None

    response = await evaluation_model.create_structured_evaluation_model(model).ainvoke(
        EVALUATION_PROMPT
    )

    assert model_base_name(EXPECTED_EVALUATION_MODEL) in _served_model(response)
    assert response["parsing_error"] is None, response["raw"]
    parsed = response["parsed"]
    assert isinstance(parsed, EvaluationResult), response["raw"]
    assert [r.finding_id for r in parsed.results] == ["f-1"]
    assert parsed.results[0].severity in {"High", "Medium", "Low", "Info"}


async def test_expected_deduplication_model_round_trip():
    """The settings select gemini-4-neon, which answers as a thinking model and whose JSON parses."""
    assert config.deduplication_model == EXPECTED_DEDUPLICATION_MODEL
    model = create_deduplication_model()
    # A Gemini 4 model thinks: it gets the thinking level, never a temperature.
    assert model.temperature is None
    assert model.reasoning_effort == config.deduplication_thinking_level

    response = await deduplication_model.create_structured_deduplication_model(model).ainvoke(
        DEDUPLICATION_PROMPT
    )

    assert model_base_name(EXPECTED_DEDUPLICATION_MODEL) in _served_model(response)
    assert response["parsing_error"] is None, response["raw"]
    parsed = response["parsed"]
    assert isinstance(parsed, DeduplicationResult), response["raw"]
    assert [(r.findingId, r.duplicateOf) for r in parsed.results] == [("f-2", "f-1")]
