"""
Unit tests for deduplication logic.
"""

from itertools import permutations
from unittest.mock import Mock, patch

import pytest

from app.core.deduplication import FindingDeduplication
from app.core.deduplication_model import DeduplicationResult, DuplicateFinding
from app.models.finding_db import Status


class TestFindingDeduplication:
    """Test FindingDeduplication class."""

    @pytest.fixture
    def deduplicator(self):
        """Create FindingDeduplication instance."""
        return FindingDeduplication()

    def test_initialization(self, deduplicator):
        """Test deduplicator initializes correctly."""
        assert deduplicator is not None
        # Add more specific initialization checks if needed

    @pytest.mark.asyncio
    async def test_process_findings_empty_list(self, deduplicator, sample_task_cache):
        """Test processing empty findings list."""
        with patch("app.core.deduplication.find_duplicates_structured") as mock_find_duplicates:
            mock_find_duplicates.return_value = DeduplicationResult(results=[])

            result = await deduplicator.process_findings("test-task", [], sample_task_cache)

            assert result is not None
            assert "deduplication" in result
            assert "summary" in result
            assert result["summary"]["originals_found"] == 0
            assert result["summary"]["duplicates_found"] == 0

    @pytest.mark.asyncio
    async def test_process_findings_no_duplicates(
        self, deduplicator, sample_findings, sample_task_cache
    ):
        """Test processing findings with no duplicates found."""
        with patch("app.core.deduplication.find_duplicates_structured") as mock_find_duplicates:
            mock_find_duplicates.return_value = DeduplicationResult(results=[])

            # Use only the first finding to avoid duplicates
            single_finding = [sample_findings[0]]
            result = await deduplicator.process_findings(
                "test-task", single_finding, sample_task_cache
            )

            # No duplicates found, so there are no original or duplicate findings
            assert result["summary"]["originals_found"] == 0
            assert result["summary"]["duplicates_found"] == 0
            assert len(result["deduplication"]["duplicate_relationships"]) == 0

            # The finding is set unique in memory
            assert single_finding[0].status == Status.UNIQUE_VALID
            assert result["summary"]["successfully_updated"] == 1

    @pytest.mark.asyncio
    async def test_process_findings_with_duplicates(
        self, deduplicator, sample_findings, sample_task_cache
    ):
        """Test processing findings with duplicates detected."""
        with patch("app.core.deduplication.find_duplicates_structured") as mock_find_duplicates:
            # Mock finding duplicates (findings 1 and 2 are similar reentrancy issues)
            mock_duplicates = DeduplicationResult(
                results=[
                    DuplicateFinding(
                        findingId=sample_findings[1].str_id,
                        duplicateOf=sample_findings[0].str_id,
                        explanation="Both describe reentrancy vulnerabilities",
                    )
                ]
            )
            mock_find_duplicates.return_value = mock_duplicates

            result = await deduplicator.process_findings(
                "test-task", sample_findings, sample_task_cache
            )

            assert result["summary"]["duplicates_found"] == 1
            assert len(result["deduplication"]["duplicate_relationships"]) == 1

            # Check that the duplicate relationship is recorded correctly
            dup_rel = result["deduplication"]["duplicate_relationships"][0]
            assert dup_rel.findingId == sample_findings[1].str_id
            assert dup_rel.duplicateOf == sample_findings[0].str_id

            # The statuses and the duplicate link are set on the findings themselves
            assert sample_findings[0].status == Status.BEST_VALID
            assert sample_findings[1].status == Status.SIMILAR_VALID
            assert sample_findings[1].duplicateOf == sample_findings[0].str_id
            assert sample_findings[1].deduplication_comment

    @pytest.mark.asyncio
    async def test_writes_nothing_to_the_backend(
        self, deduplicator, sample_findings, sample_task_cache
    ):
        """Deduplication sends no request; the run posts every verdict once, after evaluation."""
        with (
            patch("app.core.deduplication.find_duplicates_structured") as mock_find_duplicates,
            patch("httpx.AsyncClient") as client_class,
        ):
            mock_find_duplicates.return_value = DeduplicationResult(results=[])

            await deduplicator.process_findings("test-task", sample_findings, sample_task_cache)

        client_class.assert_not_called()


class TestDetermineFindingStatus:
    """Each agent receives credit once per group, independent of evaluation order."""

    @pytest.mark.parametrize(
        ("agents", "expected"),
        [
            (
                ("alice", "alice", "alice"),
                (Status.BEST_VALID, Status.ALREADY_REPORTED, Status.ALREADY_REPORTED),
            ),
            (
                ("alice", "bob", "carol"),
                (Status.BEST_VALID, Status.SIMILAR_VALID, Status.SIMILAR_VALID),
            ),
            (
                ("alice", "bob", "bob"),
                (Status.BEST_VALID, Status.SIMILAR_VALID, Status.ALREADY_REPORTED),
            ),
        ],
    )
    def test_statuses_are_independent_of_processing_order(self, agents, expected):
        deduplicator = FindingDeduplication()
        findings = {
            key: Mock(str_id=key, agent_id=agent, status=Status.PENDING)
            for key, agent in zip(("original", "d1", "d2"), agents, strict=True)
        }
        original_to_duplicates = {"original": ["d2", "d1"]}
        duplicate_to_original = {"d1": "original", "d2": "original"}
        for order in permutations(findings):
            for finding in findings.values():
                finding.status = Status.PENDING
            for key in order:
                finding = findings[key]
                finding.status = deduplicator.determine_finding_status(
                    finding, original_to_duplicates, duplicate_to_original, findings
                )
            assert tuple(f.status for f in findings.values()) == expected
