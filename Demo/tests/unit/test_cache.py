"""
Unit tests for loading a claimed task's context.
"""

import asyncio
import io
import logging
import struct
import tempfile
import threading
import tracemalloc
import zipfile
import zlib
from unittest.mock import AsyncMock

import httpx
import pytest

from app import task_utils
from app.judging_loop import JudgingFailure
from app.types import LanguageDefinition, default_languages
from tests.fake_backend import API_KEY, REPOSITORY_ENDPOINT, REPOSITORY_PATH, repository_zip

RUST = LanguageDefinition(slug="rust", name="Rust", source_patterns=["**/*.rs"])
VAULT_SOURCE = "contract Vault { function withdraw() public {} }"
VAULT_DOCS = "# Vault\nHolds deposits."


@pytest.fixture
def watched_disk(tmp_path, monkeypatch):
    """
    Point temporary files and the working directory at an empty folder, so a test can assert that
    the code under test wrote nothing to disk.
    """
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def zip_of(members: dict[str, str | bytes]) -> bytes:
    """Return a ZIP holding `members` under exactly the names given."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)

    return buffer.getvalue()


CENTRAL_DIRECTORY_SIGNATURE = b"PK\x01\x02"
LOCAL_HEADER_SIGNATURE = b"PK\x03\x04"


def patch_member_headers(
    archive: bytes, name: str, field_offsets: tuple[int, int], fmt: str, value: int
) -> bytes:
    """
    Overwrite one field of `name`'s local header and central directory entry, at the offsets
    given in that order, so a test can build an archive zipfile would never write.
    """
    patched = bytearray(archive)
    local_offset, central_offset = field_offsets
    encoded_name = name.encode()

    start = patched.find(LOCAL_HEADER_SIGNATURE)
    while start != -1:
        name_length = struct.unpack_from("<H", patched, start + 26)[0]
        if patched[start + 30 : start + 30 + name_length] == encoded_name:
            struct.pack_into(fmt, patched, start + local_offset, value)
        start = patched.find(LOCAL_HEADER_SIGNATURE, start + 4)

    start = patched.find(CENTRAL_DIRECTORY_SIGNATURE)
    while start != -1:
        name_length = struct.unpack_from("<H", patched, start + 28)[0]
        if patched[start + 46 : start + 46 + name_length] == encoded_name:
            struct.pack_into(fmt, patched, start + central_offset, value)
        start = patched.find(CENTRAL_DIRECTORY_SIGNATURE, start + 4)

    return bytes(patched)


def lying_size_zip(name: str, inflated_bytes: int, declared_bytes: int) -> bytes:
    """
    Return a ZIP whose member `name` inflates to `inflated_bytes` zero bytes, while its central
    directory entry declares `declared_bytes` and the CRC of that many zero bytes.
    """
    buffer = io.BytesIO()
    chunk = bytes(1024 * 1024)
    with (
        zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive,
        archive.open(name, "w") as member,
    ):
        for _ in range(inflated_bytes // len(chunk)):
            member.write(chunk)

    # Central directory entry: the CRC at offset 16, the uncompressed size at 24; the local
    # header's sizes are not what zipfile reads.
    archive = buffer.getvalue()
    archive = patch_member_headers(archive, name, (14, 16), "<I", zlib.crc32(bytes(declared_bytes)))
    return patch_member_headers(archive, name, (22, 24), "<I", declared_bytes)


def section(path: str, content: str) -> str:
    """One selected file as the model prompts take it."""
    return f"===== {path} =====\n{content}\n\n"


def record_member_reads(monkeypatch) -> list[str]:
    """Record the name of every archive member opened for reading."""
    opened: list[str] = []
    real_open = zipfile.ZipFile.open

    def recording_open(self, name, *args, **kwargs):
        opened.append(name.filename if isinstance(name, zipfile.ZipInfo) else name)
        return real_open(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", recording_open)
    return opened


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
class TestFetchTaskData:
    """Unit tests for fetch_task_data functionality."""

    @pytest.fixture
    def serve_archive(self, sample_task, fake_backend, run_config):
        """Serve `archive` as the sample task's repository from the FakeBackend."""

        def serve(archive: bytes) -> None:
            fake_backend.answer(
                "GET",
                f"{REPOSITORY_PATH}/{sample_task.taskId}",
                httpx.Response(200, content=archive),
            )

        return serve

    @pytest.fixture
    def serve_repository(self, serve_archive):
        """Serve `files` as the sample task's repository from the FakeBackend."""

        def serve(files: dict[str, str]) -> None:
            serve_archive(repository_zip(files))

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
        """
        A repository that cannot be downloaded in three attempts ends the run with that reason,
        after a wait between attempts and none after the last.
        """
        from app import judging_run

        monkeypatch.setattr(task_utils, "DOWNLOAD_RETRY_SECONDS", 0)
        sleep = AsyncMock()
        monkeypatch.setattr(task_utils.asyncio, "sleep", sleep)
        repository_path = f"{REPOSITORY_PATH}/{sample_task.taskId}"
        fake_backend.answer("GET", repository_path, *[httpx.Response(500) for _ in range(3)])

        with pytest.raises(JudgingFailure, match="The task's repository could not be downloaded"):
            await judging_run.fetch_task_data(sample_task)

        assert len(fake_backend.requests_to("GET", repository_path)) == 3
        assert sleep.await_count == 2

    async def test_archive_that_is_not_a_zip_is_not_downloaded_again(
        self, sample_task, fake_backend, run_config, monkeypatch
    ):
        """An archive that downloads but is not a ZIP fails the run after one request."""
        from app import judging_run

        monkeypatch.setattr(task_utils, "DOWNLOAD_RETRY_SECONDS", 0)
        repository_path = f"{REPOSITORY_PATH}/{sample_task.taskId}"
        fake_backend.answer_every("GET", repository_path, httpx.Response(200, content=b"not a zip"))

        with pytest.raises(JudgingFailure, match="The task's repository archive could not be read"):
            await judging_run.fetch_task_data(sample_task)

        assert len(fake_backend.requests_to("GET", repository_path)) == 1

    async def test_selected_files_past_their_budget_fail_the_run(
        self, serve_repository, sample_task, monkeypatch
    ):
        """Selected files larger than their budget fail the run with a reason that names no size."""
        from app import judging_run

        monkeypatch.setattr(task_utils, "MAX_SELECTED_CONTENT_BYTES", 10)
        serve_repository({"contracts/Vault.sol": VAULT_SOURCE})

        with pytest.raises(JudgingFailure) as raised:
            await judging_run.fetch_task_data(sample_task)

        assert raised.value.reason == "The task's selected files are too large"

    async def test_docs_past_their_budget_are_left_out(
        self, serve_repository, sample_task, monkeypatch, caplog
    ):
        """
        A selected doc that does not fit in what is left of the docs budget is left out with one
        warning naming it, its size and the budget; the docs before and after it are still read.
        """
        from app import judging_run

        monkeypatch.setattr(task_utils, "MAX_SELECTED_CONTENT_BYTES", 60)
        manual = "m" * 100
        sample_task.selectedDocs = ["docs/intro.md", "docs/manual.pdf", "docs/README.md"]
        serve_repository(
            {
                "contracts/Vault.sol": VAULT_SOURCE,
                "docs/intro.md": "Intro.",
                "docs/manual.pdf": manual,
                "docs/README.md": VAULT_DOCS,
            }
        )

        with caplog.at_level(logging.WARNING):
            result = await judging_run.fetch_task_data(sample_task)

        assert result.selectedFilesContent == section("contracts/Vault.sol", VAULT_SOURCE)
        assert result.selectedDocsContent == section("docs/intro.md", "Intro.") + section(
            "docs/README.md", VAULT_DOCS
        )
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.name == task_utils.__name__ and record.levelno == logging.WARNING
        ]
        assert len(warnings) == 1
        assert "docs/manual.pdf" in warnings[0]
        assert "100" in warnings[0]
        assert "60" in warnings[0]

    @pytest.mark.parametrize(
        "damage",
        [
            # General purpose flag bit 0, at offset 6 of the local header and 8 of the entry.
            pytest.param(((6, 8), "<H", 0x1), id="encrypted"),
            # Compression method, at offset 8 of the local header and 10 of the entry.
            pytest.param(((8, 10), "<H", 99), id="unknown-compression-method"),
            pytest.param(None, id="corrupt-deflate-stream"),
        ],
    )
    async def test_unreadable_selected_member_fails_the_run_as_unreadable(
        self, serve_archive, sample_task, damage
    ):
        """
        A selected member zipfile cannot open or inflate fails the run with the same reason as an
        archive that is not a ZIP.
        """
        from app import judging_run

        name = "repo-main/contracts/Vault.sol"
        archive = zip_of({name: VAULT_SOURCE, "repo-main/README.md": VAULT_DOCS})
        if damage is None:
            # 0b111 opens a deflate block of the reserved type, which zlib refuses.
            stream_start = archive.find(name.encode()) + len(name)
            archive = archive[:stream_start] + b"\xff\xff\xff\xff" + archive[stream_start + 4 :]
        else:
            field_offsets, fmt, value = damage
            archive = patch_member_headers(archive, name, field_offsets, fmt, value)
        serve_archive(archive)

        with pytest.raises(JudgingFailure) as raised:
            await judging_run.fetch_task_data(sample_task)

        assert raised.value.reason == "The task's repository archive could not be read"

    async def test_fetch_task_data_unreadable_files(self, serve_repository, sample_task):
        """Selected files that cannot be read leave nothing to judge against."""
        from app import judging_run

        serve_repository({"contracts/Other.sol": VAULT_SOURCE})

        with pytest.raises(JudgingFailure, match="None of the task's selected files could be read"):
            await judging_run.fetch_task_data(sample_task)

    async def test_repository_is_read_and_nothing_is_written_to_disk(
        self, sample_task, fake_backend, run_config, watched_disk
    ):
        """The selected files and docs come back from a real archive; nothing touches the disk."""
        from app import judging_run

        sample_task.selectedDocs = ["docs/README.md"]
        archive = repository_zip(
            {"contracts/Vault.sol": VAULT_SOURCE, "docs/README.md": VAULT_DOCS}
        )
        repository_path = f"{REPOSITORY_PATH}/{sample_task.taskId}"
        fake_backend.answer("GET", repository_path, httpx.Response(200, content=archive))

        result = await judging_run.fetch_task_data(sample_task)

        assert result.selectedFilesContent == section("contracts/Vault.sol", VAULT_SOURCE)
        assert result.selectedDocsContent == section("docs/README.md", VAULT_DOCS)
        assert list(watched_disk.iterdir()) == []
        [request] = fake_backend.requests_to("GET", repository_path)
        assert request.api_key == API_KEY

    async def test_task_id_stays_one_url_segment(self, sample_task, fake_backend, run_config):
        """A task id cannot change the path the backend key is sent to."""
        from app import judging_run

        sample_task.taskId = "../findings?all=1"
        escaped_path = f"{REPOSITORY_PATH}/..%2Ffindings%3Fall%3D1"
        archive = repository_zip({"contracts/Vault.sol": VAULT_SOURCE})
        fake_backend.answer("GET", escaped_path, httpx.Response(200, content=archive))

        await judging_run.fetch_task_data(sample_task)

        assert [request.path for request in fake_backend.sent] == [escaped_path]


