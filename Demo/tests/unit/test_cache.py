"""
Unit tests for loading a claimed task's context.
"""

from unittest.mock import Mock, patch

import pytest

from app.judging_loop import JudgingFailure
from app.types import LanguageDefinition, default_languages

RUST = LanguageDefinition(slug="rust", name="Rust", source_patterns=["**/*.rs"])


@pytest.mark.asyncio
class TestFetchTaskData:
    """Unit tests for fetch_task_data functionality."""

    @pytest.mark.parametrize(
        ("task_languages", "expected"), [([], default_languages()), ([RUST], [RUST])]
    )
    @patch("app.judging_run.remove_tree")
    @patch("app.judging_run._store_repository", return_value="/repo")
    @patch("app.judging_run.read_and_concatenate_files", return_value="code")
    @patch("app.judging_run.download_repository")
    async def test_fetch_task_data_languages(
        self,
        mock_download,
        _mock_read,
        _mock_store,
        _mock_remove,
        sample_task,
        task_languages,
        expected,
        caplog,
    ):
        """
        The cache carries the task's languages, or Solidity with a warning when the backend gives
        none.
        """
        from app import judging_run

        sample_task.selectedProfiles = task_languages
        mock_download.return_value = ("extracted/repo", "extracted")

        result = await judging_run.fetch_task_data(sample_task)

        assert result.languages == expected
        fallback_logged = "has no language profiles, treating it as Solidity" in caplog.text
        assert fallback_logged == (not task_languages)

    async def test_fetch_task_data_no_selected_files(self, sample_task):
        """A task that selects no files has no context to judge against."""
        from app import judging_run

        sample_task.selectedFiles = []

        with pytest.raises(JudgingFailure, match="The task has no selected files"):
            await judging_run.fetch_task_data(sample_task)

    @patch("app.judging_run.download_repository")
    @patch("app.judging_run.config")
    async def test_fetch_task_data_download_failure(self, mock_config, mock_download, sample_task):
        """A repository that cannot be downloaded ends the run with that reason."""
        import tempfile

        from app import judging_run

        with tempfile.TemporaryDirectory() as temp_data_dir:
            mock_config.backend_task_repository_endpoint = "http://test.com/repo"
            mock_config.data_dir = temp_data_dir
            mock_download.return_value = (None, None)

            with pytest.raises(
                JudgingFailure, match="The task's repository could not be downloaded"
            ):
                await judging_run.fetch_task_data(sample_task)

    @patch("app.judging_run.remove_tree")
    @patch("app.judging_run._store_repository", return_value="/repo")
    @patch("app.judging_run.read_and_concatenate_files", return_value="")
    @patch("app.judging_run.download_repository", return_value=("extracted/repo", "extracted"))
    async def test_fetch_task_data_unreadable_files(
        self, _mock_download, _mock_read, _mock_store, _mock_remove, sample_task
    ):
        """Selected files that cannot be read leave nothing to judge against."""
        from app import judging_run

        with pytest.raises(JudgingFailure, match="None of the task's selected files could be read"):
            await judging_run.fetch_task_data(sample_task)


@pytest.mark.asyncio
async def test_cancelled_download_removes_its_archive_directory(tmp_path, monkeypatch):
    """A run cancelled mid-download, as when its claim is lost, leaves no temporary tree."""
    import asyncio

    import httpx

    from app import task_utils

    temp_dir = tmp_path / "download"
    request_sent = asyncio.Event()

    async def never_answer(request):
        request_sent.set()
        await asyncio.Event().wait()

    real_client = httpx.AsyncClient
    monkeypatch.setattr(task_utils.tempfile, "mkdtemp", lambda: str(temp_dir.mkdir() or temp_dir))
    monkeypatch.setattr(
        task_utils.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(never_answer), **kwargs),
    )
    config = Mock()
    config.backend_api_key = "key"

    download = asyncio.create_task(task_utils.download_repository("http://backend.test/r", config))
    await request_sent.wait()
    download.cancel()

    with pytest.raises(asyncio.CancelledError):
        await download
    assert not temp_dir.exists()
