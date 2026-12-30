"""
Unit tests for the finding reads and the write-back through the backend's arbiter API.
"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from bson import ObjectId

from app import backend_findings
from app.backend_api import ClaimLostError
from app.backend_findings import WRITE_BACK_WAITS_SECONDS, fetch_findings, post_results
from app.models.finding_db import FindingDB, Status
from app.models.finding_input import Severity
from tests.fake_backend import API_KEY, TASKS_ENDPOINT, SentRequest, listed_finding

WRITE_BACK_PATH = "/api/insert-findings"


@pytest.fixture
def no_resend_wait(monkeypatch):
    """Resend a write-back at once."""
    monkeypatch.setattr(
        backend_findings, "WRITE_BACK_WAITS_SECONDS", (0,) * len(WRITE_BACK_WAITS_SECONDS)
    )


@pytest.mark.asyncio
class TestFetchFindings:
    async def test_no_filters_sends_no_params(self, fake_backend, backend_config):
        """Without filters the whole task is listed, and ids come back as ObjectIds."""
        finding_id = ObjectId()
        fake_backend.answer(
            "GET",
            "/api/arbiter/tasks/task%2F1/findings",
            httpx.Response(200, json=[listed_finding(finding_id)]),
        )

        findings = await fetch_findings("task/1", backend_config)

        assert [(sent.params, sent.api_key) for sent in fake_backend.sent] == [({}, API_KEY)]
        assert len(findings) == 1
        assert isinstance(findings[0], FindingDB)
        assert findings[0].id == finding_id
        assert findings[0].str_id == str(finding_id)
        assert findings[0].status == Status.PENDING

    async def test_filters_are_sent_as_query_params(self, fake_backend, backend_config):
        """The agent goes as is and the timestamp as ISO 8601, offset included."""
        fake_backend.answer(
            "GET", "/api/arbiter/tasks/task-1/findings", httpx.Response(200, json=[])
        )
        since = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

        await fetch_findings(
            "task-1",
            backend_config,
            agent_id="agent-1",
            since_timestamp=since,
        )

        assert [sent.params for sent in fake_backend.sent] == [
            {"agent_id": "agent-1", "since_timestamp": "2026-01-02T03:04:05+00:00"}
        ]

    async def test_unknown_task_returns_none(self, fake_backend, backend_config):
        """A 404 is None rather than an empty list, so a misrouted call cannot look idle."""
        fake_backend.answer(
            "GET",
            "/api/arbiter/tasks/missing/findings",
            httpx.Response(404, json={"detail": "Task not found"}),
        )

        assert await fetch_findings("missing", backend_config) is None

    async def test_other_errors_raise(self, fake_backend, backend_config):
        """A server error is not an unknown task."""
        fake_backend.answer("GET", "/api/arbiter/tasks/task-1/findings", httpx.Response(503))

        with pytest.raises(httpx.HTTPStatusError):
            await fetch_findings("task-1", backend_config)


@pytest.mark.asyncio
class TestWriteBack:
    @staticmethod
    def judged() -> FindingDB:
        finding_id = ObjectId()
        finding = FindingDB.model_validate({**listed_finding(finding_id), "_id": finding_id})
        finding.status = Status.SIMILAR_VALID
        finding.duplicateOf = "other"
        finding.deduplication_comment = "Same bug"
        finding.evaluated_severity = Severity.LOW
        finding.evaluation_comment = "Valid"
        return finding

    async def test_every_finding_goes_in_one_post(self, fake_backend, backend_config):
        """The whole task is one request carrying each finding's verdict as JSON."""
        fake_backend.answer("POST", WRITE_BACK_PATH, httpx.Response(200, json=2))
        findings = [self.judged(), self.judged()]

        await post_results("task-1", findings, backend_config, claim_id="c-1")

        assert len(fake_backend.sent) == 1
        body = fake_backend.sent[0].body
        assert body["task_id"] == "task-1"
        assert [f["id"] for f in body["findings"]] == [f.str_id for f in findings]
        assert body["findings"][0] | {"created_at": None} == {
            "id": findings[0].str_id,
            "agent_id": "agent-1",
            "title": "Reentrancy",
            "description": "withdraw",
            "severity": "High",
            "status": "similar_valid",
            "file_paths": ["a.sol"],
            "duplicate_of": "other",
            "deduplication_comment": "Same bug",
            "evaluated_severity": "Low",
            "evaluation_comment": "Valid",
            "created_at": None,
        }

    async def test_write_back_carries_the_claim_id(self, fake_backend, backend_config):
        """The verdicts go once, under the claim, with a read timeout past the backend's 30 s."""
        fake_backend.answer("POST", WRITE_BACK_PATH, httpx.Response(200, json=0))

        await post_results("task-1", [], backend_config, claim_id="c-1")

        assert fake_backend.sent == [
            SentRequest(
                method="POST",
                path=WRITE_BACK_PATH,
                params={},
                api_key=API_KEY,
                body={"task_id": "task-1", "claim_id": "c-1", "findings": []},
                read_timeout=45.0,
            )
        ]

    async def test_conflict_raises_claim_lost(self, fake_backend, backend_config):
        """A 409 means the claim no longer holds the task, so nothing was stored and none resent."""
        fake_backend.answer("POST", WRITE_BACK_PATH, httpx.Response(409))

        with pytest.raises(ClaimLostError):
            await post_results("task-1", [], backend_config, claim_id="c-1")
        assert len(fake_backend.sent) == 1

    @pytest.mark.parametrize(
        "first_answer",
        [httpx.Response(503), httpx.ReadTimeout("no answer")],
        ids=["5xx", "timeout"],
    )
    async def test_unanswered_write_back_is_resent(
        self, fake_backend, backend_config, no_resend_wait, first_answer
    ):
        """A write-back that may have committed is sent again under the same claim."""
        fake_backend.answer("POST", WRITE_BACK_PATH, first_answer, httpx.Response(200, json=0))

        await post_results("task-1", [], backend_config, claim_id="c-1")

        bodies = [sent.body for sent in fake_backend.requests_to("POST", WRITE_BACK_PATH)]
        assert bodies == [{"task_id": "task-1", "claim_id": "c-1", "findings": []}] * 2

    async def test_write_back_outlasts_a_backend_restart(
        self, fake_backend, backend_config, monkeypatch
    ):
        """Verdicts land once a backend that refused connections for over five minutes is back."""
        sleep = AsyncMock()
        monkeypatch.setattr(backend_findings.asyncio, "sleep", sleep)
        refusals = [httpx.ConnectError("refused") for _ in WRITE_BACK_WAITS_SECONDS]
        fake_backend.answer("POST", WRITE_BACK_PATH, *refusals, httpx.Response(200, json=0))

        await post_results("task-1", [], backend_config, claim_id="c-1")

        waits = [call.args[0] for call in sleep.await_args_list]
        assert waits == list(WRITE_BACK_WAITS_SECONDS)
        assert sum(waits) > 300
        assert len(fake_backend.sent) == len(waits) + 1

    async def test_write_back_gives_up_after_its_attempts(
        self, fake_backend, backend_config, no_resend_wait
    ):
        """The last attempt's error ends the run."""
        fake_backend.answer_every("POST", WRITE_BACK_PATH, httpx.Response(500))

        with pytest.raises(httpx.HTTPStatusError):
            await post_results("task-1", [], backend_config, claim_id="c-1")
        assert len(fake_backend.sent) == len(WRITE_BACK_WAITS_SECONDS) + 1

    async def test_client_error_is_not_resent(self, fake_backend, backend_config, no_resend_wait):
        """A 4xx other than 409 would get the same answer again."""
        fake_backend.answer("POST", WRITE_BACK_PATH, httpx.Response(422))

        with pytest.raises(httpx.HTTPStatusError):
            await post_results("task-1", [], backend_config, claim_id="c-1")
        assert len(fake_backend.sent) == 1


def test_timestamp_offset_survives_query_encoding():
    """httpx percent-encodes the offset's '+', which a raw query string would read as a space."""
    request = httpx.Request(
        "GET", TASKS_ENDPOINT, params={"since_timestamp": "2026-01-02T03:04:05+00:00"}
    )

    assert "since_timestamp=2026-01-02T03%3A04%3A05%2B00%3A00" in str(request.url)