@pytest.mark.parametrize(
    ("archive_root", "extra_member"),
    [
        pytest.param("repo-main/", None, id="one-top-level-directory"),
        pytest.param("", "other-root/notes.txt", id="two-top-level-directories"),
        pytest.param("", "LICENSE", id="loose-files"),
    ],
)
def test_selected_files_and_docs_are_read_in_order(archive_root, extra_member):
    """
    The selected files and docs come back in the order selected, each under its own header,
    whether the repository sits in one top-level directory or at the archive's top level.
    """
    members: dict[str, str | bytes] = {
        f"{archive_root}contracts/Vault.sol": VAULT_SOURCE,
        f"{archive_root}contracts/Token.sol": "contract Token {}",
        f"{archive_root}docs/README.md": VAULT_DOCS,
        f"{archive_root}docs/legacy.txt": "caf\xe9".encode("latin-1"),
    }
    if extra_member is not None:
        members[extra_member] = "not selected"

    content = task_utils.read_repository_archive(
        io.BytesIO(zip_of(members)),
        ["contracts/Token.sol", "contracts/Vault.sol"],
        ["docs/README.md", "docs/legacy.txt"],
    )

    assert content.selectedFilesContent == section(
        "contracts/Token.sol", "contract Token {}"
    ) + section("contracts/Vault.sol", VAULT_SOURCE)
    assert content.selectedDocsContent == section("docs/README.md", VAULT_DOCS) + section(
        "docs/legacy.txt", "caf\xe9"
    )


