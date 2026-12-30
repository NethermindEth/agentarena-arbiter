"""
Unit tests for reading a repository ZIP held in memory: the repository root, the selected paths,
the budgets, the members read and refused, and the central directory's cap.
"""

import functools
import io
import logging
import struct
import tracemalloc
import zipfile

import pytest

from app import repository_archive
from tests.archives import (
    OTHER_COMPRESSION_METHODS,
    VAULT_DOCS,
    VAULT_SOURCE,
    lying_size_zip,
    section,
    zip_of,
)
from tests.fake_backend import repository_zip


def many_entries_zip(entry_count: int) -> bytes:
    """
    Return a stored ZIP of `contracts/Vault.sol` under `repo-main/` and `entry_count` empty files
    beside it; past 65,535 entries zipfile writes the zip64 end records.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("repo-main/contracts/Vault.sol", VAULT_SOURCE)
        for index in range(entry_count):
            archive.writestr(f"repo-main/src/dir{index // 1000}/file{index % 1000}.sol", b"")

    return buffer.getvalue()


def zip64_with_unset_directory_size(entry_count: int) -> bytes:
    """
    Return `many_entries_zip(entry_count)` with the end record's 32-bit directory size, at offset
    12 of the last 22 bytes, set to 0xFFFFFFFF as other tools write it in a zip64 archive, so only
    the zip64 record holds the size.
    """
    archive = bytearray(many_entries_zip(entry_count))
    struct.pack_into("<I", archive, len(archive) - 22 + 12, 0xFFFFFFFF)
    return bytes(archive)


def commented_zip() -> bytes:
    """Return an ordinary ZIP with an archive comment after its end record."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("repo-main/contracts/Vault.sol", VAULT_SOURCE)
        archive.comment = b"built by a test, " * 100

    return buffer.getvalue()


def central_directory_size(archive: bytes) -> int:
    """
    Return the bytes zipfile parsed as the central directory of `archive`: for each entry, the
    46 fixed bytes, then its raw name, extra field and comment. zipfile parses entries until it
    has used exactly the size it read from the end records, so this is that size.
    """
    with zipfile.ZipFile(io.BytesIO(archive)) as repository:
        return sum(
            46
            + len(info.orig_filename.encode("utf-8" if info.flag_bits & 0x800 else "cp437"))
            + len(info.extra)
            + len(info.comment)
            for info in repository.infolist()
        )


