"""
Unit tests for downloading a task's repository from the backend: the size caps on the download
and a run cancelled while it downloads or reads.
"""

import asyncio
import threading
import zipfile

import httpx
import pytest

from app import backend_repository, repository_archive
from tests.archives import VAULT_SOURCE
from tests.fake_backend import REPOSITORY_ENDPOINT, REPOSITORY_PATH, repository_zip


def streamed_response(
    chunks_pulled: list[int], chunk_count: int, headers: dict[str, str] | None = None
) -> httpx.Response:
    """A 200 whose body streams `chunk_count` chunks of 1 KiB, recording each one pulled."""

    async def body():
        for index in range(chunk_count):
            chunks_pulled.append(index)
            yield b"x" * 1024

    return httpx.Response(200, headers=headers, content=body())


@pytest.mark.asyncio
class TestDownloadCap:
    """A download past `archive_max_bytes` is refused once, without being retried."""

    @pytest.fixture
    def small_cap_config(self, backend_config, monkeypatch):
        """Settings allowing an archive of 4 KiB, with no wait between attempts."""
        monkeypatch.setattr(backend_repository, "DOWNLOAD_RETRY_SECONDS", 0)
        return backend_config.model_copy(update={"archive_max_bytes": 4096})

    async def download(self, config):
        """Download the repository of task T1 with `config`."""
        return await backend_repository.download_repository_content(
            f"{REPOSITORY_ENDPOINT}/T1", config, ["contracts/Vault.sol"], []
        )

    async def test_declared_length_past_the_cap_is_refused_unread(
        self, fake_backend, small_cap_config
    ):
        """A Content-Length above the cap is refused before the body is read."""
        chunks_pulled: list[int] = []
        fake_backend.answer(
            "GET",
            f"{REPOSITORY_PATH}/T1",
            streamed_response(chunks_pulled, 8, headers={"Content-Length": "8192"}),
        )

        with pytest.raises(repository_archive.ArchiveTooLargeError, match=r"\b8192\b.*\b4096\b"):
            await self.download(small_cap_config)

        assert chunks_pulled == []
        assert len(fake_backend.requests_to("GET", f"{REPOSITORY_PATH}/T1")) == 1

    @pytest.mark.parametrize(
        "headers",
        [pytest.param(None, id="no-length"), pytest.param({"Content-Length": "10"}, id="wrong")],
    )
    async def test_streamed_body_past_the_cap_is_cut_off(
        self, fake_backend, small_cap_config, headers
    ):
        """A body that streams past the cap, whatever its length header says, is cut off."""
        chunks_pulled: list[int] = []
        fake_backend.answer(
            "GET", f"{REPOSITORY_PATH}/T1", streamed_response(chunks_pulled, 64, headers=headers)
        )

        with pytest.raises(repository_archive.ArchiveTooLargeError, match=r"\b5120\b.*\b4096\b"):
            await self.download(small_cap_config)

        assert len(chunks_pulled) == 5
        assert len(fake_backend.requests_to("GET", f"{REPOSITORY_PATH}/T1")) == 1


@pytest.mark.asyncio
async def test_cancelled_download_leaves_nothing_on_disk(
    fake_backend, backend_config, watched_disk
):
    """A run cancelled mid-download, as when its claim is lost, leaves nothing on disk."""
    request_sent = asyncio.Event()

    async def never_answer():
        request_sent.set()
        await asyncio.Event().wait()

    fake_backend.answer("GET", f"{REPOSITORY_PATH}/T1", never_answer)

    download = asyncio.create_task(
        backend_repository.download_repository_content(
            f"{REPOSITORY_ENDPOINT}/T1", backend_config, ["a.sol"], []
        )
    )
    await request_sent.wait()
    download.cancel()

    with pytest.raises(asyncio.CancelledError):
        await download
    assert list(watched_disk.iterdir()) == []


@pytest.mark.asyncio
async def test_cancelled_read_ends_at_once_and_leaves_nothing_on_disk(
    fake_backend, backend_config, watched_disk, monkeypatch
):
    """
    A run cancelled while its worker thread reads the archive ends at once; the thread goes on,
    and neither while it reads nor once it has finished is anything on disk.
    """
    archive = repository_zip({"contracts/Vault.sol": VAULT_SOURCE})
    loop = asyncio.get_running_loop()
    reading = asyncio.Event()
    release = threading.Event()
    real_open = zipfile.ZipFile.open

    def open_when_released(self, *args, **kwargs):
        loop.call_soon_threadsafe(reading.set)
        release.wait()
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", open_when_released)
    fake_backend.answer("GET", f"{REPOSITORY_PATH}/T1", httpx.Response(200, content=archive))

    download = asyncio.create_task(
        backend_repository.download_repository_content(
            f"{REPOSITORY_ENDPOINT}/T1", backend_config, ["contracts/Vault.sol"], []
        )
    )
    await reading.wait()
    download.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await download
        assert list(watched_disk.iterdir()) == []
    finally:
        # A held thread would keep the test run from ending.
        release.set()
        await loop.shutdown_default_executor()

    assert list(watched_disk.iterdir()) == []