@pytest.mark.parametrize(
    "missing_path",
    [
        pytest.param("contracts/Missing.sol", id="no-such-member"),
        pytest.param("contracts", id="directory"),
        pytest.param("../secret.env", id="parent"),
        pytest.param("contracts/../../secret.env", id="parent-after-normalising"),
        pytest.param("/etc/passwd", id="absolute"),
        pytest.param("contracts/Vault.sol\x00../../secret.env", id="nul-byte"),
    ],
)
def test_selected_path_without_a_member_is_skipped(caplog, missing_path):
    """
    A selected path that names no file in the archive is skipped with a warning naming it, and the
    path beside it is still read.
    """
    archive = zip_of(
        {
            "repo-main/contracts/": "",
            "repo-main/contracts/Vault.sol": VAULT_SOURCE,
            "repo-main/secret.env": "BACKEND_API_KEY=leaked",
        }
    )

    with caplog.at_level(logging.WARNING):
        content = task_utils.read_repository_archive(
            io.BytesIO(archive), [missing_path, "contracts/Vault.sol"], []
        )

    assert content.selectedFilesContent == section("contracts/Vault.sol", VAULT_SOURCE)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert missing_path in warnings[0] or repr(missing_path) in warnings[0]


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("./contracts/Vault.sol", id="leading-dot"),
        pytest.param("contracts//Vault.sol", id="double-slash"),
        pytest.param("contracts/./Vault.sol", id="inner-dot"),
        pytest.param("contracts/../contracts/Vault.sol", id="inner-parent"),
    ],
)
def test_selected_path_is_normalised_before_it_is_looked_up(path):
    """A selected path naming its file in another spelling reads that file, under the path given."""
    archive = zip_of({"repo-main/contracts/Vault.sol": VAULT_SOURCE})

    content = task_utils.read_repository_archive(io.BytesIO(archive), [path], [])

    assert content.selectedFilesContent == section(path, VAULT_SOURCE)


