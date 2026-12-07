"""
The judging run: given a claimed task, load its code, judge every finding with deduplication then
batch evaluation, and write the verdicts back under the claim.
"""

import asyncio
import logging
import os
import shutil
from datetime import UTC, datetime

import httpx

from app.backend_findings import fetch_findings, post_results
from app.config import config
from app.core.deduplication import FindingDeduplication
from app.core.evaluation import FindingEvaluator
from app.judging_loop import JudgingFailure
from app.models.finding_db import FindingDB, Status
from app.task_utils import download_repository, read_and_concatenate_files, remove_tree
from app.types import Task, TaskCache, default_languages

logger = logging.getLogger(__name__)

deduplicator = FindingDeduplication()
evaluator = FindingEvaluator()


def _store_repository(repo_dir: str, task_id: str) -> str:
    """Copy a downloaded repository into the data directory, replacing an earlier copy."""
    os.makedirs(config.data_dir, exist_ok=True)
    repo_storage_path = os.path.join(config.data_dir, f"repo_{task_id}")
    if os.path.exists(repo_storage_path):
        shutil.rmtree(repo_storage_path)
    shutil.copytree(repo_dir, repo_storage_path)
    return repo_storage_path


async def fetch_task_data(task: Task) -> TaskCache:
    """
    Download the task's repository and read its selected files and docs, the context both
    model stages judge against.

    Raises:
        JudgingFailure: when the task selects no files, its repository cannot be downloaded or
            none of its selected files can be read
    """
    task_id = task.taskId
    selected_files = task.selectedFiles or []
    if not selected_files:
        raise JudgingFailure("The task has no selected files")

    repo_dir, temp_dir = await download_repository(
        f"{config.backend_task_repository_endpoint}/{task_id}", config
    )
    if not repo_dir or not temp_dir:
        raise JudgingFailure("The task's repository could not be downloaded")

    try:
        # Copying the tree is file I/O, kept off the event loop.
        repo_storage_path = await asyncio.to_thread(_store_repository, repo_dir, task_id)
        logger.info(f"Repository for task {task_id} stored at {repo_storage_path}")
    finally:
        await asyncio.to_thread(remove_tree, temp_dir)

    concatenated_files = read_and_concatenate_files(repo_storage_path, selected_files)
    if not concatenated_files:
        raise JudgingFailure("None of the task's selected files could be read")

    selected_docs = task.selectedDocs or []
    concatenated_docs = (
        read_and_concatenate_files(repo_storage_path, selected_docs) if selected_docs else ""
    )
    if not concatenated_docs:
        logger.warning(f"No valid docs content found for task {task_id}")

    if not task.selectedProfiles:
        logger.warning(f"Task {task_id} has no language profiles, treating it as Solidity")

    logger.info(f"Loaded the context of task {task_id}")
    return TaskCache(
        taskId=task_id,
        startTime=datetime.fromtimestamp(float(task.startTime), tz=UTC),
        deadline=datetime.fromtimestamp(float(task.deadline), tz=UTC),
        selectedFilesContent=concatenated_files,
        languages=task.selectedProfiles or default_languages(),
        selectedDocsContent=concatenated_docs,
        additionalLinks=task.additionalLinks,
        additionalDocs=task.additionalDocs,
        qaResponses=task.qaResponses,
    )


def _clear_verdicts(findings: list[FindingDB]) -> None:
    """Return each finding to pending with no verdict, so a run judges the whole set afresh."""
    for finding in findings:
        finding.status = Status.PENDING
        finding.duplicateOf = None
        finding.deduplication_comment = None
        finding.evaluated_severity = None
        finding.evaluation_comment = None


async def process_task(task: Task, claim_id: str) -> None:
    """
    Judge every finding of a claimed task, deduplication then batch evaluation, and write the
    verdicts back under the claim.

    Args:
        task: The task as the claim carried it
        claim_id: The judging queue's claim, sent with the write-back

    Raises:
        JudgingFailure: when the run ends without verdicts for a reason it can name
        ClaimLostError: when the write-back is refused as the claim no longer holds the task
        Exception: whatever a model stage or a backend read raised
    """
    task_id = task.taskId
    logger.info(f"Processing task findings for task_id: {task_id}")

    # Both stages work on these objects in memory; post_results is the run's only write, so a run
    # that fails before it leaves the backend unchanged and a retry starts over.
    findings = await fetch_findings(task_id, config)

    if findings is None:
        raise JudgingFailure("The backend does not know the task")

    # The backend offers only a task with findings, and refuses a write-back of none.
    if not findings:
        raise JudgingFailure("The backend listed no findings for the task")

    logger.info(f"Found {len(findings)} findings for task_id: {task_id}")
    # Verdicts left by an earlier arbiter version, which wrote them finding by finding, would
    # otherwise steer the same-agent check in deduplication.
    _clear_verdicts(findings)

    task_cache = await fetch_task_data(task)

    # Step 1: Identify duplicates
    logger.info(f"Starting deduplication for task_id: {task_id}")

    dedup_results = await deduplicator.process_findings(task_id, findings, task_cache)
    duplicate_relationships = dedup_results["deduplication"]["duplicate_relationships"]

    logger.info(
        f"Deduplication completed for task_id: {task_id}: "
        f"{dedup_results['summary']['originals_found']} originals, "
        f"{dedup_results['summary']['duplicates_found']} duplicates"
    )

    # Step 2: Evaluate findings in batches, keeping duplicates together
    logger.info(f"Starting batch evaluation for task_id: {task_id}")

    evaluation_results = await evaluator.evaluate_all_findings(
        findings, duplicate_relationships, task_cache
    )

    logger.info(
        f"Evaluation completed for task_id: {task_id}: "
        f"{evaluation_results['application_results']['valid_count']} valid, "
        f"{evaluation_results['application_results']['disputed_count']} disputed, "
        f"{evaluation_results['application_results']['failed_count']} unmatched"
    )

    # Step 3: Write every finding with its verdict in one call
    try:
        await post_results(task_id, findings, config, claim_id=claim_id)
    except httpx.HTTPStatusError as error:
        raise JudgingFailure(
            f"Backend answered {error.response.status_code} to the write-back"
        ) from error
    except httpx.HTTPError as error:
        raise JudgingFailure(
            f"Backend not reached for the write-back ({type(error).__name__})"
        ) from error

    logger.info(f"Posted {len(findings)} findings to backend for task_id: {task_id}")
    logger.info(
        f"Processing summary: "
        f"Duplicates: {dedup_results['summary']['duplicates_found']}, "
        f"Disputed: {evaluation_results['application_results']['disputed_count']}, "
        f"Unmatched evaluations: {evaluation_results['application_results']['failed_count']}, "
        f"Total: {len(findings)}"
    )
