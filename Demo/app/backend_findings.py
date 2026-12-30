"""
Finding reads and the result write through the AgentArena backend.

The backend stores agents' submissions itself; the arbiter reads them with `fetch_findings` and
writes a task's verdicts back in one call, `post_results`, once the whole run has decided them.
"""

import asyncio
import logging
from datetime import datetime
from typing import Any

import httpx
from bson import ObjectId
from pydantic_core import to_jsonable_python

from app.backend_api import TIMEOUT_SECONDS, ClaimLostError, auth_headers, new_client, task_url
from app.config import Settings
from app.models.finding_db import FindingDB

logger = logging.getLogger(__name__)

# The backend gives the verdicts' transaction up to 30 s; a shorter read would report a failure
# for verdicts that commit.
WRITE_BACK_TIMEOUT = httpx.Timeout(TIMEOUT_SECONDS, read=45.0)
# A write-back that timed out or got a 5xx may have committed; the backend answers a resend under
# the same claim as it answered the first, so resending is safe and keeps a finished run.
# The wait before each resend: about nine minutes in all, so a run that took an hour of model calls
# outlasts a backend restart or deploy. The lease may lapse meanwhile; the backend takes the
# verdicts all the same while no one has claimed the task since.
WRITE_BACK_WAITS_SECONDS = (5.0, 10.0, 20.0, 40.0, *[60.0] * 8)


async def fetch_findings(
    task_id: str,
    config: Settings,
    agent_id: str | None = None,
    since_timestamp: datetime | None = None,
) -> list[FindingDB] | None:
    """
    Fetch a task's findings through `GET /api/arbiter/tasks/{task_id}/findings`.

    Args:
        task_id: Task identifier
        config: Application configuration, giving the endpoint and the shared API key
        agent_id: Only this agent's findings (optional)
        since_timestamp: Only findings created strictly after this instant (optional); the
            backend reads one without an offset as UTC

    Returns:
        The findings matching every filter given, or None when the backend does not know the
        task (404), which is distinct from a known task with no findings

    Raises:
        httpx.HTTPError: when the request fails or the backend answers with another error status
        bson.errors.InvalidId: when a finding's `_id` is not an ObjectId
    """
    params: dict[str, str] = {}
    if agent_id:
        params["agent_id"] = agent_id
    if since_timestamp:
        params["since_timestamp"] = since_timestamp.isoformat()
    async with new_client() as http:
        response = await http.get(
            f"{task_url(config, task_id)}/findings", params=params, headers=auth_headers(config)
        )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return [_finding_from_json(item) for item in response.json()]


def _finding_from_json(item: dict[str, Any]) -> FindingDB:
    """Build a FindingDB from the backend's JSON, whose `_id` is the ObjectId as a string."""
    raw_id = item.pop("_id", None) or item.pop("id")
    return FindingDB.model_validate({**item, "_id": ObjectId(raw_id)})


def format_finding(finding: FindingDB) -> dict[str, Any]:
    """Return a finding with its verdict in the shape the backend's findings insert takes."""
    return {
        "id": finding.str_id,
        "agent_id": finding.agent_id,
        "title": finding.title,
        "description": finding.description,
        "severity": finding.severity,
        "status": finding.status,
        "file_paths": finding.file_paths,
        "duplicate_of": finding.duplicateOf or None,
        "deduplication_comment": finding.deduplication_comment or None,
        "evaluated_severity": finding.evaluated_severity or None,
        "evaluation_comment": finding.evaluation_comment or None,
        "created_at": finding.created_at.isoformat(),
    }


async def post_results(
    task_id: str,
    findings: list[FindingDB],
    config: Settings,
    *,
    claim_id: str,
) -> None:
    """
    Write a task's judged findings to the backend in one `POST` to `BACKEND_FINDINGS_ENDPOINT`.

    This is the run's only write: the backend stores every verdict and closes the task in one
    transaction, and only while `claim_id` is the task's current claim, so a run that fails
    before this call, or whose claim was lost, leaves the backend unchanged. A request that
    gets no answer or a 5xx is sent again after each of `WRITE_BACK_WAITS_SECONDS`.

    Args:
        task_id: Task identifier
        findings: Every finding of the task, each carrying its status and verdict
        config: Application configuration, giving the endpoint and the shared API key
        claim_id: The judging queue's claim the findings were judged under

    Raises:
        ClaimLostError: when the backend answers 409, as the claim no longer holds the task
        httpx.HTTPError: when the last attempt fails or the backend answers another error status
    """
    payload = {
        "task_id": task_id,
        "claim_id": claim_id,
        "findings": [format_finding(f) for f in findings],
    }

    for wait_seconds in WRITE_BACK_WAITS_SECONDS:
        try:
            await _send_results(payload, config)
            return
        except httpx.HTTPError as error:
            if not _worth_resending(error):
                raise
            logger.warning(
                f"Write-back of task {task_id} failed, sending it again in {wait_seconds:.0f} s:"
                f" {error!r}"
            )

        await asyncio.sleep(wait_seconds)

    # The last attempt; its error ends the run.
    await _send_results(payload, config)


async def _send_results(payload: dict[str, Any], config: Settings) -> None:
    """Send one write-back request; see post_results."""
    async with new_client() as http:
        response = await http.post(
            config.backend_findings_endpoint,
            json=to_jsonable_python(payload),
            headers=auth_headers(config),
            timeout=WRITE_BACK_TIMEOUT,
        )
    if response.status_code == 409:
        raise ClaimLostError(
            f"Claim {payload['claim_id']} no longer holds task {payload['task_id']}"
        )

    response.raise_for_status()


def _worth_resending(error: httpx.HTTPError) -> bool:
    """Whether a failed write-back may succeed when sent again: no answer, or a 5xx."""
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code >= 500

    return isinstance(error, httpx.TransportError)
