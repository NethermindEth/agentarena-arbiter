"""
Both LLM stages against a fake LiteLLM server, over real HTTP.

The fake server speaks the OpenAI-compatible `/chat/completions` API that LiteLLM exposes. Each
test queues the replies the server gives, runs the arbiter's own model factories and prompt
functions, then checks both directions: what the arbiter sent (headers, model key, structured
output request, thinking and temperature settings) and what it made of the reply. No real
tokens are spent and no settings beyond the test defaults are needed.
"""

import json
import logging
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import openai
import pytest
from bson import ObjectId
from langchain_core.exceptions import ContextOverflowError
from pydantic import ValidationError

from app.config import Settings, config
from app.core.deduplication_model import (
    DeduplicationResult,
    create_structured_deduplication_model,
    find_duplicates_structured,
)
from app.core.evaluation import CONTEXT_OVERFLOW_COMMENT, FindingEvaluator
from app.core.evaluation_model import (
    EvaluationResult,
    create_structured_evaluation_model,
    evaluate_findings_structured,
)
from app.core.litellm_client import LITELLM_API_KEY_HEADER, model_base_name
from app.models.finding_db import FindingDB
from app.models.finding_input import Severity

pytestmark = pytest.mark.integration

FAKE_API_KEY = "fake-litellm-key"

# The fixture runs with the production defaults; the parametrized tests repeat the request
# checks for the other extended-thinking models the arbiter is expected to run with.
DEFAULT_EVALUATION_MODEL = Settings.model_fields["evaluation_model"].default
DEFAULT_DEDUPLICATION_MODEL = Settings.model_fields["deduplication_model"].default
THINKING_EVALUATION_MODELS = [
    "anthropic/claude-opus-4-8",
    "anthropic/claude-opus-5",
    "anthropic/claude-opus-5-5",
]
THINKING_DEDUPLICATION_MODELS = ["gemini/gemini-3.8-flash", "gemini/gemini-4-neon"]


@dataclass
class FakeReply:
    """One canned HTTP reply; `delay` seconds pass before it is sent."""

    status: int = 200
    body: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    delay: float = 0.0


@dataclass
class RecordedRequest:
    """A request the fake server received."""

    path: str
    headers: dict[str, str]
    body: dict[str, Any]


class FakeLiteLLMServer:
    """A threaded HTTP server that records requests and answers from a queue of replies."""

    def __init__(self) -> None:
        self.replies: list[FakeReply] = []
        self.requests: list[RecordedRequest] = []
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                with fake._lock:
                    fake.requests.append(
                        RecordedRequest(
                            path=self.path,
                            headers={k.lower(): v for k, v in self.headers.items()},
                            body=body,
                        )
                    )
                    reply = (
                        fake.replies.pop(0)
                        if fake.replies
                        else FakeReply(status=500, body={"error": {"message": "no reply queued"}})
                    )
                time.sleep(reply.delay)
                payload = json.dumps(reply.body).encode()
                try:
                    self.send_response(reply.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    for name, value in reply.headers.items():
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(payload)
                except BrokenPipeError, ConnectionResetError:
                    pass  # the client gave up first (timeout test)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  stdlib signature
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._server.block_on_close = False
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        """Base URL, as LITELLM_SERVER_URL would hold it."""
        host, port = self._server.server_address[:2]
        return f"http://{host!s}:{port}"

    def start(self) -> None:
        """Serve in a background thread."""
        self._thread.start()

    def stop(self) -> None:
        """Stop serving and release the port."""
        self._server.shutdown()
        self._server.server_close()


def chat_completion(
    message: dict[str, Any], model: str, finish_reason: str = "stop"
) -> dict[str, Any]:
    """An OpenAI chat completion body wrapping one assistant message."""
    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", **message},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 1200, "completion_tokens": 300, "total_tokens": 1500},
    }


def tool_call_reply(name: str, arguments: dict[str, Any], model: str) -> FakeReply:
    """A reply that calls `name`, which is how the function_calling method returns its object."""
    message = {
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    }
    return FakeReply(body=chat_completion(message, model, finish_reason="tool_calls"))


def json_content_reply(content: Any, model: str, finish_reason: str = "stop") -> FakeReply:
    """A reply whose text is the JSON object, which is how json_schema returns it."""
    text = content if isinstance(content, str) else json.dumps(content)
    return FakeReply(body=chat_completion({"content": text}, model, finish_reason))


