"""
Unit tests for the finding writes through the backend's arbiter API.
"""

from datetime import UTC, datetime

import httpx
import pytest
from bson import ObjectId

from app.backend_findings import fetch_findings, post_results
from app.models.finding_db import FindingDB, Status
from app.models.finding_input import Finding, Severity
from tests.fake_backend import API_KEY, TASKS_ENDPOINT

FINDING = Finding(
    title="Reentrancy", description="withdraw", severity=Severity.HIGH, file_paths=["a.sol"]
)


def stored_json(finding_id: ObjectId, **overrides) -> dict:
    """A finding as the backend's findings listing returns it."""
    now = "2026-01-02T00:00:00Z"
    return {
        **FINDING.model_dump(mode="json"),
        "_id": str(finding_id),
        "agent_id": "agent-1",
        "status": "pending",
        "duplicateOf": None,
        "deduplication_comment": None,
        "evaluated_severity": None,
        "evaluation_comment": None,
        "created_at": now,
        "updated_at": now,
        **overrides,
    }


@pytest.mark.asyncio
class TestFetchFindings:
    async def test_no_filters_sends_no_params(self, fake_backend, backend_config):
        """Without filters the whole task is listed, and ids come back as ObjectIds."""
        finding_id = ObjectId()
        fake_backend.answer(
            "GET",
            "/api/arbiter/tasks/task%2F1/findings",
            httpx.Response(200, json=[stored_json(finding_id)]),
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
class TestPostResults:
    @staticmethod
    def judged() -> FindingDB:
        finding_id = ObjectId()
        finding = FindingDB.model_validate({**stored_json(finding_id), "_id": finding_id})
        finding.status = Status.SIMILAR_VALID
        finding.duplicateOf = "other"
        finding.deduplication_comment = "Same bug"
        finding.evaluated_severity = Severity.LOW
        finding.evaluation_comment = "Valid"
        return finding

    async def test_every_finding_goes_in_one_post(self, fake_backend, backend_config):
        """The whole task is one request carrying each finding's verdict as JSON."""
        fake_backend.answer("POST", "/api/insert-findings", httpx.Response(200, json=2))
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


def test_timestamp_offset_survives_query_encoding():
    """httpx percent-encodes the offset's '+', which a raw query string would read as a space."""
    request = httpx.Request(
        "GET", TASKS_ENDPOINT, params={"since_timestamp": "2026-01-02T03:04:05+00:00"}
    )

    assert "since_timestamp=2026-01-02T03%3A04%3A05%2B00%3A00" in str(request.url)
