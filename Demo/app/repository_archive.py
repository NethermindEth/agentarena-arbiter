"""
Reading a task's repository ZIP held in memory: the selected files and docs, found under the
repository root and read under size caps, with the central directory's declared size checked
before zipfile loads it. Nothing is written to disk.
"""

import io
import logging
import posixpath
import struct
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import IO

from pydantic import BaseModel

logger = logging.getLogger(__name__)

# Far above what fits a model prompt; the selected files and the selected docs each have a budget
# of this size.
MAX_SELECTED_CONTENT_BYTES = 16 * 1024 * 1024

# An entry takes at least 46 bytes of the central directory and about 600 bytes of memory once
# zipfile loads it; a repository to audit has thousands of files, not hundreds of thousands.
MAX_CENTRAL_DIRECTORY_BYTES = 16 * 1024 * 1024

# The end records that declare the central directory's size, as the ZIP format lays them out.
_END_RECORD = struct.Struct("<4s4H2LH")
_END_RECORD_SIGNATURE = b"PK\x05\x06"
_MAX_ARCHIVE_COMMENT_BYTES = 0xFFFF
_ZIP64_LOCATOR = struct.Struct("<4sLQL")
_ZIP64_LOCATOR_SIGNATURE = b"PK\x06\x07"
_ZIP64_END_RECORD = struct.Struct("<4sQ2H2L4Q")
_ZIP64_END_RECORD_SIGNATURE = b"PK\x06\x06"

# The compression methods a member is read in; `_read_member` says why only these.
_READ_COMPRESSION_METHODS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})

# What zipfile raises besides BadZipFile on archive bytes it cannot parse. Loading the central
# directory: a name flagged as UTF-8 that is not, an entry needing a newer ZIP version than
# zipfile reads. Opening or reading a stored or deflated member: an encrypted member, a flag for
# strong encryption or patched data, a local header name flagged as UTF-8 that is not, a header
# offset the end record's offsets put before the archive's start (a negative seek), a corrupt
# deflate stream, data that ends before its declared compressed size.
_UNREADABLE_ARCHIVE_ERRORS = (
    RuntimeError,
    NotImplementedError,
    UnicodeDecodeError,
    ValueError,
    zlib.error,
    EOFError,
)


@contextmanager
def _unreadable_as_bad_zip(member_name: str | None = None) -> Iterator[None]:
    """
    Turn what zipfile raises on archive bytes it cannot parse into `zipfile.BadZipFile`, naming
    the member when there is one. Only zipfile's calls on the archive run inside it, so a defect
    in this module's own code still surfaces as itself.

    Raises:
        zipfile.BadZipFile: in place of any of `_UNREADABLE_ARCHIVE_ERRORS`
    """
    try:
        yield
    except _UNREADABLE_ARCHIVE_ERRORS as error:
        subject = "Repository archive" if member_name is None else f"Member {member_name!r}"
        raise zipfile.BadZipFile(f"{subject} could not be read: {error}") from error


class RepositoryContent(BaseModel, frozen=True):
    """The text of a task's selected files and selected docs, as the model prompts take it."""

    selectedFilesContent: str
    selectedDocsContent: str


class ArchiveTooLargeError(Exception):
    """
    A repository archive larger than `archive_max_bytes` allows, or whose central directory is
    declared larger than `MAX_CENTRAL_DIRECTORY_BYTES`.
    """


class SelectedFilesTooLargeError(Exception):
    """A task's selected files, declared together larger than `MAX_SELECTED_CONTENT_BYTES`."""


@dataclass(frozen=True)
class SelectedMember:
    """A selected path and the archive member holding it."""

    path: str
    info: zipfile.ZipInfo


def _zip64_central_directory_size(archive: IO[bytes], end_record_offset: int) -> int | None:
    """
    Return the central directory size the zip64 end record declares, found as
    `zipfile._EndRecData64` finds it from the end record at `end_record_offset`: through the
    locator in the 20 bytes before that record, or at the place the locator leaves for it when the
    locator's offset does not hold one. Return None when the locator is not followed by a
    consistent zip64 end record, which zipfile refuses before it reads the directory.
    """
    locator_offset = end_record_offset - _ZIP64_LOCATOR.size
    archive.seek(locator_offset)
    _, disk, zip64_end_record_offset, disk_count = _ZIP64_LOCATOR.unpack(
        archive.read(_ZIP64_LOCATOR.size)
    )
    if disk != 0 or disk_count > 1:
        return None

    expected_offset = locator_offset - _ZIP64_END_RECORD.size
    if zip64_end_record_offset > expected_offset:
        return None

    archive.seek(zip64_end_record_offset)
    record = archive.read(_ZIP64_END_RECORD.size)
    extensible_data_bytes = expected_offset - zip64_end_record_offset
    if not record.startswith(_ZIP64_END_RECORD_SIGNATURE) and extensible_data_bytes != 0:
        archive.seek(expected_offset)
        record = archive.read(_ZIP64_END_RECORD.size)
        extensible_data_bytes = 0

    if not record.startswith(_ZIP64_END_RECORD_SIGNATURE):
        return None

    _, record_size, *_, directory_size, directory_offset = _ZIP64_END_RECORD.unpack(record)
    # The record size counts neither its signature nor itself, 12 bytes.
    if (
        directory_offset + directory_size != zip64_end_record_offset
        or record_size + 12 != _ZIP64_END_RECORD.size + extensible_data_bytes
    ):
        return None

    return directory_size