@pytest.fixture
def fake_litellm(monkeypatch) -> Iterator[FakeLiteLLMServer]:
    """A running fake server, with the settings pointed at it and production model keys."""
    server = FakeLiteLLMServer()
    server.start()
    monkeypatch.setattr(config, "litellm_server_url", server.url + "/")
    monkeypatch.setattr(config, "litellm_api_key", FAKE_API_KEY)
    monkeypatch.setattr(config, "litellm_timeout_seconds", 10.0)
    monkeypatch.setattr(config, "litellm_max_retries", 0)
    monkeypatch.setattr(config, "evaluation_model", DEFAULT_EVALUATION_MODEL)
    monkeypatch.setattr(config, "evaluation_max_tokens", 60000)
    monkeypatch.setattr(config, "evaluation_temperature", None)
    monkeypatch.setattr(config, "deduplication_model", DEFAULT_DEDUPLICATION_MODEL)
    monkeypatch.setattr(config, "deduplication_max_tokens", 65536)
    monkeypatch.setattr(config, "deduplication_thinking_level", "high")
    monkeypatch.setattr(config, "deduplication_temperature", None)
    yield server
    server.stop()


@pytest.fixture
def findings() -> list[FindingDB]:
    """Two duplicate reentrancy findings and one unrelated one."""

    def make(title: str, description: str, severity: Severity, path: str) -> FindingDB:
        return FindingDB(
            _id=ObjectId(),
            title=title,
            description=description,
            severity=severity,
            file_paths=[path],
            agent_id="agent-x",
        )

    return [
        make(
            "Reentrancy in withdraw()",
            "withdraw() sends ETH before zeroing the balance.",
            Severity.HIGH,
            "contracts/Vault.sol",
        ),
        make(
            "withdraw() can be re-entered",
            "The external call in withdraw() precedes the balance update.",
            Severity.HIGH,
            "contracts/Vault.sol",
        ),
        make(
            "Missing access control on setFee()",
            "Anyone can call setFee().",
            Severity.MEDIUM,
            "contracts/Vault.sol",
        ),
    ]


def assert_authenticated(request: RecordedRequest) -> None:
    """The proxy key travels in its own header and, from the OpenAI client, as a Bearer token."""
    assert request.path == "/chat/completions"
    assert request.headers[LITELLM_API_KEY_HEADER.lower()] == FAKE_API_KEY
    assert request.headers["authorization"] == f"Bearer {FAKE_API_KEY}"


# Evaluation (Claude through LiteLLM, tool offered with tool_choice="auto")


@pytest.mark.parametrize("model", THINKING_EVALUATION_MODELS)
async def test_evaluation_request_and_parsed_reply(
    fake_litellm, findings, sample_task_cache, monkeypatch, model
):
    """The evaluation offers the tool to the Claude key and parses the tool arguments."""
    monkeypatch.setattr(config, "evaluation_model", model)
    batch = findings[:2]
    fake_litellm.replies.append(
        tool_call_reply(
            "EvaluationResult",
            {
                "results": [
                    {
                        "finding_id": f.str_id,
                        "is_valid": True,
                        "severity": "High",
                        "comment": "Funds can be drained by re-entering withdraw().",
                    }
                    for f in batch
                ]
            },
            model=model_base_name(model),
        )
    )

    result = await evaluate_findings_structured(
        create_structured_evaluation_model(), batch, sample_task_cache, related_findings=True
    )

    assert isinstance(result, EvaluationResult)
    assert [r.finding_id for r in result.results] == [f.str_id for f in batch]
    assert all(r.is_valid and r.severity == "High" for r in result.results)

    [request] = fake_litellm.requests
    assert_authenticated(request)
    body = request.body
    assert body["model"] == model
    assert body["max_completion_tokens"] == 60000
    assert "temperature" not in body
    assert "reasoning_effort" not in body
    assert [t["function"]["name"] for t in body["tools"]] == ["EvaluationResult"]
    # claude-opus-5 rejects a forced (named or required) tool choice.
    assert body["tool_choice"] == "auto"
    assert "response_format" not in body
    prompt = body["messages"][0]["content"]
    assert all(f.str_id in prompt for f in batch)
    assert sample_task_cache.selectedFilesContent in prompt
    assert "calling the `EvaluationResult` tool exactly once" in prompt


