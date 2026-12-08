import asyncio
import io
import logging
import posixpath
import zipfile
import zlib
from dataclasses import dataclass
from typing import IO

import httpx
from pydantic import BaseModel

from app import backend_api
from app.config import Settings

logger = logging.getLogger(__name__)

# The base wait after a failed download; the waits are this, then twice this.
DOWNLOAD_RETRY_SECONDS = 1.0
DOWNLOAD_ATTEMPTS = 3

# Far above what fits a model prompt; the selected files and the selected docs each have a budget
# of this size.
MAX_SELECTED_CONTENT_BYTES = 16 * 1024 * 1024

# What zipfile raises on a member it cannot open or inflate, besides BadZipFile: an encrypted
# member, an unsupported compression method, a corrupt deflate stream.
_UNREADABLE_MEMBER_ERRORS = (RuntimeError, NotImplementedError, zlib.error)


class RepositoryContent(BaseModel, frozen=True):
    """The text of a task's selected files and selected docs, as the model prompts take it."""

    selectedFilesContent: str
    selectedDocsContent: str


class ArchiveTooLargeError(Exception):
    """A repository archive larger than `archive_max_bytes` allows."""


class SelectedFilesTooLargeError(Exception):
    """A task's selected files, declared together larger than `MAX_SELECTED_CONTENT_BYTES`."""


@dataclass(frozen=True)
class SelectedMember:
    """A selected path and the archive member holding it."""

    path: str
    info: zipfile.ZipInfo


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
        zipfile.BadZipFile: when the member cannot be opened or inflated, or its CRC is wrong
    """
    # zipfile.read inflates a member's whole stream before cutting it to the declared size, so
    # a stream that inflates far past what its entry declares is only bounded by reading the
    # declared size from the open member.
    try:
        with repository.open(member.info) as member_file:
            return member_file.read(member.info.file_size)
    except _UNREADABLE_MEMBER_ERRORS as error:
        raise zipfile.BadZipFile(
            f"Member {member.info.filename!r} could not be read: {error}"
        ) from error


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
    size, and nothing is written to disk, so a caller running this in a worker thread and
    cancelled meanwhile leaves nothing behind. The selected files and the selected docs each have
    a budget of `MAX_SELECTED_CONTENT_BYTES`; docs past theirs are left out with a warning.

    Raises:
        zipfile.BadZipFile: when the archive is not a ZIP, or a selected member cannot be opened
            or inflated (encrypted, an unsupported compression method, a corrupt stream or a
            wrong CRC)
        SelectedFilesTooLargeError: when the selected files' declared sizes together pass
            `MAX_SELECTED_CONTENT_BYTES`; nothing is read then
    """
    with zipfile.ZipFile(archive) as repository:
        root = _repository_root(repository.namelist())
        file_members = _find_members(repository, root, selected_files)
        doc_members = _find_members(repository, root, selected_docs)

        # Each member is read to its declared size only, so the declared sizes bound what is
        # decompressed.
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


async def _download_archive(repo_url: str, config: Settings) -> io.BytesIO:
    """
    Download the archive at `repo_url`, streamed into one in-memory buffer, so no more than
    `archive_max_bytes` of it is ever held and it is held once.

    Raises:
        ArchiveTooLargeError: when the declared length or the bytes received pass the cap
        httpx.HTTPError: when the download fails
    """
    max_bytes = config.archive_max_bytes
    # A compressed transfer would be inflated before its bytes are counted against the cap.
    headers = {**backend_api.auth_headers(config), "Accept-Encoding": "identity"}
    async with (
        backend_api.new_client() as client,
        client.stream("GET", repo_url, headers=headers) as response,
    ):
        response.raise_for_status()

        declared_length = response.headers.get("Content-Length", "")
        if declared_length.isdigit() and int(declared_length) > max_bytes:
            raise ArchiveTooLargeError(
                f"Repository archive declared as {declared_length} bytes is over the limit of"
                f" {max_bytes} bytes"
            )

        # The declared length may be absent or wrong, so the bytes received are counted too.
        archive = io.BytesIO()
        async for chunk in response.aiter_bytes():
            archive.write(chunk)
            received_bytes = archive.tell()
            if received_bytes > max_bytes:
                raise ArchiveTooLargeError(
                    f"Repository archive passed {received_bytes} bytes, over the limit of"
                    f" {max_bytes} bytes"
                )

    return archive


async def download_repository_content(
    repo_url: str, config: Settings, selected_files: list[str], selected_docs: list[str]
) -> RepositoryContent | None:
    """
    Download a task's repository ZIP from the backend and read its selected files and docs.

    A failed download is tried three times in all, waiting `DOWNLOAD_RETRY_SECONDS` before the
    second attempt and twice that before the third; the third failure returns at once. An
    archive that downloads but is too large or cannot be read is not downloaded again.

    Returns:
        The selected files' and docs' content, or None when every download attempt failed

    Raises:
        ArchiveTooLargeError: when the archive passes `archive_max_bytes`
        SelectedFilesTooLargeError: when the selected files pass `MAX_SELECTED_CONTENT_BYTES`
        zipfile.BadZipFile: when the downloaded archive is not a ZIP, or a selected member of it
            cannot be read
        Exception: whatever else reading the archive raised
    """
    last_exception = None

    for attempt in range(DOWNLOAD_ATTEMPTS):
        if attempt > 0:
            wait_time = DOWNLOAD_RETRY_SECONDS * 2 ** (attempt - 1)
            logger.info(f"Waiting {wait_time} seconds before retry...")
            await asyncio.sleep(wait_time)

        try:
            logger.info(
                f"Downloading repository from {repo_url} (attempt {attempt + 1}/{DOWNLOAD_ATTEMPTS})"
            )
            archive = await _download_archive(repo_url, config)
        except httpx.HTTPError as e:
            last_exception = e
            logger.warning(f"Download attempt {attempt + 1} failed for {repo_url}: {str(e)}")
            continue

        logger.info(f"Successfully downloaded repository on attempt {attempt + 1}")

        # Decompressing is CPU work, kept off the event loop that renews the claim.
        return await asyncio.to_thread(
            read_repository_archive, archive, selected_files, selected_docs
        )

    logger.error(
        f"Failed to download repository from {repo_url} after {DOWNLOAD_ATTEMPTS} attempts. Last error: {last_exception}"
    )

    return None
