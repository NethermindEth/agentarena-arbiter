"""
Unit tests for loading a claimed task's context.
"""

import asyncio
import logging
import threading
import zipfile

import httpx
import pytest

from app import task_utils
from app.judging_loop import JudgingFailure
from app.types import LanguageDefinition, default_languages
from tests.fake_backend import API_KEY, REPOSITORY_ENDPOINT, REPOSITORY_PATH, repository_zip

RUST = LanguageDefinition(slug="rust", name="Rust", source_patterns=["**/*.rs"])
VAULT_SOURCE = "contract Vault { function withdraw() public {} }"
VAULT_DOCS = "# Vault\nHolds deposits."


@pytest.mark.asyncio
class TestFetchTaskData:
    """Unit tests for fetch_task_data functionality."""

    @pytest.fixture
    def serve_repository(self, sample_task, fake_backend, run_config, temp_root):
        """Serve `files` as the sample task's repository from the FakeBackend."""

        def serve(files: dict[str, str]) -> None:
            archive = repository_zip(files)
            fake_backend.answer(
                "GET",
                f"{REPOSITORY_PATH}/{sample_task.taskId}",
                httpx.Response(200, content=archive),
            )

        return serve

    @pytest.mark.parametrize(
        ("task_languages", "expected"), [([], default_languages()), ([RUST], [RUST])]
    )
    async def test_fetch_task_data_languages(
        self, serve_repository, sample_task, task_languages, expected, caplog
    ):
        """
        The cache carries the task's languages, or Solidity with a warning when the backend gives
        none.
        """
        from app import judging_run

        sample_task.selectedProfiles = task_languages
        serve_repository({"contracts/Vault.sol": VAULT_SOURCE})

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

    async def test_fetch_task_data_download_failure(
        self, sample_task, fake_backend, run_config, monkeypatch
    ):
        """A repository that cannot be downloaded in three attempts ends the run with that reason."""
        from app import judging_run

        monkeypatch.setattr(task_utils, "DOWNLOAD_RETRY_SECONDS", 0)
        repository_path = f"{REPOSITORY_PATH}/{sample_task.taskId}"
        fake_backend.answer("GET", repository_path, *[httpx.Response(500) for _ in range(3)])

        with pytest.raises(JudgingFailure, match="The task's repository could not be downloaded"):
            await judging_run.fetch_task_data(sample_task)

        assert len(fake_backend.requests_to("GET", repository_path)) == 3

    async def test_archive_that_is_not_a_zip_is_not_downloaded_again(
        self, sample_task, fake_backend, run_config, temp_root, monkeypatch
    ):
        """An archive that downloads but cannot be read raises its own error after one request."""
        from app import judging_run

        monkeypatch.setattr(task_utils, "DOWNLOAD_RETRY_SECONDS", 0)
        repository_path = f"{REPOSITORY_PATH}/{sample_task.taskId}"
        fake_backend.answer_every("GET", repository_path, httpx.Response(200, content=b"not a zip"))

        with pytest.raises(zipfile.BadZipFile):
            await judging_run.fetch_task_data(sample_task)

        assert len(fake_backend.requests_to("GET", repository_path)) == 1

    async def test_fetch_task_data_unreadable_files(self, serve_repository, sample_task):
        """Selected files that cannot be read leave nothing to judge against."""
        from app import judging_run

        serve_repository({"contracts/Other.sol": VAULT_SOURCE})

        with pytest.raises(JudgingFailure, match="None of the task's selected files could be read"):
            await judging_run.fetch_task_data(sample_task)

    async def test_repository_is_read_and_leaves_nothing_on_disk(
        self, sample_task, fake_backend, run_config, temp_root
    ):
        """
        The selected files and docs come back from a real archive; the extracted tree does not
        stay on disk.
        """
        from app import judging_run

        sample_task.selectedDocs = ["docs/README.md"]
        archive = repository_zip(
            {"contracts/Vault.sol": VAULT_SOURCE, "docs/README.md": VAULT_DOCS}
        )
        repository_path = f"{REPOSITORY_PATH}/{sample_task.taskId}"
        fake_backend.answer("GET", repository_path, httpx.Response(200, content=archive))

        result = await judging_run.fetch_task_data(sample_task)

        assert VAULT_SOURCE in result.selectedFilesContent
        assert VAULT_DOCS in result.selectedDocsContent
        assert list(temp_root.iterdir()) == []
        [request] = fake_backend.requests_to("GET", repository_path)
        assert request.api_key == API_KEY

    async def test_task_id_stays_one_url_segment(
        self, sample_task, fake_backend, run_config, temp_root
    ):
        """A task id cannot change the path the backend key is sent to."""
        from app import judging_run

        sample_task.taskId = "../findings?all=1"
        escaped_path = f"{REPOSITORY_PATH}/..%2Ffindings%3Fall%3D1"
        archive = repository_zip({"contracts/Vault.sol": VAULT_SOURCE})
        fake_backend.answer("GET", escaped_path, httpx.Response(200, content=archive))

        await judging_run.fetch_task_data(sample_task)

        assert [request.path for request in fake_backend.sent] == [escaped_path]