@pytest.mark.parametrize("model", THINKING_EVALUATION_MODELS)
async def test_evaluation_temperature_dropped_for_opus(
    fake_litellm, findings, sample_task_cache, monkeypatch, model
):
    """A configured temperature is left out of the request for an extended-thinking Claude."""
    monkeypatch.setattr(config, "evaluation_model", model)
    monkeypatch.setattr(config, "evaluation_temperature", 0.2)
    fake_litellm.replies.append(
        tool_call_reply("EvaluationResult", {"results": []}, model=model_base_name(model))
    )

    await evaluate_findings_structured(
        create_structured_evaluation_model(), findings[2:], sample_task_cache
    )

    assert "temperature" not in fake_litellm.requests[0].body


async def test_evaluation_temperature_sent_for_other_models(
    fake_litellm, findings, sample_task_cache, monkeypatch
):
    """A configured temperature reaches the proxy for a model that accepts it."""
    monkeypatch.setattr(config, "evaluation_model", "anthropic/claude-sonnet-5-5")
    monkeypatch.setattr(config, "evaluation_temperature", 0.2)
    fake_litellm.replies.append(
        tool_call_reply("EvaluationResult", {"results": []}, model="claude-sonnet-5-5")
    )

    await evaluate_findings_structured(
        create_structured_evaluation_model(), findings[2:], sample_task_cache
    )

    body = fake_litellm.requests[0].body
    assert body["model"] == "anthropic/claude-sonnet-5-5"
    assert body["temperature"] == 0.2


async def test_evaluation_truncated_reply_reports_finish_reason(
    fake_litellm, findings, sample_task_cache
):
    """A reply cut off at max tokens raises with its finish_reason instead of returning None."""
    fake_litellm.replies.append(
        json_content_reply('{"results": [{"finding_id": "x", "is_va', "x", finish_reason="length")
    )

    with pytest.raises(ValueError, match="finish_reason=length"):
        await evaluate_findings_structured(
            create_structured_evaluation_model(), findings[2:], sample_task_cache
        )


async def test_evaluation_plain_text_reply_raises(fake_litellm, findings, sample_task_cache):
    """With tool_choice="auto" the model may answer in text; that raises and quotes the text."""
    fake_litellm.replies.append(
        json_content_reply("The finding looks valid to me.", model="claude-opus-5-5")
    )

    with pytest.raises(
        ValueError,
        match=r"finish_reason=stop.*did not call the EvaluationResult tool.*looks valid",
    ):
        await evaluate_findings_structured(
            create_structured_evaluation_model(), findings[2:], sample_task_cache
        )


async def test_evaluation_invalid_tool_arguments_raise(fake_litellm, findings, sample_task_cache):
    """A tool call whose arguments do not fit the schema raises instead of returning None."""
    fake_litellm.replies.append(
        tool_call_reply(
            "EvaluationResult", {"results": [{"finding_id": "x"}]}, model="claude-opus-5-5"
        )
    )

    with pytest.raises(ValueError, match="finish_reason=tool_calls"):
        await evaluate_findings_structured(
            create_structured_evaluation_model(), findings[2:], sample_task_cache
        )


# Deduplication (Gemini through LiteLLM, json_schema)


@pytest.mark.parametrize("model", THINKING_DEDUPLICATION_MODELS)
async def test_deduplication_request_and_parsed_reply(
    fake_litellm, findings, sample_task_cache, monkeypatch, model
):
    """Deduplication asks for a json_schema reply with a reasoning effort and parses the JSON."""
    monkeypatch.setattr(config, "deduplication_model", model)
    original, duplicate, _ = findings
    fake_litellm.replies.append(
        json_content_reply(
            {
                "results": [
                    {
                        "findingId": duplicate.str_id,
                        "duplicateOf": original.str_id,
                        "explanation": "Same reentrancy in withdraw().",
                    }
                ]
            },
            model=model_base_name(model),
        )
    )

    result = await find_duplicates_structured(
        create_structured_deduplication_model(), findings, sample_task_cache
    )

    assert isinstance(result, DeduplicationResult)
    assert [(r.findingId, r.duplicateOf) for r in result.results] == [
        (duplicate.str_id, original.str_id)
    ]

    [request] = fake_litellm.requests
    assert_authenticated(request)
    body = request.body
    assert body["model"] == model
    assert body["max_completion_tokens"] == 65536
    assert body["reasoning_effort"] == "high"
    assert "temperature" not in body
    assert "tools" not in body
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["name"] == "DeduplicationResult"
    prompt = body["messages"][0]["content"]
    assert all(f.str_id in prompt for f in findings)


