"""
Unit tests for loading a claimed task's context through `fetch_task_data`: the repository it
downloads and reads, the languages it carries and the reason each failure ends the run with.
"""

import functools
import io
import logging
import os
import struct
import zipfile
from unittest.mock import AsyncMock

import httpx
import pytest

from app import backend_repository, repository_archive
from app.judging_loop import JudgingFailure
from app.types import LanguageDefinition, default_languages
from tests.archives import (
    OTHER_COMPRESSION_METHODS,
    VAULT_DOCS,
    VAULT_SOURCE,
    lying_size_zip,
    patch_member_headers,
    section,
    zip_of,
)
from tests.fake_backend import API_KEY, REPOSITORY_PATH, repository_zip

RUST = LanguageDefinition(slug="rust", name="Rust", source_patterns=["**/*.rs"])


def truncated_member_zip(name: str) -> bytes:
    """
    Return a ZIP whose one deflated member `name` holds only the first 1000 bytes of its stream,
    followed by the central directory, which is valid apart from that member's declared sizes and
    so points at where it now starts.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, os.urandom(60_000))

    archive = buffer.getvalue()
    # The one local header is at offset 0, its name and extra field lengths at 26 and 28; the
    # end of central directory record is the last 22 bytes, the directory's offset at 16.
    name_length, extra_length = struct.unpack_from("<HH", archive, 26)
    data_end = 30 + name_length + extra_length + 1000
    end_record_start = len(archive) - 22
    central_directory_start = struct.unpack_from("<I", archive, end_record_start + 16)[0]

    truncated = bytearray(archive[:data_end] + archive[central_directory_start:])
    struct.pack_into("<I", truncated, len(truncated) - 22 + 16, data_end)
    return bytes(truncated)


def member_past_archive_end_zip(name: str) -> bytes:
    """
    Return a ZIP whose deflated member `name` declares more compressed bytes than the archive
    holds after its header, so its read runs out of archive before it has its declared size.

    zipfile refuses a member whose declared data passes the next local header or the central
    directory, unless another entry shares its header offset, when it only warns; so a second
    entry is pointed at `name`'s header. The stream opens a stored deflate block of 65535 bytes
    holding 1000 zero bytes, so zlib takes the headers and the central directory after them as
    block content rather than refusing them.
    """
    stored_block = b"\x00" + struct.pack("<HH", 0xFFFF, 0x0000) + bytes(1000)
    other_name = "repo-main/README.md"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr(name, stored_block)
        archive.writestr(other_name, VAULT_DOCS)

    # Compression method at 8 of the local header and 10 of the entry; the entry's compressed
    # size at 20, uncompressed size at 24 and local header offset at 42.
    archive = patch_member_headers(buffer.getvalue(), name, (8, 10), "<H", zipfile.ZIP_DEFLATED)
    archive = patch_member_headers(archive, name, (None, 20), "<I", 10 * len(archive))
    archive = patch_member_headers(archive, name, (None, 24), "<I", 0xFFFF)
    return patch_member_headers(archive, other_name, (None, 42), "<I", 0)


def invalid_utf8_name_zip(name: str) -> bytes:
    """
    Return a ZIP whose member `name` has a local header that sets the UTF-8 name flag (bit 11 of
    the general purpose flag, at offset 6) over a name whose first byte is 0xFF, never valid in
    UTF-8; its central directory entry keeps the valid name, so the member is found and opened.
    """
    archive = zip_of({name: VAULT_SOURCE, "repo-main/README.md": VAULT_DOCS})
    archive = patch_member_headers(archive, name, (6, 8), "<H", 0x800)
    # The local header precedes the entry, so the first copy of the name is the local header's.
    local_name_start = archive.find(name.encode())
    return archive[:local_name_start] + b"\xff" + archive[local_name_start + 1 :]


def invalid_utf8_central_name_zip(name: str) -> bytes:
    """
    Return a ZIP whose member `name` is valid and selected, beside an unselected member whose
    central directory entry sets the UTF-8 name flag (bit 11 of the general purpose flag, at
    offset 8) over a name whose first byte is 0xFF; its local header is left valid, so only the
    directory zipfile parses when it opens the archive is wrong.
    """
    unselected_name = "repo-main/lib/Helper.sol"
    archive = zip_of({name: VAULT_SOURCE, unselected_name: VAULT_SOURCE})
    archive = patch_member_headers(archive, unselected_name, (None, 8), "<H", 0x800)
    # The local header precedes the entry, so the last copy of the name is the entry's.
    central_name_start = archive.rfind(unselected_name.encode())
    return archive[:central_name_start] + b"\xff" + archive[central_name_start + 1 :]


def newer_zip_version_entry_zip(name: str) -> bytes:
    """
    Return a ZIP whose member `name` is valid and selected, beside an unselected member whose
    central directory entry declares it needs ZIP version 9.9 (the version needed, at offset 6),
    above the newest zipfile reads, which zipfile refuses while opening the archive.
    """
    unselected_name = "repo-main/lib/Helper.sol"
    archive = zip_of({name: VAULT_SOURCE, unselected_name: VAULT_SOURCE})
    return patch_member_headers(archive, unselected_name, (None, 6), "<H", 99)


def header_before_archive_start_zip(name: str) -> bytes:
    """
    Return a ZIP whose end record declares the central directory 1000 bytes further on than it
    lies. zipfile takes the difference for data prepended to the archive and moves every header
    offset back by it, so the selected member `name`, the first, has its local header 1000 bytes
    before the archive's start and opening it seeks to a negative offset.
    """
    archive = bytearray(zip_of({name: VAULT_SOURCE, "repo-main/README.md": VAULT_DOCS}))
    # The end record is the last 22 bytes; the central directory's offset is at 16 of it.
    directory_offset_at = len(archive) - 22 + 16
    directory_offset = struct.unpack_from("<I", archive, directory_offset_at)[0]
    struct.pack_into("<I", archive, directory_offset_at, directory_offset + 1000)
    return bytes(archive)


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

        monkeypatch.setattr(backend_repository, "DOWNLOAD_RETRY_SECONDS", 0)
        sleep = AsyncMock()
        monkeypatch.setattr(backend_repository.asyncio, "sleep", sleep)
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

        monkeypatch.setattr(backend_repository, "DOWNLOAD_RETRY_SECONDS", 0)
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

        monkeypatch.setattr(repository_archive, "MAX_SELECTED_CONTENT_BYTES", 10)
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

        monkeypatch.setattr(repository_archive, "MAX_SELECTED_CONTENT_BYTES", 60)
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
            if record.name == repository_archive.__name__ and record.levelno == logging.WARNING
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
            # General purpose flag bit 6, strong encryption, which zipfile does not implement.
            pytest.param(((6, 8), "<H", 0x40), id="strong-encryption"),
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

    @pytest.mark.parametrize(
        "build_archive",
        [
            *[
                pytest.param(
                    functools.partial(
                        lying_size_zip,
                        inflated_bytes=64 * 1024 * 1024,
                        declared_bytes=10,
                        compression=method.values[0],
                    ),
                    id=f"{method.id}-member",
                )
                for method in OTHER_COMPRESSION_METHODS
            ],
            pytest.param(truncated_member_zip, id="truncated-member"),
            pytest.param(member_past_archive_end_zip, id="member-past-archive-end"),
        ],
    )
    @pytest.mark.filterwarnings("ignore:Overlapped entries")
    async def test_member_not_read_in_full_fails_the_run_as_unreadable(
        self, serve_archive, sample_task, build_archive
    ):
        """
        A selected member compressed with neither stored nor deflate, or whose data ends before
        its declared compressed size, fails the run as an archive that cannot be read.
        """
        from app import judging_run

        serve_archive(build_archive("repo-main/contracts/Vault.sol"))

        with pytest.raises(JudgingFailure) as raised:
            await judging_run.fetch_task_data(sample_task)

        assert raised.value.reason == "The task's repository archive could not be read"

    async def test_member_with_an_invalid_utf8_local_name_fails_the_run_as_unreadable(
        self, serve_archive, sample_task
    ):
        """
        A selected member whose local header flags its name as UTF-8 over bytes that are not
        UTF-8 fails the run as an archive that cannot be read.
        """
        from app import judging_run

        serve_archive(invalid_utf8_name_zip("repo-main/contracts/Vault.sol"))

        with pytest.raises(JudgingFailure) as raised:
            await judging_run.fetch_task_data(sample_task)

        assert raised.value.reason == "The task's repository archive could not be read"

    async def test_unselected_member_with_an_invalid_utf8_central_name_fails_the_run_as_unreadable(
        self, serve_archive, sample_task
    ):
        """
        An archive with a member, selected or not, whose central directory entry flags its name
        as UTF-8 over bytes that are not UTF-8 fails the run as an archive that cannot be read,
        since zipfile refuses it while opening the archive.
        """
        from app import judging_run

        serve_archive(invalid_utf8_central_name_zip("repo-main/contracts/Vault.sol"))

        with pytest.raises(JudgingFailure) as raised:
            await judging_run.fetch_task_data(sample_task)

        assert raised.value.reason == "The task's repository archive could not be read"

    async def test_unselected_member_needing_a_newer_zip_version_fails_the_run_as_unreadable(
        self, serve_archive, sample_task
    ):
        """
        An archive with a member, selected or not, whose central directory entry needs a newer
        ZIP version than zipfile reads fails the run as an archive that cannot be read, since
        zipfile refuses it while opening the archive.
        """
        from app import judging_run

        serve_archive(newer_zip_version_entry_zip("repo-main/contracts/Vault.sol"))

        with pytest.raises(JudgingFailure) as raised:
            await judging_run.fetch_task_data(sample_task)

        assert raised.value.reason == "The task's repository archive could not be read"

    async def test_member_with_a_header_before_the_archive_start_fails_the_run_as_unreadable(
        self, serve_archive, sample_task
    ):
        """
        A selected member whose local header the end record's offsets put before the archive's
        start fails the run as an archive that cannot be read.
        """
        from app import judging_run

        serve_archive(header_before_archive_start_zip("repo-main/contracts/Vault.sol"))

        with pytest.raises(JudgingFailure) as raised:
            await judging_run.fetch_task_data(sample_task)

        assert raised.value.reason == "The task's repository archive could not be read"

    async def test_central_directory_past_its_cap_fails_the_run_once(
        self, sample_task, fake_backend, run_config, monkeypatch
    ):
        """
        An archive whose central directory is declared larger than its cap fails the run as too
        large, after one download request.
        """
        from app import judging_run

        monkeypatch.setattr(backend_repository, "DOWNLOAD_RETRY_SECONDS", 0)
        monkeypatch.setattr(repository_archive, "MAX_CENTRAL_DIRECTORY_BYTES", 100)
        repository_path = f"{REPOSITORY_PATH}/{sample_task.taskId}"
        archive = repository_zip(
            {"contracts/Vault.sol": VAULT_SOURCE, "docs/README.md": VAULT_DOCS}
        )
        fake_backend.answer_every("GET", repository_path, httpx.Response(200, content=archive))

        with pytest.raises(JudgingFailure) as raised:
            await judging_run.fetch_task_data(sample_task)

        assert raised.value.reason == "The task's repository archive is too large"
        assert len(fake_backend.requests_to("GET", repository_path)) == 1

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