def _declared_central_directory_size(archive: IO[bytes]) -> int | None:
    """
    Return the central directory size the archive's end records declare, the bytes
    `zipfile.ZipFile` reads and parses as the directory, or None when they declare none zipfile
    would use, so it refuses the archive itself. The records are found as `zipfile._EndRecData`
    finds them, since any other reading could pass a size zipfile does not use: the end record
    in the last 22 bytes when it carries no comment, else the last end record signature in the
    final 22 + 65535 bytes; then the zip64 end record whenever a zip64 locator precedes it,
    whatever its 32-bit size says. The archive's position is left as it was.
    """
    position = archive.tell()
    try:
        archive_size = archive.seek(0, io.SEEK_END)
        tail_start = max(archive_size - _END_RECORD.size - _MAX_ARCHIVE_COMMENT_BYTES, 0)
        archive.seek(tail_start)
        tail = archive.read()

        record_start = len(tail) - _END_RECORD.size
        record = tail[record_start:]
        uncommented = record.startswith(_END_RECORD_SIGNATURE) and record.endswith(b"\x00\x00")
        if record_start < 0 or not uncommented:
            record_start = tail.rfind(_END_RECORD_SIGNATURE)
            record = tail[record_start : record_start + _END_RECORD.size]

        if record_start < 0 or len(record) != _END_RECORD.size:
            return None

        # The directory size is followed by the directory's offset and the comment's length.
        *_, directory_size, _, _ = _END_RECORD.unpack(record)
        end_record_offset = tail_start + record_start
        if end_record_offset < _ZIP64_LOCATOR.size:
            return directory_size

        archive.seek(end_record_offset - _ZIP64_LOCATOR.size)
        if not archive.read(_ZIP64_LOCATOR.size).startswith(_ZIP64_LOCATOR_SIGNATURE):
            return directory_size

        return _zip64_central_directory_size(archive, end_record_offset)
    finally:
        archive.seek(position)


def _check_central_directory_size(archive: IO[bytes]) -> None:
    """
    Refuse an archive whose central directory is declared larger than
    `MAX_CENTRAL_DIRECTORY_BYTES`, before `zipfile.ZipFile` loads all of it.

    Raises:
        ArchiveTooLargeError: when the declared directory size passes the cap
    """
    directory_size = _declared_central_directory_size(archive)
    if directory_size is not None and directory_size > MAX_CENTRAL_DIRECTORY_BYTES:
        raise ArchiveTooLargeError(
            f"Repository archive declares a central directory of {directory_size} bytes, over"
            f" the limit of {MAX_CENTRAL_DIRECTORY_BYTES} bytes"
        )


def _repository_root(member_names: list[str]) -> str:
    """
    Return the member-name prefix of the repository root: the single top-level directory when
    every member lies under one, as in an archive GitHub builds, or else the archive's top level.
    """
    top_level_names = {name.split("/", 1)[0] for name in member_names}
    if len(top_level_names) != 1:
        return ""

    [top_level_name] = top_level_names
    root = f"{top_level_name}/"
    if all(name.startswith(root) for name in member_names):
        return root

    return ""


def _find_members(
    repository: zipfile.ZipFile, root: str, selected_paths: list[str]
) -> list[SelectedMember]:
    """
    Return the file member of each selected path, in the order selected. A path is normalised,
    so `./a`, `a//b`, `a/./b` and `a/../b` find their member as a read from disk would, and is
    then only a name looked up among the members, so `..`, an absolute path or a NUL byte cannot
    reach anything outside the archive; a path with no file member is skipped with a warning.
    """
    members = []
    for path in selected_paths:
        try:
            info = repository.getinfo(f"{root}{posixpath.normpath(path)}")
        except KeyError:
            info = None

        if info is None or info.is_dir():
            logger.warning(f"Selected file not found: {path!r}")
            continue

        members.append(SelectedMember(path=path, info=info))

    return members


