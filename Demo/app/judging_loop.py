"""
The judging loop: claim an ended competition from the backend's judging queue, judge it while
renewing the claim's lease, and leave the write-back to the run, which sends the claim id.

The backend decides what is due and owns every attempt, wait and retry; the arbiter keeps no
schedule of its own, so a restart or an outage delays judging by minutes instead of losing it.
"""

import asyncio
import logging
import re
import socket
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from app.backend_judging import (
    ClaimLostError,
    JudgingClaim,
    UnreadableClaimError,
    claim_task,
    renew_lease,
    report_failure,
)
from app.config import Settings
from app.types import Task

logger = logging.getLogger(__name__)

# The backend's lease is five minutes, so a renewal each minute rides out a few that fail.
RENEW_INTERVAL_SECONDS = 60.0
SHUTDOWN_REASON = "The arbiter shut down during judging"
UNREADABLE_CLAIM_REASON = "The claimed task could not be read"

Judge = Callable[[Task, str], Coroutine[Any, Any, None]]
Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]


class JudgingFailure(Exception):
    """
    A run that ended without verdicts, for a reason the backend stores on the task and shows
    to admins: no address, key or stack trace in it.
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def holder_name() -> str:
    """
    Return the name this arbiter claims under: its host name, which is the pod's in a cluster,
    kept to the characters and length the backend accepts.
    """
    name = re.sub(r"[^A-Za-z0-9._:@-]", "-", socket.gethostname())[:200]

    return name or "arbiter"


async def run(
    holder: str,
    judge: Judge,
    config: Settings,
    *,
    poll_seconds: float,
    sleep: Sleep,
    clock: Clock,
) -> None:
    """
    Claim and judge one competition at a time, asking again every `poll_seconds`, until cancelled.

    No error inside a pass ends the loop: a loop that died silently would leave every competition
    unjudged until the next restart.

    Args:
        holder: The name this arbiter gives itself on each claim
        judge: The judging run, given the claimed task and the claim id to write back with
        poll_seconds: Seconds between the end of one pass and the next claim
        sleep: Waits the given seconds; tests pass one that does not
        clock: Seconds on a monotonic clock, for the run's duration in the log
    """
    while True:
        try:
            await judge_next(holder, judge, config, sleep=sleep, clock=clock)
        except Exception:
            logger.exception("Judging pass failed")

        await sleep(poll_seconds)


async def judge_next(
    holder: str, judge: Judge, config: Settings, *, sleep: Sleep, clock: Clock
) -> None:
    """
    Claim the next due competition, if any, and judge it under that claim.

    A run that ends without verdicts is reported with its reason, so the backend offers the task
    again after its wait; one whose claim was lost is not, as the task is no longer this
    arbiter's. A cancelled pass, as at shutdown, reports its claim before it ends.

    Raises:
        httpx.HTTPError, pydantic.ValidationError: when the claim call fails
    """
    try:
        claim = await claim_task(holder, config)
    except UnreadableClaimError as unreadable:
        logger.info(
            f"Claimed task {unreadable.task_id} (claim {unreadable.claim_id}) but could not read it"
        )
        await _report(unreadable.task_id, unreadable.claim_id, UNREADABLE_CLAIM_REASON, config)
        return

    if claim is None:
        logger.debug("Nothing due")
        return

    task_id = claim.task.taskId
    logger.info(f"Claimed task {task_id} (claim {claim.claim_id})")

    started_at = clock()
    try:
        await _judge_under_lease(claim, judge, config, sleep)
    except asyncio.CancelledError:
        logger.info(f"Judging of task {task_id} stopped by shutdown (claim {claim.claim_id})")
        await _report(task_id, claim.claim_id, SHUTDOWN_REASON, config)
        raise
    except ClaimLostError:
        logger.info(f"Claim {claim.claim_id} on task {task_id} was lost; nothing reported")
    except JudgingFailure as failure:
        await _fail(claim, failure.reason, clock() - started_at, config)
    except Exception as error:
        logger.exception(f"Judging of task {task_id} raised (claim {claim.claim_id})")
        # The error's text can name an internal URL; its type is enough for the task's record,
        # and the log above keeps the rest.
        reason = f"Judging failed ({type(error).__name__})"
        await _fail(claim, reason, clock() - started_at, config)
    else:
        elapsed = clock() - started_at
        logger.info(f"Judged task {task_id} in {elapsed:.0f} s (claim {claim.claim_id})")


async def _judge_under_lease(
    claim: JudgingClaim, judge: Judge, config: Settings, sleep: Sleep
) -> None:
    """
    Run `judge` beside a task that renews the claim's lease, and stop the run if it is lost.

    Raises:
        ClaimLostError: when a renewal or the write-back answers that the claim is lost
        Exception: whatever the run raised
    """
    judging = asyncio.create_task(judge(claim.task, claim.claim_id))
    renewing = asyncio.create_task(_keep_lease(claim, config, sleep))
    try:
        await asyncio.wait({judging, renewing}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        judging.cancel()
        renewing.cancel()
        # File extraction runs in a worker thread that cancelling does not stop; the run's task
        # ends at once and the thread finishes on its own.
        await asyncio.wait({judging, renewing})

    if judging.cancelled():
        raise ClaimLostError(claim.task.taskId)

    judging.result()


async def _keep_lease(claim: JudgingClaim, config: Settings, sleep: Sleep) -> None:
    """Renew the claim's lease every minute, and return once the backend answers it is lost."""
    task_id = claim.task.taskId
    while True:
        await sleep(RENEW_INTERVAL_SECONDS)

        try:
            held = await renew_lease(task_id, claim.claim_id, config)
        except Exception as error:
            # Keep judging: the write-back checks the claim, and the backend takes the verdicts
            # of a lapsed lease that no one claimed since.
            logger.warning(f"Renewing claim {claim.claim_id} on task {task_id} failed: {error!r}")
            continue

        if not held:
            logger.info(f"Claim {claim.claim_id} on task {task_id} lost at renewal")
            return


async def _fail(claim: JudgingClaim, reason: str, elapsed: float, config: Settings) -> None:
    """Log the run's end without verdicts and report it with `reason`."""
    logger.info(f"Judging of task {claim.task.taskId} failed after {elapsed:.0f} s: {reason}")
    await _report(claim.task.taskId, claim.claim_id, reason, config)


async def _report(task_id: str, claim_id: str, reason: str, config: Settings) -> None:
    """Report the claim's run as failed; a report that does not get through is only logged."""
    try:
        await report_failure(task_id, claim_id, reason, config)
    except Exception as error:
        # The attempt still ends when its lease lapses; only the reason is lost.
        logger.error(
            f"Reporting the failure of claim {claim_id} on task {task_id} failed: {error!r}"
        )
