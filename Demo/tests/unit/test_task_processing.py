"""
Unit tests for task processing functions.
Tests scheduling and processing logic without external dependencies.
"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

import pytest


@pytest.mark.asyncio
class TestScheduleTaskProcessing:
    """Test the schedule_task_processing function."""

    @patch("app.main.scheduler")
    async def test_schedule_task_processing_success(self, mock_scheduler):
        """Test successful task processing scheduling."""
        from app.main import schedule_task_processing

        task_id = "test-task-123"
        start_time = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)
        deadline = datetime(2025, 1, 2, 0, 0, 0, tzinfo=UTC)

        # Mock scheduler methods
        mock_scheduler.get_job.return_value = None  # No existing job
        mock_scheduler.add_job.return_value = None

        await schedule_task_processing(task_id, start_time, deadline)

        # Verify scheduler was called correctly
        mock_scheduler.get_job.assert_called_once_with("task_test-task-123")
        mock_scheduler.add_job.assert_called_once()

    @patch("app.main.scheduler")
    @patch("app.main.logger")
    async def test_schedule_task_processing_invalid_timing(self, mock_logger, mock_scheduler):
        """Test scheduling with invalid timing (start >= deadline)."""
        from app.main import schedule_task_processing

        task_id = "test-task-invalid"
        start_time = datetime(2025, 1, 2, 0, 0, 0, tzinfo=UTC)
        deadline = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)  # Before start time

        await schedule_task_processing(task_id, start_time, deadline)

        # Should log error and return early
        mock_logger.error.assert_called_once()

        # Should not call scheduler
        mock_scheduler.add_job.assert_not_called()

    @patch("app.main.scheduler")
    async def test_schedule_task_processing_removes_existing_job(self, mock_scheduler):
        """Test scheduling removes existing job first."""
        from app.main import schedule_task_processing

        task_id = "test-task-existing"
        start_time = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)
        deadline = datetime(2025, 1, 2, 0, 0, 0, tzinfo=UTC)

        # Mock existing job
        mock_existing_job = Mock()
        mock_scheduler.get_job.return_value = mock_existing_job
        mock_scheduler.remove_job.return_value = None
        mock_scheduler.add_job.return_value = None

        await schedule_task_processing(task_id, start_time, deadline)

        # Should remove existing job
        mock_scheduler.remove_job.assert_called_once_with("task_test-task-existing")

    @patch("app.main.scheduler")
    @patch("app.main.logger")
    async def test_schedule_task_processing_exception_handling(self, mock_logger, mock_scheduler):
        """Test exception handling in scheduling."""
        from app.main import schedule_task_processing

        task_id = "test-task-error"
        start_time = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)
        deadline = datetime(2025, 1, 2, 0, 0, 0, tzinfo=UTC)

        # Mock scheduler to raise exception
        mock_scheduler.get_job.side_effect = Exception("Scheduler error")

        await schedule_task_processing(task_id, start_time, deadline)

        # Should log error
        mock_logger.error.assert_called_once()


@pytest.mark.asyncio
class TestProcessTaskScheduled:
    """Test the process_task_scheduled function."""

    @patch("app.main.mark_task_processed", new_callable=AsyncMock)
    @patch("app.main.fetch_processed_marker", new_callable=AsyncMock, return_value=None)
    @patch("app.main.process_task", new_callable=AsyncMock, return_value=True)
    async def test_process_task_scheduled_success(
        self, mock_process_task, mock_fetch_marker, mock_mark
    ):
        """A completed run is marked processed, as a scheduled run."""
        from app.main import config, process_task_scheduled

        await process_task_scheduled("test-scheduled-task")

        mock_fetch_marker.assert_called_once_with("test-scheduled-task", config)
        mock_process_task.assert_called_once_with("test-scheduled-task")
        mock_mark.assert_called_once_with("test-scheduled-task", config, scheduled=True)

    @patch("app.main.mark_task_processed", new_callable=AsyncMock)
    @patch("app.main.fetch_processed_marker", new_callable=AsyncMock, return_value=None)
    @patch("app.main.process_task", new_callable=AsyncMock, return_value=False)
    async def test_process_task_scheduled_failure_is_not_marked(
        self, mock_process_task, _mock_fetch_marker, mock_mark
    ):
        """A failed run leaves the task unmarked, so it can be retried."""
        from app.main import process_task_scheduled

        await process_task_scheduled("test-failed-task")

        mock_process_task.assert_called_once_with("test-failed-task")
        mock_mark.assert_not_called()

    @patch("app.main.mark_task_processed", new_callable=AsyncMock)
    @patch(
        "app.main.fetch_processed_marker",
        new_callable=AsyncMock,
        return_value={"processed_at": "2025-01-01T00:00:00+00:00", "scheduled_processing": True},
    )
    @patch("app.main.process_task", new_callable=AsyncMock)
    async def test_process_task_scheduled_already_processed(
        self, mock_process_task, _mock_fetch_marker, mock_mark
    ):
        """A task already marked is skipped."""
        from app.main import process_task_scheduled

        await process_task_scheduled("test-already-processed")

        mock_process_task.assert_not_called()
        mock_mark.assert_not_called()

    @patch("app.main.mark_task_processed", new_callable=AsyncMock)
    @patch("app.main.fetch_processed_marker", new_callable=AsyncMock)
    @patch("app.main.process_task", new_callable=AsyncMock)
    async def test_process_task_scheduled_unknown_task(
        self, mock_process_task, mock_fetch_marker, mock_mark
    ):
        """A task the backend no longer knows is logged and neither processed nor marked."""
        from app.backend_api import TaskNotFoundError
        from app.main import process_task_scheduled

        mock_fetch_marker.side_effect = TaskNotFoundError("gone")

        await process_task_scheduled("gone")

        mock_process_task.assert_not_called()
        mock_mark.assert_not_called()

    @patch("app.main.mark_task_processed", new_callable=AsyncMock)
    @patch("app.main.fetch_processed_marker", new_callable=AsyncMock, return_value=None)
    @patch("app.main.process_task", new_callable=AsyncMock)
    @patch("app.main.logger")
    async def test_process_task_scheduled_exception_handling(
        self, mock_logger, mock_process_task, _mock_fetch_marker, mock_mark
    ):
        """An exception in the run is logged and leaves the task unmarked."""
        from app.main import process_task_scheduled

        mock_process_task.side_effect = Exception("Processing error")

        await process_task_scheduled("test-error-processing")

        mock_logger.error.assert_called_once()
        mock_mark.assert_not_called()

    async def test_scheduled_and_manual_runs_do_not_process_same_task_concurrently(
        self, monkeypatch
    ):
        """A scheduled run and a manual trigger must share one per-task claim."""
        import asyncio

        import app.main as app_main

        marker = None
        marker_checks = 0
        both_checked = asyncio.Event()
        processed = 0
        findings = [Mock()]

        async def fetch_marker(_task_id, _config):
            nonlocal marker_checks
            marker_checks += 1
            if marker_checks == 2:
                both_checked.set()
            try:
                await asyncio.wait_for(both_checked.wait(), timeout=0.1)
            except TimeoutError:
                pass
            return marker

        async def process(_task_id):
            nonlocal processed
            processed += 1
            await asyncio.sleep(0)
            return True

        async def fetch_findings(_task_id, _config):
            return findings

        async def mark_processed(*_args, **_kwargs):
            nonlocal marker
            marker = {"processed_at": datetime.now(UTC).isoformat()}
            return datetime.now(UTC)

        monkeypatch.setattr(app_main, "fetch_processed_marker", fetch_marker)
        monkeypatch.setattr(app_main, "process_task", process)
        monkeypatch.setattr(app_main, "fetch_findings", fetch_findings)
        monkeypatch.setattr(
            app_main,
            "mark_task_processed",
            mark_processed,
        )

        await asyncio.gather(
            app_main.process_task_scheduled("race-task"),
            app_main.trigger_task_processing("race-task", app_main.config.backend_api_key),
        )

        assert processed == 1
        assert marker is not None

    async def test_cancelled_processing_releases_claim_for_retry(self, monkeypatch):
        """Cancellation must release the task lock and leave retry available."""
        import asyncio

        import app.main as app_main

        entered_process = asyncio.Event()
        marker = None

        async def fetch_marker(_task_id, _config):
            return marker

        async def process(_task_id):
            entered_process.set()
            await asyncio.Event().wait()

        async def mark_processed(*_args, **_kwargs):
            nonlocal marker
            marker = {"processed_at": datetime.now(UTC).isoformat()}
            return datetime.now(UTC)

        monkeypatch.setattr(app_main, "fetch_processed_marker", fetch_marker)
        monkeypatch.setattr(app_main, "process_task", process)
        monkeypatch.setattr(app_main, "mark_task_processed", mark_processed)

        cancelled_run = asyncio.create_task(app_main.process_task_scheduled("retry-task"))
        await entered_process.wait()
        cancelled_run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_run

        assert marker is None
        assert "retry-task" not in app_main._task_processing_locks

        async def successful_process(_task_id):
            return True

        monkeypatch.setattr(app_main, "process_task", successful_process)
        await app_main.process_task_scheduled("retry-task")
        assert marker is not None