async def test_deduplication_non_thinking_model_uses_temperature(
    fake_litellm, findings, sample_task_cache, monkeypatch
):
    """A Gemini 2 model gets the temperature and no reasoning effort."""
    monkeypatch.setattr(config, "deduplication_model", "gemini/gemini-2.5-flash")
    monkeypatch.setattr(config, "deduplication_temperature", 0.0)
    fake_litellm.replies.append(json_content_reply({"results": []}, model="gemini-2.5-flash"))

    result = await find_duplicates_structured(
        create_structured_deduplication_model(), findings, sample_task_cache
    )

    assert result.results == []
    body = fake_litellm.requests[0].body
    assert body["temperature"] == 0.0
    assert "reasoning_effort" not in body


# With json_schema, the OpenAI SDK parses the reply and raises its own errors; the arbiter turns
# them into its ValueError, with the finish reason, and logs the raw reply and the usage.


async def test_deduplication_invalid_json_raises(fake_litellm, findings, sample_task_cache, caplog):
    """A complete reply that is not the schema's JSON raises and logs the raw text."""
    fake_litellm.replies.append(
        json_content_reply(
            "I could not decide.", model=model_base_name(DEFAULT_DEDUPLICATION_MODEL)
        )
    )

    with pytest.raises(ValueError, match=r"deduplication response \(finish_reason=stop\)") as info:
        await find_duplicates_structured(
            create_structured_deduplication_model(), findings, sample_task_cache
        )

    assert isinstance(info.value.__cause__, ValidationError)
    assert "unparsed response (19 chars): I could not decide." in caplog.text


async def test_deduplication_truncated_reply_raises(
    fake_litellm, findings, sample_task_cache, caplog
):
    """A reply cut off at max tokens raises with finish_reason=length and logs reply and usage."""
    caplog.set_level(logging.INFO, logger="app.core.deduplication_model")
    fake_litellm.replies.append(
        json_content_reply(
            '{"results": [',
            model=model_base_name(DEFAULT_DEDUPLICATION_MODEL),
            finish_reason="length",
        )
    )

    with pytest.raises(
        ValueError, match=r"deduplication response \(finish_reason=length\)"
    ) as info:
        await find_duplicates_structured(
            create_structured_deduplication_model(), findings, sample_task_cache
        )

    assert isinstance(info.value.__cause__, openai.LengthFinishReasonError)
    assert 'unparsed response (13 chars): {"results": [' in caplog.text
    assert "Deduplication token usage: input=1200, output=300, total=1500" in caplog.text


async def test_deduplication_filtered_reply_raises(fake_litellm, findings, sample_task_cache):
    """A reply blocked by the content filter raises with finish_reason=content_filter."""
    fake_litellm.replies.append(
        json_content_reply(
            "", model=model_base_name(DEFAULT_DEDUPLICATION_MODEL), finish_reason="content_filter"
        )
    )

    with pytest.raises(ValueError, match=r"\(finish_reason=content_filter\)"):
        await find_duplicates_structured(
            create_structured_deduplication_model(), findings, sample_task_cache
        )


# Transport: retries and timeouts


async def test_retries_after_rate_limit(fake_litellm, findings, sample_task_cache, monkeypatch):
    """A 429 from the proxy is retried, within LITELLM_MAX_RETRIES, and the retry succeeds."""
    monkeypatch.setattr(config, "litellm_max_retries", 2)
    fake_litellm.replies += [
        FakeReply(
            status=429,
            body={"error": {"message": "rate limited", "type": "rate_limit_error"}},
            headers={"retry-after-ms": "10"},
        ),
        json_content_reply({"results": []}, model=model_base_name(DEFAULT_DEDUPLICATION_MODEL)),
    ]

    result = await find_duplicates_structured(
        create_structured_deduplication_model(), findings, sample_task_cache
    )

    assert result.results == []
    assert len(fake_litellm.requests) == 2


async def test_gives_up_after_max_retries(fake_litellm, findings, sample_task_cache, monkeypatch):
    """Server errors past LITELLM_MAX_RETRIES surface to the caller, after retries + 1 calls."""
    monkeypatch.setattr(config, "litellm_max_retries", 1)
    error = FakeReply(
        status=500, body={"error": {"message": "upstream failed"}}, headers={"retry-after-ms": "10"}
    )
    fake_litellm.replies += [error, error]

    with pytest.raises(openai.InternalServerError):
        await evaluate_findings_structured(
            create_structured_evaluation_model(), findings[2:], sample_task_cache
        )

    assert len(fake_litellm.requests) == 2