@pytest.mark.asyncio
async def test_cancelled_download_leaves_no_temporary_tree(fake_backend, backend_config, temp_root):
    """A run cancelled mid-download, as when its claim is lost, leaves no temporary tree."""
    request_sent = asyncio.Event()

    async def never_answer():
        request_sent.set()
        await asyncio.Event().wait()

    fake_backend.answer("GET", f"{REPOSITORY_PATH}/T1", never_answer)

    download = asyncio.create_task(
        task_utils.download_repository_content(
            f"{REPOSITORY_ENDPOINT}/T1", backend_config, ["a.sol"], []
        )
    )
    await request_sent.wait()
    download.cancel()

    with pytest.raises(asyncio.CancelledError):
        await download
    assert list(temp_root.iterdir()) == []


@pytest.mark.asyncio
async def test_cancelled_extraction_cleans_up_once_the_thread_ends(
    fake_backend, backend_config, temp_root, monkeypatch
):
    """
    A run cancelled while its worker thread extracts ends at once; the thread goes on, and once
    it has finished nothing is left in the temporary directory.
    """
    loop = asyncio.get_running_loop()
    extracting = asyncio.Event()
    release = threading.Event()
    real_extract = task_utils._extract_archive

    def extract_when_released(archive: bytes, temp_dir: str) -> str:
        loop.call_soon_threadsafe(extracting.set)
        release.wait()
        return real_extract(archive, temp_dir)

    monkeypatch.setattr(task_utils, "_extract_archive", extract_when_released)
    archive = repository_zip({"contracts/Vault.sol": VAULT_SOURCE})
    fake_backend.answer("GET", f"{REPOSITORY_PATH}/T1", httpx.Response(200, content=archive))

    download = asyncio.create_task(
        task_utils.download_repository_content(
            f"{REPOSITORY_ENDPOINT}/T1", backend_config, ["contracts/Vault.sol"], []
        )
    )
    await extracting.wait()
    download.cancel()

    with pytest.raises(asyncio.CancelledError):
        await download
    # The thread is still held before extracting, so its directory is still there.
    assert list(temp_root.iterdir()) != []

    release.set()
    await loop.shutdown_default_executor()

    assert list(temp_root.iterdir()) == []


@pytest.mark.parametrize(
    "unsafe_path",
    [
        pytest.param("../secret.env", id="parent"),
        pytest.param("/etc/passwd", id="absolute"),
        pytest.param("contracts/Vault.sol\x00../../secret.env", id="nul-byte"),
    ],
)
def test_selected_path_outside_the_repository_is_skipped(tmp_path, caplog, unsafe_path):
    """
    A selected path that resolves outside the repository, or cannot be resolved, is skipped with a
    warning, and the path beside it is still read.
    """
    repository = tmp_path / "repo"
    (repository / "contracts").mkdir(parents=True)
    (repository / "contracts" / "Vault.sol").write_text(VAULT_SOURCE)
    (tmp_path / "secret.env").write_text("BACKEND_API_KEY=leaked")

    with caplog.at_level(logging.WARNING):
        content = task_utils.read_and_concatenate_files(
            str(repository), [unsafe_path, "contracts/Vault.sol"]
        )

    assert content == f"===== contracts/Vault.sol =====\n{VAULT_SOURCE}\n\n"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert unsafe_path in warnings[0] or repr(unsafe_path) in warnings[0]
