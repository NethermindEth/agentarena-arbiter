"""
The judging queue's calls to the AgentArena backend, under `BACKEND_TASKS_ENDPOINT`.

The backend decides which ended competition is due and hands it to one arbiter at a time with a
claim id and a lease. The holder renews the lease while it judges, writes the verdicts back with
the claim id (`backend_findings.post_results`) and reports a run that ends without them.
"""

from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from app.backend_api import auth_headers, new_client, task_url
from app.config import Settings
from app.types import Task

# A failure report also runs at shutdown, inside the pod's grace period (30 s by default); a
# longer wait would be cut off there and lose the reason anyway.
REPORT_TIMEOUT = httpx.Timeout(5.0)


class JudgingClaim(BaseModel):
    """A competition the backend handed this arbiter, as `POST {tasks}/claim` answers it."""

    claim_id: str
    task: Task


class ClaimLostError(Exception):
    """The backend answered 409: this arbiter's claim no longer holds the task."""


class UnreadableClaimError(Exception):
    """
    The backend handed this arbiter a claim whose task does not validate; the claim is held all
    the same, so it is reported rather than left to lapse.
    """

    def __init__(self, task_id: str, claim_id: str):
        super().__init__(f"Claim {claim_id} on task {task_id} could not be read")
        self.task_id = task_id
        self.claim_id = claim_id


async def claim_task(holder: str, config: Settings) -> JudgingClaim | None:
    """
    Ask the backend for an ended competition to judge.

    Args:
        holder: The name this arbiter gives itself, kept on the claim
        config: Application configuration, giving the endpoint and the shared API key

    Returns:
        The claim, or None when nothing is due (204)

    Raises:
        UnreadableClaimError: when the answer names a claim and a task but the task is not one
            this arbiter can read
        httpx.HTTPError: when the request fails or the backend answers with an error status
        pydantic.ValidationError, ValueError: when the answer names no claim at all
    """
    async with new_client() as http:
        response = await http.post(
            f"{config.backend_tasks_endpoint}/claim",
            json={"holder": holder},
            headers=auth_headers(config),
        )
    response.raise_for_status()
    if response.status_code == 204:
        return None

    answer = response.json()
    try:
        return JudgingClaim.model_validate(answer)
    except ValidationError as error:
        unreadable = _unreadable_claim(answer)
        if unreadable is None:
            raise
        raise unreadable from error


def _unreadable_claim(answer: Any) -> UnreadableClaimError | None:
    """Return the error for a claim answer that still names a claim id and a task id."""
    if not isinstance(answer, dict) or not isinstance(answer.get("task"), dict):
        return None

    claim_id = answer.get("claim_id")
    task_id = answer["task"].get("taskId")
    if not isinstance(claim_id, str) or not isinstance(task_id, str):
        return None

    return UnreadableClaimError(task_id, claim_id)


async def renew_lease(task_id: str, claim_id: str, config: Settings) -> bool:
    """
    Run the claim's lease a full length from now.

    Returns:
        True while the claim holds the task; False when the backend answers 409, that it no
        longer does

    Raises:
        httpx.HTTPError: when the request fails or the backend answers with another error status,
            a 404 included: a proxy answers one too, and the write-back settles an unknown task
    """
    async with new_client() as http:
        response = await http.post(
            f"{task_url(config, task_id)}/renew",
            json={"claim_id": claim_id},
            headers=auth_headers(config),
        )
    if response.status_code == 409:
        return False

    response.raise_for_status()

    return True


async def report_failure(task_id: str, claim_id: str, reason: str, config: Settings) -> None:
    """
    End the claim's attempt without verdicts; the backend offers the task again after its wait.

    The backend stores `reason` on the task and shows it to admins, so it names no address, key
    or stack trace.

    Raises:
        httpx.HTTPError: when the request fails or the backend answers with an error status
    """
    async with new_client() as http:
        response = await http.post(
            f"{task_url(config, task_id)}/fail",
            json={"claim_id": claim_id, "reason": reason},
            headers=auth_headers(config),
            timeout=REPORT_TIMEOUT,
        )
    response.raise_for_status()
