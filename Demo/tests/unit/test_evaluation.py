"""
Unit tests for evaluation logic.
"""

from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.core.deduplication_model import DuplicateFinding
from app.core.evaluation import FindingEvaluator
from app.core.evaluation_model import FindingEvaluation, evaluate_findings_structured
from app.models.finding_db import Severity, Status
from app.types import TaskCache


class TestFindingEvaluator:
    """Test FindingEvaluator class."""

    @pytest.fixture
    def evaluator(self):
        """Create FindingEvaluator instance."""
        return FindingEvaluator(batch_size=5)

    def test_initialization(self, evaluator):
        """Test evaluator initializes with correct batch size."""
        assert evaluator.batch_size == 5

    def test_group_findings_for_evaluation_no_duplicates(self, evaluator, sample_findings):
        """Test grouping findings when there are no duplicates."""
        duplicate_relationships = []

        related_groups, individual_groups = evaluator.group_findings_for_evaluation(
            sample_findings, duplicate_relationships
        )

        # With no duplicates, all findings should have been batched together in an individual group
        assert len(individual_groups) == 1
        assert len(individual_groups[0]) == len(sample_findings)

    def test_group_findings_for_evaluation_with_duplicates(self, evaluator, sample_findings):
        """Test grouping findings when there are duplicates."""
        # Mock duplicate relationships (findings 0 and 1 are duplicates)
        duplicate_relationships = [
            DuplicateFinding(
                findingId=sample_findings[1].str_id,
                duplicateOf=sample_findings[0].str_id,
                explanation="Both are reentrancy issues",
            )
        ]

        related_groups, individual_groups = evaluator.group_findings_for_evaluation(
            sample_findings, duplicate_relationships
        )

        # Should have at least one group with multiple findings (the duplicates)
        has_group_with_multiple = any(len(group) > 1 for group in related_groups)
        assert has_group_with_multiple

        # Related groups should contain the first two findings
        assert len(related_groups) == 1
        assert len(related_groups[0]) == 2
        assert related_groups[0][0] == sample_findings[0]
        assert related_groups[0][1] == sample_findings[1]

        # Individual groups should contain the third finding alone
        assert len(individual_groups) == 1
        assert len(individual_groups[0]) == 1
        assert individual_groups[0][0] == sample_findings[2]

    @pytest.mark.asyncio
    async def test_evaluate_all_findings_empty_list(self, evaluator, sample_task_cache):
        """Test evaluating empty findings list."""
        result = await evaluator.evaluate_all_findings([], [], sample_task_cache)

        assert result is not None
        assert "application_results" in result
        assert result["application_results"]["valid_count"] == 0
        assert result["application_results"]["disputed_count"] == 0
        assert result["application_results"]["failed_count"] == 0

    @pytest.mark.asyncio
    async def test_evaluate_all_findings_success(
        self, evaluator, sample_findings, sample_task_cache
    ):
        """Test successful evaluation of findings."""
        with patch.object(evaluator, "evaluate_findings_batch") as mock_evaluate_batch:
            # Mock batch evaluation returning valid results
            mock_evaluate_batch.return_value = [
                FindingEvaluation(
                    finding_id=sample_findings[0].str_id,
                    is_valid=True,
                    severity=Severity.HIGH,
                    comment="Valid security issue",
                )
            ]

            result = await evaluator.evaluate_all_findings(
                sample_findings[:1],  # Just test with one finding
                [],
                sample_task_cache,
            )

            assert result["application_results"]["valid_count"] == 1
            assert result["application_results"]["disputed_count"] == 0
            assert result["application_results"]["failed_count"] == 0

            # The verdict is set on the finding itself
            assert sample_findings[0].evaluated_severity == Severity.HIGH
            assert sample_findings[0].evaluation_comment == "Valid security issue"

    def test_apply_evaluation_results_disputes_invalid_findings(self, evaluator, sample_findings):
        """An invalid verdict disputes the finding and keeps its comment and severity."""
        finding = sample_findings[0]
        finding.status = Status.UNIQUE_VALID

        result = evaluator.apply_evaluation_results(
            [finding],
            [
                FindingEvaluation(
                    finding_id=finding.str_id,
                    is_valid=False,
                    severity=Severity.LOW,
                    comment="Not exploitable",
                )
            ],
        )

        assert result["disputed_count"] == 1
        assert finding.status == Status.DISPUTED
        assert finding.evaluated_severity == Severity.LOW
        assert finding.evaluation_comment == "Not exploitable"

    def test_apply_evaluation_results_unknown_finding_is_failed(self, evaluator, sample_findings):
        """A verdict for a finding that was not evaluated changes nothing and counts as failed."""
        sample_findings[0].evaluation_comment = None

        result = evaluator.apply_evaluation_results(
            sample_findings[:1],
            [
                FindingEvaluation(
                    finding_id="000000000000000000000000",
                    is_valid=False,
                    severity=Severity.LOW,
                    comment="?",
                )
            ],
        )

        assert result["failed_count"] == 1
        assert sample_findings[0].evaluation_comment is None


async def test_unparsed_evaluation_reply_raises_with_finish_reason(sample_findings):
    """A reply that does not parse (here cut off at max_tokens) raises instead of returning None."""
    model = Mock()
    model.ainvoke = AsyncMock(
        return_value={
            "raw": Mock(response_metadata={"finish_reason": "length"}),
            "parsed": None,
            "parsing_error": None,
        }
    )

    with pytest.raises(ValueError, match="finish_reason=length"):
        await evaluate_findings_structured(model, sample_findings, TaskCache())