def record_member_reads(monkeypatch) -> list[str]:
    """Record the name of every archive member opened for reading."""
    opened: list[str] = []
    real_open = zipfile.ZipFile.open

    def recording_open(self, name, *args, **kwargs):
        opened.append(name.filename if isinstance(name, zipfile.ZipInfo) else name)
        return real_open(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", recording_open)
    return opened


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

    content = repository_archive.read_repository_archive(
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
        content = repository_archive.read_repository_archive(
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

    content = repository_archive.read_repository_archive(io.BytesIO(archive), [path], [])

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
        content = repository_archive.read_repository_archive(
            io.BytesIO(archive), ["contracts/Vault.sol"], []
        )
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert content.selectedFilesContent == section("contracts/Vault.sol", "\x00" * 10)
    assert peak_bytes < 16 * 1024 * 1024


@pytest.mark.parametrize("selected_as", ["file", "doc"])
@pytest.mark.parametrize("compression", OTHER_COMPRESSION_METHODS)
def test_member_of_another_compression_method_is_refused_unopened(
    compression, selected_as, monkeypatch
):
    """
    A selected file or doc compressed with neither stored nor deflate is refused before it is
    opened, with an error naming it and its method, however far its stream would inflate.
    """
    name = "repo-main/contracts/Vault.sol"
    archive = lying_size_zip(
        name, inflated_bytes=64 * 1024 * 1024, declared_bytes=10, compression=compression
    )
    buffer = io.BytesIO(archive)
    with zipfile.ZipFile(buffer, "a") as archive_with_source:
        archive_with_source.writestr("repo-main/contracts/Token.sol", "contract Token {}")
    selected_files = ["contracts/Vault.sol"] if selected_as == "file" else ["contracts/Token.sol"]
    selected_docs = ["contracts/Vault.sol"] if selected_as == "doc" else []
    opened = record_member_reads(monkeypatch)

    tracemalloc.start()
    try:
        with pytest.raises(zipfile.BadZipFile, match=rf"'{name}'.*\b{compression}\b"):
            repository_archive.read_repository_archive(buffer, selected_files, selected_docs)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert name not in opened
    assert peak_bytes < 16 * 1024 * 1024


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_stored_and_deflated_members_are_read(compression):
    """A selected file and doc, stored or deflated, are read in full."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        archive.writestr("repo-main/contracts/Vault.sol", VAULT_SOURCE)
        archive.writestr("repo-main/docs/README.md", VAULT_DOCS)

    content = repository_archive.read_repository_archive(
        io.BytesIO(buffer.getvalue()), ["contracts/Vault.sol"], ["docs/README.md"]
    )

    assert content.selectedFilesContent == section("contracts/Vault.sol", VAULT_SOURCE)
    assert content.selectedDocsContent == section("docs/README.md", VAULT_DOCS)


def test_selected_files_past_their_budget_are_refused_unread(monkeypatch):
    """
    Selected files whose declared sizes together pass their budget are refused before any member
    is read, with an error naming the sum and the budget.
    """
    monkeypatch.setattr(repository_archive, "MAX_SELECTED_CONTENT_BYTES", 60)
    archive = repository_zip(
        {"contracts/Vault.sol": VAULT_SOURCE, "contracts/Token.sol": "contract Token {}"}
    )
    opened = record_member_reads(monkeypatch)
    selected_size = len(VAULT_SOURCE) + len("contract Token {}")

    with pytest.raises(
        repository_archive.SelectedFilesTooLargeError, match=rf"\b{selected_size}\b.*\b60\b"
    ):
        repository_archive.read_repository_archive(
            io.BytesIO(archive), ["contracts/Vault.sol", "contracts/Token.sol"], []
        )

    assert opened == []


def test_files_and_docs_each_have_their_own_budget(monkeypatch):
    """Files and docs each within the budget are read in full, though together they pass it."""
    monkeypatch.setattr(repository_archive, "MAX_SELECTED_CONTENT_BYTES", 60)
    archive = repository_zip({"contracts/Vault.sol": VAULT_SOURCE, "docs/README.md": VAULT_DOCS})
    assert len(VAULT_SOURCE) + len(VAULT_DOCS) > 60

    content = repository_archive.read_repository_archive(
        io.BytesIO(archive), ["contracts/Vault.sol"], ["docs/README.md"]
    )

    assert content.selectedFilesContent == section("contracts/Vault.sol", VAULT_SOURCE)
    assert content.selectedDocsContent == section("docs/README.md", VAULT_DOCS)


def test_unselected_member_neither_counts_nor_is_read(monkeypatch):
    """A huge member the task does not select stays out of the cap and is never read."""
    monkeypatch.setattr(repository_archive, "MAX_SELECTED_CONTENT_BYTES", 1000)
    archive = repository_zip({"contracts/Vault.sol": VAULT_SOURCE, "data/huge.bin": "0" * 10**6})
    opened = record_member_reads(monkeypatch)

    content = repository_archive.read_repository_archive(
        io.BytesIO(archive), ["contracts/Vault.sol"], []
    )

    assert content.selectedFilesContent == section("contracts/Vault.sol", VAULT_SOURCE)
    assert opened == ["repo-main/contracts/Vault.sol"]


@pytest.mark.parametrize(
    "build_archive",
    [
        pytest.param(lambda: zip_of({"repo-main/contracts/Vault.sol": VAULT_SOURCE}), id="small"),
        pytest.param(functools.partial(zip64_with_unset_directory_size, 70_000), id="zip64"),
        pytest.param(commented_zip, id="archive-comment"),
    ],
)
def test_declared_central_directory_size_is_the_size_zipfile_reads(build_archive):
    """
    The central directory size read from the archive's tail is the size zipfile parses, from the
    end record, the zip64 end record, or an end record followed by a comment; the buffer's
    position is left where it was.
    """
    archive = build_archive()
    buffer = io.BytesIO(archive)
    buffer.seek(7)

    declared_size = repository_archive._declared_central_directory_size(buffer)

    assert declared_size == central_directory_size(archive)
    assert buffer.tell() == 7


def test_bytes_that_are_not_a_zip_have_no_declared_central_directory():
    """Bytes with no end record declare no directory size, and zipfile refuses them itself."""
    buffer = io.BytesIO(b"not a zip")

    assert repository_archive._declared_central_directory_size(buffer) is None
    with pytest.raises(zipfile.BadZipFile):
        repository_archive.read_repository_archive(buffer, ["contracts/Vault.sol"], [])


def read_vault_with_peak_memory(
    archive: bytes,
) -> tuple[repository_archive.RepositoryContent | None, int]:
    """
    Read `contracts/Vault.sol` from `archive`, returning what was read, or None when the archive
    was refused as too large, and the peak memory traced while reading.
    """
    tracemalloc.start()
    try:
        try:
            content = repository_archive.read_repository_archive(
                io.BytesIO(archive), ["contracts/Vault.sol"], []
            )
        except repository_archive.ArchiveTooLargeError:
            content = None
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    return content, peak_bytes


def test_central_directory_past_its_cap_is_refused_before_it_is_loaded(monkeypatch):
    """
    An archive of 100,000 entries, read normally under the default cap at a cost of tens of MiB,
    is refused under a smaller cap for a few MiB at most: the directory is never loaded.
    """
    archive = many_entries_zip(100_000)

    content, open_peak_bytes = read_vault_with_peak_memory(archive)
    monkeypatch.setattr(repository_archive, "MAX_CENTRAL_DIRECTORY_BYTES", 1024 * 1024)
    refused, refusal_peak_bytes = read_vault_with_peak_memory(archive)

    assert content is not None
    assert content.selectedFilesContent == section("contracts/Vault.sol", VAULT_SOURCE)
    assert open_peak_bytes > 32 * 1024 * 1024
    assert refused is None
    assert refusal_peak_bytes < 4 * 1024 * 1024


def test_central_directory_past_its_cap_is_refused_naming_its_size_and_the_cap(monkeypatch):
    """A directory one byte past its cap is refused with an error naming its size and the cap."""
    archive = zip_of({"repo-main/contracts/Vault.sol": VAULT_SOURCE})
    directory_size = central_directory_size(archive)
    cap = directory_size - 1
    monkeypatch.setattr(repository_archive, "MAX_CENTRAL_DIRECTORY_BYTES", cap)

    with pytest.raises(
        repository_archive.ArchiveTooLargeError, match=rf"\b{directory_size}\b.*\b{cap}\b"
    ):
        repository_archive.read_repository_archive(io.BytesIO(archive), ["contracts/Vault.sol"], [])


def test_central_directory_at_its_cap_is_read(monkeypatch):
    """An archive whose directory is exactly as large as its cap is read normally."""
    archive = zip_of({"repo-main/contracts/Vault.sol": VAULT_SOURCE})
    monkeypatch.setattr(
        repository_archive, "MAX_CENTRAL_DIRECTORY_BYTES", central_directory_size(archive)
    )

    content = repository_archive.read_repository_archive(
        io.BytesIO(archive), ["contracts/Vault.sol"], []
    )

    assert content.selectedFilesContent == section("contracts/Vault.sol", VAULT_SOURCE)