async def test_times_out_on_a_stalled_proxy(fake_litellm, findings, sample_task_cache, monkeypatch):
    """A reply slower than LITELLM_TIMEOUT_SECONDS raises a timeout instead of hanging."""
    monkeypatch.setattr(config, "litellm_timeout_seconds", 0.3)
    fake_litellm.replies.append(
        FakeReply(
            body=chat_completion({"content": "{}"}, model_base_name(DEFAULT_DEDUPLICATION_MODEL)),
            delay=2.0,
        )
    )

    started = time.monotonic()
    with pytest.raises(openai.APITimeoutError):
        await find_duplicates_structured(
            create_structured_deduplication_model(), findings, sample_task_cache
        )

    assert time.monotonic() - started < 1.5


async def test_wrong_key_is_reported(fake_litellm, findings, sample_task_cache):
    """A 401 from the proxy surfaces as an authentication error and is not retried."""
    fake_litellm.replies.append(
        FakeReply(status=401, body={"error": {"message": "Invalid proxy key"}})
    )

    with pytest.raises(openai.AuthenticationError):
        await evaluate_findings_structured(
            create_structured_evaluation_model(), findings[2:], sample_task_cache
        )

    assert len(fake_litellm.requests) == 1


# Context overflow: the provider rejects a prompt over the context window with a 400 that
# langchain-openai raises as a ContextOverflowError.


def context_overflow_reply() -> FakeReply:
    """The 400 LiteLLM returns when the prompt exceeds the model's context window."""
    return FakeReply(
        status=400,
        body={
            "error": {
                "message": "litellm.ContextWindowExceededError: prompt is too long: "
                "250000 tokens > 200000 maximum",
                "type": "invalid_request_error",
                "code": "400",
            }
        },
    )


def valid_verdicts(*batch: FindingDB) -> FakeReply:
    """A tool call that judges every finding in the batch valid."""
    return tool_call_reply(
        "EvaluationResult",
        {
            "results": [
                {"finding_id": f.str_id, "is_valid": True, "severity": "High", "comment": "Ok."}
                for f in batch
            ]
        },
        model=model_base_name(DEFAULT_EVALUATION_MODEL),
    )


async def test_overflowing_batch_is_split_and_lone_overflow_disputed(
    fake_litellm, findings, sample_task_cache, mock_mongodb
):
    """An overflowing batch is halved; only the finding that overflows alone is disputed."""
    first, second, third = findings
    mock_mongodb.update_finding.return_value = True
    fake_litellm.replies.extend(
        [
            context_overflow_reply(),  # [first, second, third]
            valid_verdicts(first),  # [first]
            context_overflow_reply(),  # [second, third]
            context_overflow_reply(),  # [second]
            valid_verdicts(third),  # [third]
        ]
    )
    evaluator = FindingEvaluator(mongodb_client=mock_mongodb)

    result = await evaluator.evaluate_all_findings("task", findings, [], sample_task_cache)

    verdicts = {r.finding_id: r for r in result["evaluation_results"]}
    assert set(verdicts) == {f.str_id for f in findings}
    assert verdicts[first.str_id].is_valid and verdicts[third.str_id].is_valid
    assert not verdicts[second.str_id].is_valid
    assert verdicts[second.str_id].comment == CONTEXT_OVERFLOW_COMMENT
    assert result["application_results"]["disputed_count"] == 1
    assert len(fake_litellm.requests) == 5


async def test_every_finding_overflowing_alone_aborts(
    fake_litellm, findings, sample_task_cache, mock_mongodb
):
    """When no finding fits on its own, the task context overflows: nothing is disputed."""
    fake_litellm.replies.extend(context_overflow_reply() for _ in range(5))
    evaluator = FindingEvaluator(mongodb_client=mock_mongodb)

    with pytest.raises(ContextOverflowError, match="task context alone"):
        await evaluator.evaluate_all_findings("task", findings, [], sample_task_cache)

    mock_mongodb.update_finding.assert_not_called()


async def test_other_bad_request_is_not_contained(
    fake_litellm, findings, sample_task_cache, mock_mongodb
):
    """A 400 for anything but the context window (a misconfigured request) aborts evaluation."""
    fake_litellm.replies.append(
        FakeReply(status=400, body={"error": {"message": "Unknown parameter: 'foo'"}})
    )
    evaluator = FindingEvaluator(mongodb_client=mock_mongodb)

    with pytest.raises(openai.BadRequestError) as raised:
        await evaluator.evaluate_all_findings("task", findings, [], sample_task_cache)

    assert not isinstance(raised.value, ContextOverflowError)
    assert len(fake_litellm.requests) == 1
    mock_mongodb.update_finding.assert_not_called()
