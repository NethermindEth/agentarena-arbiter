"""
Unit tests for the judging run: what it reads, what it writes back and how it ends.
"""

from unittest.mock import AsyncMock, patch

import httpx
import pytest
from bson import ObjectId

from app.backend_judging import ClaimLostError
from app.core.deduplication_model import DeduplicationResult, DuplicateFinding
from app.core.evaluation import FindingEvaluator
from app.core.evaluation_model import FindingEvaluation
from app.judging_loop import JudgingFailure
from app.models.finding_db import FindingDB, Severity, Status


@pytest.mark.asyncio
class TestProcessTaskOutcome:
    """A run that cannot judge raises a reason fit for the task's record."""

    @patch("app.judging_run.fetch_findings", new_callable=AsyncMock)
    async def test_backend_error_raises(self, mock_fetch, sample_task):
        """A failing backend read ends the run with that error."""
        from app import judging_run

        mock_fetch.side_effect = httpx.ConnectError("refused")

        with pytest.raises(httpx.ConnectError):
            await judging_run.process_task(sample_task, "claim-1")

    @pytest.mark.parametrize(
        ("findings", "reason"),
        [
            (None, "The backend does not know the task"),
            ([], "The backend listed no findings for the task"),
        ],
    )
    @patch("app.judging_run.fetch_findings", new_callable=AsyncMock)
    async def test_nothing_to_judge_is_a_failure(self, mock_fetch, sample_task, findings, reason):
        """A task the backend does not know, or one with no findings, has no verdicts to write."""
        from app import judging_run

        mock_fetch.return_value = findings

        with pytest.raises(JudgingFailure, match=reason):
            await judging_run.process_task(sample_task, "claim-1")


def _stored_finding(agent_id: str, **verdict) -> FindingDB:
    """A finding as the backend lists it, with any verdict an earlier run left on it."""
    return FindingDB(
        _id=ObjectId(),
        title=f"Reentrancy by {agent_id}",
        description="withdraw calls out before updating the balance",
        severity=Severity.HIGH,
        file_paths=["Vault.sol"],
        agent_id=agent_id,
        **verdict,
    )


@pytest.mark.asyncio
class TestProcessTaskWrites:
    """A run reads the findings once and writes them once, at the end."""

    @pytest.fixture
    def run(self, sample_task_cache):
        """Patch the backend calls and both models around process_task."""
        findings = [
            _stored_finding("agent-a"),
            # Left by an older arbiter that wrote verdicts finding by finding.
            _stored_finding(
                "agent-b", status=Status.BEST_VALID, evaluation_comment="stale verdict"
            ),
        ]
        with (
            patch(
                "app.judging_run.fetch_findings", new_callable=AsyncMock, return_value=findings
            ) as fetch,
            patch(
                "app.judging_run.fetch_task_data",
                new_callable=AsyncMock,
                return_value=sample_task_cache,
            ),
            patch("app.judging_run.post_results", new_callable=AsyncMock) as post,
            patch("app.core.deduplication.find_duplicates_structured") as dedup,
            patch.object(FindingEvaluator, "evaluate_findings_batch") as evaluate,
        ):
            dedup.return_value = DeduplicationResult(
                results=[
                    DuplicateFinding(
                        findingId=findings[1].str_id,
                        duplicateOf=findings[0].str_id,
                        explanation="same bug",
                    )
                ]
            )
            evaluate.return_value = [
                FindingEvaluation(
                    finding_id=f.str_id, is_valid=True, severity=Severity.MEDIUM, comment="ok"
                )
                for f in findings
            ]
            yield findings, fetch, post, evaluate

    async def test_one_read_and_one_post_carry_every_verdict(self, run, sample_task):
        """Every finding is read regardless of status and posted once under the claim."""
        from app import judging_run

        findings, fetch, post, _ = run

        await judging_run.process_task(sample_task, "claim-1")

        fetch.assert_called_once()
        assert "status" not in fetch.call_args.kwargs
        post.assert_called_once()
        assert post.call_args.args[:2] == (sample_task.taskId, findings)
        assert post.call_args.kwargs["claim_id"] == "claim-1"
        assert findings[0].status == Status.BEST_VALID
        assert findings[1].status == Status.SIMILAR_VALID
        assert findings[1].duplicateOf == findings[0].str_id
        assert all(f.evaluated_severity == Severity.MEDIUM for f in findings)
        assert all(f.evaluation_comment == "ok" for f in findings)

    async def test_failure_before_the_post_writes_nothing(self, run, sample_task):
        """A run that stops during evaluation leaves the backend unchanged."""
        from app import judging_run

        _, _, post, evaluate = run
        evaluate.side_effect = Exception("Claude unavailable")

        with pytest.raises(Exception, match="Claude unavailable"):
            await judging_run.process_task(sample_task, "claim-1")
        post.assert_not_called()

    async def test_write_back_with_lost_claim_raises_claim_lost(self, run, sample_task):
        """A write-back refused because the claim is lost is not a failure of this run to report."""
        from app import judging_run

        _, _, post, _ = run
        post.side_effect = ClaimLostError(sample_task.taskId)

        with pytest.raises(ClaimLostError):
            await judging_run.process_task(sample_task, "claim-1")
