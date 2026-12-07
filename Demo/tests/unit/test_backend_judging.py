"""
Unit tests for the judging queue's calls and the write-back, against the FakeBackend.
"""

import json
from pathlib import Path

import httpx
import pytest

from app import backend_findings
from app.backend_findings import post_results
from app.backend_judging import (
    ClaimLostError,
    JudgingClaim,
    UnreadableClaimError,
    claim_task,
    renew_lease,
    report_failure,
)
from app.types import Task
from tests.fake_backend import API_KEY, SentRequest

# An answer the compose backend served to POST /api/arbiter/tasks/claim on 2026-12-07.
RECORDED_CLAIM = json.loads((Path(__file__).parents[1] / "resources" / "claim.json").read_text())
CLAIM_PATH = "/api/arbiter/tasks/claim"
WRITE_BACK_PATH = "/api/insert-findings"


@pytest.fixture
def no_resend_wait(monkeypatch):
    """Resend a write-back at once."""
    monkeypatch.setattr(backend_findings, "WRITE_BACK_RETRY_SECONDS", 0)


@pytest.mark.asyncio
class TestClaimTask:
    async def test_due_task_is_claimed_with_the_holder(self, fake_backend, backend_config):
        """The holder is sent with the key, and the answer is read as the claim and its task."""
        fake_backend.answer("POST", CLAIM_PATH, httpx.Response(200, json=RECORDED_CLAIM))

        claim = await claim_task("arbiter-0", backend_config)

        assert claim == JudgingClaim(
            claim_id=RECORDED_CLAIM["claim_id"],
            task=Task.model_validate(RECORDED_CLAIM["task"]),
        )
        assert fake_backend.sent == [
            SentRequest(
                method="POST",
                path=CLAIM_PATH,
                params={},
                api_key=API_KEY,
                body={"holder": "arbiter-0"},
                read_timeout=20.0,
            )
        ]

    async def test_nothing_due_returns_none(self, fake_backend, backend_config):
        """A 204 means no competition is due."""
        fake_backend.answer("POST", CLAIM_PATH, httpx.Response(204))

        assert await claim_task("arbiter-0", backend_config) is None

    async def test_refused_claim_raises(self, fake_backend, backend_config):
        """A refused claim is an error for the loop to log, not an empty poll."""
        fake_backend.answer("POST", CLAIM_PATH, httpx.Response(500))

        with pytest.raises(httpx.HTTPStatusError):
            await claim_task("arbiter-0", backend_config)

    async def test_unreadable_task_raises_with_its_claim(self, fake_backend, backend_config):
        """A claim whose task does not validate still names the claim, so it can be reported."""
        unreadable = {**RECORDED_CLAIM, "task": {**RECORDED_CLAIM["task"], "selectedFiles": 7}}
        fake_backend.answer("POST", CLAIM_PATH, httpx.Response(200, json=unreadable))

        with pytest.raises(UnreadableClaimError) as raised:
            await claim_task("arbiter-0", backend_config)

        assert (raised.value.task_id, raised.value.claim_id) == (
            RECORDED_CLAIM["task"]["taskId"],
            RECORDED_CLAIM["claim_id"],
        )

    async def test_answer_without_a_claim_raises_validation(self, fake_backend, backend_config):
        """An answer that names no claim has nothing to report under."""
        from pydantic import ValidationError

        fake_backend.answer("POST", CLAIM_PATH, httpx.Response(200, json={"task": None}))

        with pytest.raises(ValidationError):
            await claim_task("arbiter-0", backend_config)


@pytest.mark.asyncio
class TestRenewLease:
    async def test_renewed_lease_returns_held(self, fake_backend, backend_config):
        """The claim id goes to the escaped task's renew route; a 200 means the claim holds."""
        fake_backend.answer(
            "POST", "/api/arbiter/tasks/task%2F1/renew", httpx.Response(200, json={})
        )

        assert await renew_lease("task/1", "c-1", backend_config) is True
        assert [sent.body for sent in fake_backend.sent] == [{"claim_id": "c-1"}]

    async def test_conflict_returns_lost(self, fake_backend, backend_config):
        """A 409 means the claim no longer holds the task."""
        fake_backend.answer("POST", "/api/arbiter/tasks/task-1/renew", httpx.Response(409))

        assert await renew_lease("task-1", "c-1", backend_config) is False

    @pytest.mark.parametrize("status_code", [404, 503])
    async def test_other_status_raises(self, fake_backend, backend_config, status_code):
        """Any other error, a proxy's 404 included, says nothing about the claim."""
        fake_backend.answer("POST", "/api/arbiter/tasks/task-1/renew", httpx.Response(status_code))

        with pytest.raises(httpx.HTTPStatusError):
            await renew_lease("task-1", "c-1", backend_config)


@pytest.mark.asyncio
class TestReportFailure:
    async def test_reason_is_sent_with_the_claim(self, fake_backend, backend_config):
        """The claim id and the reason go to the task's fail route, with a short timeout."""
        fake_backend.answer("POST", "/api/arbiter/tasks/task-1/fail", httpx.Response(204))

        await report_failure("task-1", "c-1", "Judging failed (RuntimeError)", backend_config)

        assert fake_backend.sent == [
            SentRequest(
                method="POST",
                path="/api/arbiter/tasks/task-1/fail",
                params={},
                api_key=API_KEY,
                body={"claim_id": "c-1", "reason": "Judging failed (RuntimeError)"},
                read_timeout=5.0,
            )
        ]

    async def test_refused_report_raises(self, fake_backend, backend_config):
        """A refused report is an error for the loop to log."""
        fake_backend.answer("POST", "/api/arbiter/tasks/task-1/fail", httpx.Response(409))

        with pytest.raises(httpx.HTTPStatusError):
            await report_failure("task-1", "c-1", "reason", backend_config)


@pytest.mark.asyncio
class TestWriteBack:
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

    async def test_write_back_gives_up_after_its_attempts(
        self, fake_backend, backend_config, no_resend_wait
    ):
        """The last attempt's error ends the run."""
        fake_backend.answer("POST", WRITE_BACK_PATH, *[httpx.Response(500)] * 3)

        with pytest.raises(httpx.HTTPStatusError):
            await post_results("task-1", [], backend_config, claim_id="c-1")
        assert len(fake_backend.sent) == backend_findings.WRITE_BACK_ATTEMPTS

    async def test_client_error_is_not_resent(self, fake_backend, backend_config, no_resend_wait):
        """A 4xx other than 409 would get the same answer again."""
        fake_backend.answer("POST", WRITE_BACK_PATH, httpx.Response(422))

        with pytest.raises(httpx.HTTPStatusError):
            await post_results("task-1", [], backend_config, claim_id="c-1")
        assert len(fake_backend.sent) == 1