def test_member_is_read_no_further_than_its_declared_size():
    """
    A member whose stream inflates far past the size its central directory entry declares is
    read to that size only, without inflating the rest of the stream.
    """
    name = "repo-main/contracts/Vault.sol"
    archive = lying_size_zip(name, inflated_bytes=64 * 1024 * 1024, declared_bytes=10)

    tracemalloc.start()
    try:
        content = task_utils.read_repository_archive(
            io.BytesIO(archive), ["contracts/Vault.sol"], []
        )
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert content.selectedFilesContent == section("contracts/Vault.sol", "\x00" * 10)
    assert peak_bytes < 16 * 1024 * 1024


def test_selected_files_past_their_budget_are_refused_unread(monkeypatch):
    """
    Selected files whose declared sizes together pass their budget are refused before any member
    is read, with an error naming the sum and the budget.
    """
    monkeypatch.setattr(task_utils, "MAX_SELECTED_CONTENT_BYTES", 60)
    archive = repository_zip(
        {"contracts/Vault.sol": VAULT_SOURCE, "contracts/Token.sol": "contract Token {}"}
    )
    opened = record_member_reads(monkeypatch)
    selected_size = len(VAULT_SOURCE) + len("contract Token {}")

    with pytest.raises(
        task_utils.SelectedFilesTooLargeError, match=rf"\b{selected_size}\b.*\b60\b"
    ):
        task_utils.read_repository_archive(
            io.BytesIO(archive), ["contracts/Vault.sol", "contracts/Token.sol"], []
        )

    assert opened == []


def test_files_and_docs_each_have_their_own_budget(monkeypatch):
    """Files and docs each within the budget are read in full, though together they pass it."""
    monkeypatch.setattr(task_utils, "MAX_SELECTED_CONTENT_BYTES", 60)
    archive = repository_zip({"contracts/Vault.sol": VAULT_SOURCE, "docs/README.md": VAULT_DOCS})
    assert len(VAULT_SOURCE) + len(VAULT_DOCS) > 60

    content = task_utils.read_repository_archive(
        io.BytesIO(archive), ["contracts/Vault.sol"], ["docs/README.md"]
    )

    assert content.selectedFilesContent == section("contracts/Vault.sol", VAULT_SOURCE)
    assert content.selectedDocsContent == section("docs/README.md", VAULT_DOCS)


def test_unselected_member_neither_counts_nor_is_read(monkeypatch):
    """A huge member the task does not select stays out of the cap and is never read."""
    monkeypatch.setattr(task_utils, "MAX_SELECTED_CONTENT_BYTES", 1000)
    archive = repository_zip({"contracts/Vault.sol": VAULT_SOURCE, "data/huge.bin": "0" * 10**6})
    opened = record_member_reads(monkeypatch)

    content = task_utils.read_repository_archive(io.BytesIO(archive), ["contracts/Vault.sol"], [])

    assert content.selectedFilesContent == section("contracts/Vault.sol", VAULT_SOURCE)
    assert opened == ["repo-main/contracts/Vault.sol"]


@pytest.mark.asyncio
class TestDownloadCap:
    """A download past `archive_max_bytes` is refused once, without being retried."""

    @pytest.fixture
    def small_cap_config(self, backend_config, monkeypatch):
        """Settings allowing an archive of 4 KiB, with no wait between attempts."""
        monkeypatch.setattr(task_utils, "DOWNLOAD_RETRY_SECONDS", 0)
        return backend_config.model_copy(update={"archive_max_bytes": 4096})

    async def download(self, config):
        """Download the repository of task T1 with `config`."""
        return await task_utils.download_repository_content(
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

        with pytest.raises(task_utils.ArchiveTooLargeError, match=r"\b8192\b.*\b4096\b"):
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

        with pytest.raises(task_utils.ArchiveTooLargeError, match=r"\b5120\b.*\b4096\b"):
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
        task_utils.download_repository_content(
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
        task_utils.download_repository_content(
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
