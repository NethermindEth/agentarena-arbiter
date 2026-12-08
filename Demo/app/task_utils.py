import asyncio
import logging
import os
import tempfile
import zipfile

import httpx
from pydantic import BaseModel

from app import backend_api
from app.config import Settings

logger = logging.getLogger(__name__)

# The base wait after a failed download; the waits are this, twice this and four times this.
DOWNLOAD_RETRY_SECONDS = 1.0


class RepositoryContent(BaseModel, frozen=True):
    """The text of a task's selected files and selected docs, as the model prompts take it."""

    selectedFilesContent: str
    selectedDocsContent: str


def _extract_archive(archive: bytes, temp_dir: str) -> str:
    """Write the downloaded ZIP into temp_dir, extract it and return the repository root."""
    zip_path = os.path.join(temp_dir, "repo.zip")
    with open(zip_path, "wb") as f:
        f.write(archive)

    extract_dir = os.path.join(temp_dir, "extracted")
    os.makedirs(extract_dir, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zip_ref:
        zip_ref.extractall(extract_dir)

    # Most archives hold a single root directory; that directory is the repository root.
    contents = os.listdir(extract_dir)
    if len(contents) == 1 and os.path.isdir(os.path.join(extract_dir, contents[0])):
        return os.path.join(extract_dir, contents[0])

    return extract_dir


def read_repository_archive(
    archive: bytes, selected_files: list[str], selected_docs: list[str]
) -> RepositoryContent:
    """
    Extract a repository ZIP into a temporary directory and read the selected files and docs
    from it. The directory is created and removed within this call, so a caller running it in a
    worker thread and cancelled meanwhile leaves nothing behind once the thread ends. A failure
    to remove it is ignored, so it cannot discard content already read.

    Raises:
        zipfile.BadZipFile: when the archive is not a ZIP
    """
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
        repo_root = _extract_archive(archive, temp_dir)
        selected_files_content = read_and_concatenate_files(repo_root, selected_files)
        selected_docs_content = read_and_concatenate_files(repo_root, selected_docs)

    return RepositoryContent(
        selectedFilesContent=selected_files_content,
        selectedDocsContent=selected_docs_content,
    )


async def download_repository_content(
    repo_url: str, config: Settings, selected_files: list[str], selected_docs: list[str]
) -> RepositoryContent | None:
    """
    Download a task's repository ZIP from the backend and read its selected files and docs.

    A failed download is tried three times in all; each failure is followed by a wait of
    `DOWNLOAD_RETRY_SECONDS`, then twice and four times that. An archive that downloads but
    cannot be read is not downloaded again.

    Returns:
        The selected files' and docs' content, or None when every download attempt failed

    Raises:
        zipfile.BadZipFile: when the downloaded archive is not a ZIP
        Exception: whatever else reading the archive raised
    """
    last_exception = None
    max_retries = 3

    for attempt in range(max_retries):
        try:
            logger.info(
                f"Downloading repository from {repo_url} (attempt {attempt + 1}/{max_retries})"
            )
            async with backend_api.new_client() as client:
                response = await client.get(repo_url, headers=backend_api.auth_headers(config))
                response.raise_for_status()
        except httpx.HTTPError as e:
            last_exception = e
            logger.warning(f"Download attempt {attempt + 1} failed for {repo_url}: {str(e)}")

            wait_time = DOWNLOAD_RETRY_SECONDS * 2**attempt
            logger.info(f"Waiting {wait_time} seconds before retry...")
            await asyncio.sleep(wait_time)
            continue

        logger.info(f"Successfully downloaded repository on attempt {attempt + 1}")

        return await asyncio.to_thread(
            read_repository_archive, response.content, selected_files, selected_docs
        )

    logger.error(
        f"Failed to download repository from {repo_url} after {max_retries} attempts. Last error: {last_exception}"
    )

    return None


def read_and_concatenate_files(repo_dir: str, selected_files: list) -> str:
    """
    Read and concatenate content of selected files from the repository. A path that resolves
    outside the repository, or cannot be resolved, is skipped with a warning, so a task cannot
    put any other file into a model prompt.

    Args:
        repo_dir: Path to the repository directory
        selected_files: List of file paths to read

    Returns:
        String with all files concatenated with headers
    """
    concatenated = ""
    repo_root = os.path.realpath(repo_dir)

    try:
        for file_path in selected_files:
            try:
                full_path = os.path.realpath(os.path.join(repo_root, file_path))
            except ValueError:
                # A path with a NUL byte cannot be resolved; it is skipped like one outside.
                logger.warning(f"Selected file that cannot be resolved skipped: {file_path!r}")
                continue

            if os.path.commonpath([repo_root, full_path]) != repo_root:
                logger.warning(f"Selected file outside the repository skipped: {file_path}")
                continue

            logger.info(f"Reading file: {full_path}")
            if os.path.isfile(full_path):
                try:
                    with open(full_path, encoding="utf-8") as f:
                        file_content = f.read()
                        concatenated += f"===== {file_path} =====\n{file_content}\n\n"
                except UnicodeDecodeError:
                    # Try with different encoding if utf-8 fails
                    with open(full_path, encoding="latin-1") as f:
                        file_content = f.read()
                        concatenated += f"===== {file_path} =====\n{file_content}\n\n"
            else:
                logger.warning(f"Selected file not found: {file_path}")

        return concatenated
    except Exception as e:
        logger.error(f"Error reading and concatenating files: {str(e)}", exc_info=True)
        return ""
