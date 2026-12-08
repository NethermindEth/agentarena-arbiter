"""
Unit tests for the judging run: what it reads, what it writes back and how it ends, against the
FakeBackend with both model stages patched.
"""

from unittest.mock import patch

import httpx
import pytest
from bson import ObjectId

from app.backend_api import ClaimLostError
from app.core.deduplication_model import DeduplicationResult, DuplicateFinding
from app.core.evaluation import FindingEvaluator
from app.core.evaluation_model import FindingEvaluation
from app.judging_loop import JudgingFailure
from app.models.finding_db import Severity
from tests.fake_backend import REPOSITORY_PATH, listed_finding, repository_zip

FINDINGS_PATH = "/api/arbiter/tasks/test-task-123/findings"
WRITE_BACK_PATH = "/api/insert-findings"


@pytest.mark.asyncio
class TestProcessTaskOutcome:
    """A run that cannot judge raises a reason fit for the task's record."""

    async def test_backend_error_raises(self, fake_backend, run_config, sample_task):
        """A failing backend read ends the run with that error."""
        from app import judging_run

        fake_backend.answer("GET", FINDINGS_PATH, httpx.ConnectError("refused"))

        with pytest.raises(httpx.ConnectError):
            await judging_run.process_task(sample_task, "claim-1")

    @pytest.mark.parametrize(
        ("listing", "reason"),
        [
            (
                httpx.Response(404, json={"detail": "Task not found"}),
                "The backend does not know the task",
            ),
            (httpx.Response(200, json=[]), "The backend listed no findings for the task"),
        ],
    )
    async def test_nothing_to_judge_is_a_failure(
        self, fake_backend, run_config, sample_task, listing, reason
    ):
        """A task the backend does not know, or one with no findings, has no verdicts to write."""
        from app import judging_run

        fake_backend.answer("GET", FINDINGS_PATH, listing)

        with pytest.raises(JudgingFailure, match=reason):
            await judging_run.process_task(sample_task, "claim-1")
        assert fake_backend.requests_to("POST", WRITE_BACK_PATH) == []


@pytest.mark.asyncio
class TestProcessTaskWrites:
    """A run reads the findings once and writes them once, at the end."""

    @pytest.fixture
    def run(self, fake_backend, run_config, temp_root):
        """
        Serve two findings and the repository from the FakeBackend, and patch both models:
        the second finding duplicates the first, and each is valid at Medium.
        """
        finding_ids = [str(ObjectId()), str(ObjectId())]
        listing = [
            listed_finding(finding_ids[0], agent_id="agent-a"),
            # Left by an older arbiter that wrote verdicts finding by finding.
            listed_finding(
                finding_ids[1],
                agent_id="agent-b",
                status="best_valid",
                evaluation_comment="stale verdict",
            ),
        ]
        fake_backend.answer("GET", FINDINGS_PATH, httpx.Response(200, json=listing))
        archive = repository_zip({"contracts/Vault.sol": "contract Vault {}"})
        fake_backend.answer(
            "GET", f"{REPOSITORY_PATH}/test-task-123", httpx.Response(200, content=archive)
        )
        with (
            patch("app.core.deduplication.find_duplicates_structured") as dedup,
            patch.object(FindingEvaluator, "evaluate_findings_batch") as evaluate,
        ):
            dedup.return_value = DeduplicationResult(
                results=[
                    DuplicateFinding(
                        findingId=finding_ids[1], duplicateOf=finding_ids[0], explanation="same bug"
                    )
                ]
            )
            evaluate.return_value = [
                FindingEvaluation(
                    finding_id=finding_id, is_valid=True, severity=Severity.MEDIUM, comment="ok"
                )
                for finding_id in finding_ids
            ]
            yield finding_ids, evaluate

    async def test_one_read_and_one_post_carry_every_verdict(self, run, fake_backend, sample_task):
        """Every finding is read regardless of status and posted once under the claim."""
        from app import judging_run

        finding_ids, _ = run
        fake_backend.answer("POST", WRITE_BACK_PATH, httpx.Response(200, json=2))

        await judging_run.process_task(sample_task, "claim-1")

        [listing] = fake_backend.requests_to("GET", FINDINGS_PATH)
        assert listing.params == {}
        [write_back] = fake_backend.requests_to("POST", WRITE_BACK_PATH)
        assert write_back.body["task_id"] == sample_task.taskId
        assert write_back.body["claim_id"] == "claim-1"
        verdicts = {finding["id"]: finding for finding in write_back.body["findings"]}
        assert list(verdicts) == finding_ids
        assert verdicts[finding_ids[0]]["status"] == "best_valid"
        assert verdicts[finding_ids[1]]["status"] == "similar_valid"
        assert verdicts[finding_ids[1]]["duplicate_of"] == finding_ids[0]
        assert all(v["evaluated_severity"] == "Medium" for v in verdicts.values())
        assert all(v["evaluation_comment"] == "ok" for v in verdicts.values())

    async def test_failure_before_the_post_writes_nothing(self, run, fake_backend, sample_task):
        """A run that stops during evaluation leaves the backend unchanged."""
        from app import judging_run

        _, evaluate = run
        evaluate.side_effect = Exception("Claude unavailable")

        with pytest.raises(Exception, match="Claude unavailable"):
            await judging_run.process_task(sample_task, "claim-1")
        assert fake_backend.requests_to("POST", WRITE_BACK_PATH) == []

    async def test_write_back_with_lost_claim_raises_claim_lost(
        self, run, fake_backend, sample_task
    ):
        """A write-back refused because the claim is lost is not a failure of this run to report."""
        from app import judging_run

        fake_backend.answer("POST", WRITE_BACK_PATH, httpx.Response(409))

        with pytest.raises(ClaimLostError):
            await judging_run.process_task(sample_task, "claim-1")