def _decode_text(data: bytes) -> str:
    """
    Decode a file as UTF-8, or as Latin-1 when it is not UTF-8, with every line ending turned
    into `\\n` as a file read in text mode gives it.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("latin-1")

    return text.replace("\r\n", "\n").replace("\r", "\n")


def _read_member(repository: zipfile.ZipFile, member: SelectedMember) -> bytes:
    """
    Return a member's bytes, inflating its stream no further than its declared size.

    Raises:
        zipfile.BadZipFile: when the member is neither stored nor deflated, cannot be opened or
            inflated, or its CRC is wrong
    """
    # This is where the declared sizes bound what is inflated. zipfile.read inflates a member's
    # whole stream before cutting it to the declared size, so the declared size is read from the
    # open member instead; for a stored or deflated member zipfile then yields no more per step
    # than the bytes still wanted, or 4 KiB when fewer are. Every other method is refused
    # unopened: how far its decompressor inflates in one step depends on the Python build, and
    # the LZMA decoder reserves the dictionary size its stream declares, up to 4 GiB, whatever
    # is read.
    compression_method = member.info.compress_type
    if compression_method not in _READ_COMPRESSION_METHODS:
        raise zipfile.BadZipFile(
            f"Member {member.info.filename!r} uses compression method {compression_method};"
            f" only stored ({zipfile.ZIP_STORED}) and deflated ({zipfile.ZIP_DEFLATED}) members"
            " are read"
        )

    with _unreadable_as_bad_zip(member.info.filename), repository.open(member.info) as member_file:
        return member_file.read(member.info.file_size)


def _concatenate_members(repository: zipfile.ZipFile, members: list[SelectedMember]) -> str:
    """Return the members' text, each under a header naming its selected path."""
    sections = []
    for member in members:
        content = _decode_text(_read_member(repository, member))
        sections.append(f"===== {member.path} =====\n{content}\n\n")

    return "".join(sections)


def _docs_within_budget(doc_members: list[SelectedMember]) -> list[SelectedMember]:
    """
    Return the docs that fit in `MAX_SELECTED_CONTENT_BYTES`, taken in the order selected while
    each fits in what is left; a doc that does not fit is skipped with a warning, and the docs
    after it are still considered. Docs are optional context, so a large one never fails a run.
    """
    remaining_bytes = MAX_SELECTED_CONTENT_BYTES
    kept_docs = []
    for member in doc_members:
        doc_size = member.info.file_size
        if doc_size > remaining_bytes:
            logger.warning(
                f"Selected doc {member.path!r} of {doc_size} bytes left out: it does not fit in"
                f" what is left of the docs budget of {MAX_SELECTED_CONTENT_BYTES} bytes"
            )
            continue

        remaining_bytes -= doc_size
        kept_docs.append(member)

    return kept_docs


def read_repository_archive(
    archive: IO[bytes], selected_files: list[str], selected_docs: list[str]
) -> RepositoryContent:
    """
    Read the selected files and docs from a repository ZIP held in memory in `archive`, a binary
    file object. Only the selected members are decompressed, each no further than its declared
    size (see `_read_member`), and nothing is written to disk, so a caller running this in a
    worker thread and cancelled meanwhile leaves nothing behind. The selected files and the
    selected docs each have a budget of `MAX_SELECTED_CONTENT_BYTES`; docs past theirs are left
    out with a warning. The central directory is refused past `MAX_CENTRAL_DIRECTORY_BYTES`
    before zipfile loads it.

    Raises:
        ArchiveTooLargeError: when the archive declares a central directory larger than
            `MAX_CENTRAL_DIRECTORY_BYTES`; nothing is loaded then
        zipfile.BadZipFile: when the archive is not a ZIP or its central directory cannot be
            loaded (an entry's name flagged as UTF-8 that is not, an entry needing a newer ZIP
            version), whether or not the entry is selected; or when a selected member is neither
            stored nor deflated or cannot be opened or inflated (encrypted, a header offset
            before the archive's start, a corrupt or cut-short stream, a wrong CRC)
        SelectedFilesTooLargeError: when the selected files' declared sizes together pass
            `MAX_SELECTED_CONTENT_BYTES`; nothing is read then
    """
    _check_central_directory_size(archive)
    with _unreadable_as_bad_zip():
        repository = zipfile.ZipFile(archive)

    with repository:
        root = _repository_root(repository.namelist())
        file_members = _find_members(repository, root, selected_files)
        doc_members = _find_members(repository, root, selected_docs)

        # Each member is read to its declared size only (see `_read_member`), so the declared
        # sizes bound what is decompressed.
        files_size = sum(member.info.file_size for member in file_members)
        if files_size > MAX_SELECTED_CONTENT_BYTES:
            raise SelectedFilesTooLargeError(
                f"Selected files of {files_size} bytes are over the limit of"
                f" {MAX_SELECTED_CONTENT_BYTES} bytes"
            )

        kept_docs = _docs_within_budget(doc_members)

        return RepositoryContent(
            selectedFilesContent=_concatenate_members(repository, file_members),
            selectedDocsContent=_concatenate_members(repository, kept_docs),
        )
