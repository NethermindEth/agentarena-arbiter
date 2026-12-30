"""
The judging loop: claim an ended competition from the backend's judging queue, judge it within
`JUDGING_TIMEOUT_SECONDS` while renewing the claim's lease, and leave the write-back to the run,
which sends the claim id.

The backend decides what is due and owns every attempt, wait and retry; the arbiter keeps no
schedule of its own, so a restart or an outage delays judging by minutes instead of losing it.
"""

import asyncio
import logging
import re
import socket
import time
from collections.abc import Callable, Coroutine
from typing import Any, NoReturn

from app.backend_api import ClaimLostError
from app.backend_judging import (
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
Sleep = Callable[[float], Coroutine[Any, Any, None]]


class JudgingFailure(Exception):
    """
    A run that ended without verdicts, for a reason the backend stores on the task and quotes in
    the email it sends the team after the last attempt: no address, key or stack trace in it.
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
) -> None:
    """
    Claim and judge one competition at a time until cancelled.

    After a pass that claimed a task the loop claims again at once, so a backlog drains one run
    after another; after a pass that found nothing due, or that raised, it waits `poll_seconds`.

    No error inside a pass ends the loop: a loop that died silently would leave every competition
    unjudged until the next restart.

    Args:
        holder: The name this arbiter gives itself on each claim
        judge: The judging run, given the claimed task and the claim id to write back with
        poll_seconds: Seconds between a pass that claimed nothing and the next claim
        sleep: Waits the given seconds; tests pass a fake
    """
    while True:
        try:
            claimed = await judge_next(holder, judge, config, sleep=sleep)
        except Exception:
            logger.exception("Judging pass failed")
            claimed = False

        if not claimed:
            await sleep(poll_seconds)


async def judge_next(holder: str, judge: Judge, config: Settings, *, sleep: Sleep) -> bool:
    """
    Claim the next due competition, if any, and judge it under that claim.

    A run that ends without verdicts is reported with its reason, so the backend offers the task
    again after its wait; one whose claim was lost is not, as the task is no longer this
    arbiter's. A cancelled pass, as at shutdown, reports its claim before it ends.

    Returns:
        True when the backend handed this arbiter a claim, whatever became of the run and an
        unreadable claim included; False when nothing was due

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
        return True

    if claim is None:
        logger.debug("Nothing due")
        return False

    task_id = claim.task.taskId
    logger.info(f"Claimed task {task_id} (claim {claim.claim_id})")

    started_at = time.monotonic()
    try:
        await _judge_under_lease(claim, judge, config, sleep)
    except asyncio.CancelledError:
        logger.info(f"Judging of task {task_id} stopped by shutdown (claim {claim.claim_id})")
        await _report(task_id, claim.claim_id, SHUTDOWN_REASON, config)
        raise
    except ClaimLostError:
        logger.info(f"Claim {claim.claim_id} on task {task_id} was lost; nothing reported")
    except JudgingFailure as failure:
        await _fail(claim, failure.reason, time.monotonic() - started_at, config)
    except Exception as error:
        logger.exception(f"Judging of task {task_id} raised (claim {claim.claim_id})")
        # The error's text can name an internal URL; its type is enough for the task's record,
        # and the log above keeps the rest.
        reason = f"Judging failed ({type(error).__name__})"
        await _fail(claim, reason, time.monotonic() - started_at, config)
    else:
        elapsed = time.monotonic() - started_at
        logger.info(f"Judged task {task_id} in {elapsed:.0f} s (claim {claim.claim_id})")

    return True


async def _judge_under_lease(
    claim: JudgingClaim, judge: Judge, config: Settings, sleep: Sleep
) -> None:
    """
    Run `judge` beside a task that renews the claim's lease and one that waits out the run's
    limit, `JUDGING_TIMEOUT_SECONDS`; stop the run if the claim is lost or the limit passes.

    When more than one has ended, a finished run decides the outcome, then a lost claim, then
    the limit.

    Raises:
        ClaimLostError: when a renewal or the write-back answers that the claim is lost
        JudgingFailure: when the run is still going at the limit
        Exception: whatever the run raised
    """
    timeout_seconds = config.judging_timeout_seconds
    judging = asyncio.create_task(judge(claim.task, claim.claim_id))
    renewing = asyncio.create_task(_keep_lease(claim, config, sleep))
    # The deadline waits on the injected sleep, so the tests can drive it.
    deadline = asyncio.create_task(sleep(timeout_seconds))
    racing = {judging, renewing, deadline}
    try:
        ended, _ = await asyncio.wait(racing, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for racer in racing:
            racer.cancel()
        # Reading the repository archive runs in a worker thread that cancelling does not stop;
        # the run's task ends at once and the thread finishes on its own.
        await asyncio.wait(racing)

    if judging in ended:
        judging.result()
        return

    if renewing in ended:
        renewing.result()

    raise JudgingFailure(f"Judging ran past its limit of {timeout_seconds:.0f} s")


async def _keep_lease(claim: JudgingClaim, config: Settings, sleep: Sleep) -> NoReturn:
    """
    Renew the claim's lease every minute until cancelled.

    Raises:
        ClaimLostError: when the backend answers that the claim is lost
    """
    task_id = claim.task.taskId
    while True:
        await sleep(RENEW_INTERVAL_SECONDS)

        try:
            await renew_lease(task_id, claim.claim_id, config)
        except ClaimLostError:
            logger.info(f"Claim {claim.claim_id} on task {task_id} lost at renewal")
            raise
        except Exception as error:
            # Keep judging: the write-back checks the claim, and the backend takes the verdicts
            # of a lapsed lease that no one claimed since.
            logger.warning(f"Renewing claim {claim.claim_id} on task {task_id} failed: {error!r}")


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
