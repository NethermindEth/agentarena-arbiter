"""
Downloading a task's repository ZIP from the backend, with retries and a size cap, and reading its
selected files and docs through `app.repository_archive` off the event loop.
"""

import asyncio
import io
import logging

import httpx

from app import backend_api
from app.config import Settings
from app.repository_archive import ArchiveTooLargeError, RepositoryContent, read_repository_archive

logger = logging.getLogger(__name__)

# The base wait after a failed download; the waits are this, then twice this.
DOWNLOAD_RETRY_SECONDS = 1.0
DOWNLOAD_ATTEMPTS = 3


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
        ArchiveTooLargeError: when the archive passes `archive_max_bytes`, or its central
            directory passes `MAX_CENTRAL_DIRECTORY_BYTES`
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
