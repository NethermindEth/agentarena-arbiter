"""
The judging loop against stand-ins for the backend's judging queue and, where a test needs the
real run, for the two model stages.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import httpx
import pytest

from app import judging_loop, judging_run
from app.backend_judging import ClaimLostError, JudgingClaim, UnreadableClaimError
from app.config import config
from app.judging_loop import (
    RENEW_INTERVAL_SECONDS,
    SHUTDOWN_REASON,
    UNREADABLE_CLAIM_REASON,
    JudgingFailure,
)
from tests.conftest import create_sample_task

HOLDER = "arbiter-0"
# Unlike the default, which equals the renewal interval, so FakeTime tells the two sleeps apart.
POLL_SECONDS = 45.0
TASK = create_sample_task(task_id="task-1")
CLAIM = JudgingClaim(claim_id="claim-1", task=TASK)


class FakeTime:
    """
    The loop's injected sleep and clock.

    A poll sleep is recorded and returns at once; the `polls`-th one raises CancelledError, as a
    shutdown would, which ends the loop. A renewal sleep advances the clock a minute while that
    keeps it at or before `renew_until`, and otherwise waits until the run cancels it;
    `renewed_until` is set once the clock reaches `renew_until`.
    """

    def __init__(self, events: list[str], *, polls: int, renew_until: float = 0.0):
        self.now = 0.0
        self.events = events
        self.polls = polls
        self.renew_until = renew_until
        self.poll_sleeps: list[float] = []
        self.renewed_until = asyncio.Event()

    async def sleep(self, seconds: float) -> None:
        if seconds == POLL_SECONDS:
            self.events.append("sleep")
            self.poll_sleeps.append(seconds)
            if len(self.poll_sleeps) == self.polls:
                raise asyncio.CancelledError
            return

        assert seconds == RENEW_INTERVAL_SECONDS
        if self.now + seconds > self.renew_until:
            await asyncio.Event().wait()
        self.now += seconds
        if self.now == self.renew_until:
            self.renewed_until.set()
        await asyncio.sleep(0)

    def clock(self) -> float:
        return self.now


@pytest.fixture
def events() -> list[str]:
    """The order of claims and poll sleeps, as one list."""
    return []


@pytest.fixture
def backend(events):
    """The judging queue's client calls, patched: nothing due, every renewal holds."""

    async def record_claim(*_args):
        events.append("claim")
        return backend_claims.pop(0) if backend_claims else None

    backend_claims: list = []
    with (
        patch("app.judging_loop.claim_task", new_callable=AsyncMock) as claim,
        patch("app.judging_loop.renew_lease", new_callable=AsyncMock, return_value=True) as renew,
        patch("app.judging_loop.report_failure", new_callable=AsyncMock) as report,
    ):
        claim.side_effect = record_claim
        yield SimpleNamespace(claims=backend_claims, claim=claim, renew=renew, report=report)


def loop_records(caplog) -> list[logging.LogRecord]:
    """The records the judging loop logged, without the run's own."""
    return [r for r in caplog.records if r.name == "app.judging_loop"]


async def run_loop(judge, time: FakeTime) -> None:
    """Run the loop until FakeTime ends it."""
    with pytest.raises(asyncio.CancelledError):
        await judging_loop.run(
            HOLDER, judge, config, poll_seconds=POLL_SECONDS, sleep=time.sleep, clock=time.clock
        )


class BlockedRun:
    """A judging run that waits until released, recording whether it was cancelled."""

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False
        self.completed = False

    async def __call__(self, task, claim_id):
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        self.completed = True


@pytest.fixture
def stubbed_run(sample_task_cache, sample_findings):
    """
    The real judging run, with the backend reads, both model stages and the write-back
    replaced by stand-ins.
    """
    with (
        patch(
            "app.judging_run.fetch_findings", new_callable=AsyncMock, return_value=sample_findings
        ),
        patch(
            "app.judging_run.fetch_task_data",
            new_callable=AsyncMock,
            return_value=sample_task_cache,
        ) as fetch_task_data,
        patch.object(
            judging_run.deduplicator, "process_findings", new_callable=AsyncMock
        ) as deduplicate,
        patch.object(
            judging_run.evaluator, "evaluate_all_findings", new_callable=AsyncMock
        ) as evaluate,
        patch("app.judging_run.post_results", new_callable=AsyncMock) as post,
    ):
        deduplicate.return_value = {
            "deduplication": {"duplicate_relationships": []},
            "summary": {"originals_found": 3, "duplicates_found": 0},
        }
        evaluate.return_value = {
            "application_results": {"valid_count": 3, "disputed_count": 0, "failed_count": 0}
        }
        yield SimpleNamespace(
            judge=judging_run.process_task,
            fetch_task_data=fetch_task_data,
            evaluate=evaluate,
            post=post,
        )


@pytest.mark.asyncio
class TestPolling:
    async def test_idle_loop_polls_each_interval(self, backend, events, caplog):
        """With nothing due, the loop claims at startup and once per interval, and judges nothing."""
        judge = AsyncMock()
        time = FakeTime(events, polls=3)

        with caplog.at_level(logging.DEBUG, logger="app.judging_loop"):
            await run_loop(judge, time)

        assert events == ["claim", "sleep"] * 3
        assert backend.claim.await_args_list == [call(HOLDER, config)] * 3
        assert time.poll_sleeps == [POLL_SECONDS] * 3
        judge.assert_not_called()
        # An empty poll is logged below INFO.
        assert [r.levelno for r in loop_records(caplog)] == [logging.DEBUG] * 3

    async def test_failed_claim_call_does_not_stop_the_loop(self, backend, events, caplog):
        """A claim that cannot reach the backend, or that it refuses, is logged and asked again."""
        request = httpx.Request("POST", "http://backend.test/api/arbiter/tasks/claim")
        backend.claim.side_effect = [
            httpx.ConnectError("refused", request=request),
            httpx.HTTPStatusError("500", request=request, response=httpx.Response(500)),
            None,
        ]
        time = FakeTime(events, polls=3)

        with caplog.at_level(logging.INFO, logger="app.judging_loop"):
            await run_loop(AsyncMock(), time)

        assert backend.claim.await_count == 3
        assert time.poll_sleeps == [POLL_SECONDS] * 3
        assert [r.levelno for r in loop_records(caplog)] == [logging.ERROR] * 2


@pytest.mark.asyncio
class TestJudging:
    async def test_claimed_task_is_judged_and_written_with_its_claim(
        self, backend, events, stubbed_run, sample_findings, caplog
    ):
        """A claim is logged, judged by the real run and written back once with its claim id."""
        backend.claims.append(CLAIM)
        time = FakeTime(events, polls=2)

        with caplog.at_level(logging.INFO, logger="app.judging_loop"):
            await run_loop(stubbed_run.judge, time)

        stubbed_run.post.assert_awaited_once()
        assert stubbed_run.post.await_args.args[:2] == ("task-1", sample_findings)
        assert stubbed_run.post.await_args.kwargs["claim_id"] == "claim-1"
        assert events == ["claim", "sleep", "claim", "sleep"]
        backend.report.assert_not_called()
        # One INFO line when the task is claimed and one when its run ends, each naming it.
        info = [r.getMessage() for r in loop_records(caplog) if r.levelno == logging.INFO]
        assert len(info) == 2
        assert all("task-1" in message and "claim-1" in message for message in info)

    async def test_one_task_is_judged_at_a_time(self, backend, events):
        """The loop does not claim again while a run is in progress."""
        backend.claims.append(CLAIM)
        run = BlockedRun()
        time = FakeTime(events, polls=2)
        loop = asyncio.create_task(
            judging_loop.run(
                HOLDER, run, config, poll_seconds=POLL_SECONDS, sleep=time.sleep, clock=time.clock
            )
        )

        await run.started.wait()
        for _ in range(10):
            await asyncio.sleep(0)
        assert backend.claim.await_count == 1

        run.release.set()
        with pytest.raises(asyncio.CancelledError):
            await loop
        assert backend.claim.await_count == 2

    async def test_lease_is_renewed_while_judging(self, backend, events):
        """A run held open for three minutes renews the lease each minute with its claim id."""
        time = FakeTime(events, polls=1, renew_until=3 * RENEW_INTERVAL_SECONDS)

        async def three_minute_run(task, claim_id):
            await time.renewed_until.wait()

        backend.claims.append(CLAIM)

        await judging_loop.judge_next(
            HOLDER, three_minute_run, config, sleep=time.sleep, clock=time.clock
        )

        assert backend.renew.await_args_list == [call("task-1", "claim-1", config)] * 3
        backend.report.assert_not_called()

    async def test_lost_claim_cancels_the_run(self, backend, events, caplog):
        """A renewal answered "claim lost" cancels the run, which writes and reports nothing."""
        backend.claims.append(CLAIM)
        backend.renew.return_value = False
        run = BlockedRun()
        time = FakeTime(events, polls=2, renew_until=RENEW_INTERVAL_SECONDS)

        with caplog.at_level(logging.INFO, logger="app.judging_loop"):
            await run_loop(run, time)

        assert run.cancelled
        backend.report.assert_not_called()
        assert events == ["claim", "sleep", "claim", "sleep"]
        # Claimed, lost at renewal, and the run's end.
        assert [r.levelno for r in loop_records(caplog)] == [logging.INFO] * 3
        assert all("task-1" in r.getMessage() for r in loop_records(caplog))

    async def test_unreachable_backend_does_not_cancel_the_run(self, backend, events):
        """A renewal that cannot reach the backend leaves the run going to its write-back."""
        backend.claims.append(CLAIM)
        request = httpx.Request("POST", "http://backend.test/api/arbiter/tasks/task-1/renew")
        two_renewals_failed = asyncio.Event()

        async def unreachable(*_args):
            if backend.renew.await_count == 2:
                two_renewals_failed.set()
            raise httpx.ConnectError("refused", request=request)

        backend.renew.side_effect = unreachable
        write_back = AsyncMock()
        time = FakeTime(events, polls=2, renew_until=2 * RENEW_INTERVAL_SECONDS)

        async def run_past_two_renewals(task, claim_id):
            await two_renewals_failed.wait()
            await write_back(task.taskId, claim_id)

        await run_loop(run_past_two_renewals, time)

        write_back.assert_awaited_once_with("task-1", "claim-1")
        backend.report.assert_not_called()


@pytest.mark.asyncio
class TestFailures:
    @pytest.mark.parametrize(
        ("fault", "reason"),
        [
            pytest.param(
                "evaluation",
                "Judging failed (RuntimeError)",
                id="a-model-stage-raises",
            ),
            pytest.param(
                "context",
                "The task's repository could not be downloaded",
                id="context-not-loaded",
            ),
            pytest.param(
                "write-back-500",
                "Backend answered 500 to the write-back",
                id="write-back-refused",
            ),
            pytest.param(
                "write-back-unreachable",
                "Backend not reached for the write-back (ConnectError)",
                id="write-back-unreachable",
            ),
        ],
    )
    async def test_failed_run_is_reported(self, backend, events, stubbed_run, fault, reason):
        """A run that ends without verdicts is reported once, with a reason that names no address."""
        request = httpx.Request("POST", "http://backend.internal:8080/api/insert-findings")
        faults = {
            "evaluation": (
                stubbed_run.evaluate,
                RuntimeError("LiteLLM at http://litellm.internal:4000 refused"),
            ),
            "context": (
                stubbed_run.fetch_task_data,
                JudgingFailure("The task's repository could not be downloaded"),
            ),
            "write-back-500": (
                stubbed_run.post,
                httpx.HTTPStatusError("500", request=request, response=httpx.Response(500)),
            ),
            "write-back-unreachable": (
                stubbed_run.post,
                httpx.ConnectError("refused by backend.internal", request=request),
            ),
        }
        patched, error = faults[fault]
        patched.side_effect = error
        backend.claims.append(CLAIM)

        await run_loop(stubbed_run.judge, FakeTime(events, polls=2))

        backend.report.assert_awaited_once_with("task-1", "claim-1", reason, config)
        assert "http" not in reason and "internal" not in reason
        assert events == ["claim", "sleep", "claim", "sleep"]

    async def test_stale_write_is_not_reported(self, backend, events, stubbed_run, caplog):
        """A write-back refused as stale (409) is logged; the claim is no longer this arbiter's."""
        stubbed_run.post.side_effect = ClaimLostError("task-1")
        backend.claims.append(CLAIM)

        with caplog.at_level(logging.INFO, logger="app.judging_loop"):
            await run_loop(stubbed_run.judge, FakeTime(events, polls=2))

        backend.report.assert_not_called()
        assert events == ["claim", "sleep", "claim", "sleep"]
        # Claimed, and the run's end.
        assert [r.levelno for r in loop_records(caplog)] == [logging.INFO] * 2
        assert all("task-1" in r.getMessage() for r in loop_records(caplog))

    async def test_unreported_failure_does_not_stop_the_loop(self, backend, events, stubbed_run):
        """A failure report that cannot reach the backend is logged and the loop polls again."""
        stubbed_run.evaluate.side_effect = RuntimeError("model down")
        request = httpx.Request("POST", "http://backend.test/api/arbiter/tasks/task-1/fail")
        backend.report.side_effect = httpx.ConnectError("refused", request=request)
        backend.claims.append(CLAIM)

        await run_loop(stubbed_run.judge, FakeTime(events, polls=2))

        backend.report.assert_awaited_once()
        assert events == ["claim", "sleep", "claim", "sleep"]


@pytest.mark.asyncio
class TestUnreadableClaim:
    async def test_unreadable_claim_is_reported(self, backend, events, caplog):
        """A claim whose task cannot be read is logged with its task and reported at once."""
        backend.claim.side_effect = [UnreadableClaimError("task-1", "claim-1"), None]
        judge = AsyncMock()

        with caplog.at_level(logging.INFO, logger="app.judging_loop"):
            await run_loop(judge, FakeTime(events, polls=2))

        judge.assert_not_called()
        backend.report.assert_awaited_once_with(
            "task-1", "claim-1", UNREADABLE_CLAIM_REASON, config
        )
        assert [r.levelno for r in loop_records(caplog)] == [logging.INFO]
        assert "task-1" in loop_records(caplog)[0].getMessage()


@pytest.mark.asyncio
class TestShutdown:
    async def test_shutdown_reports_the_open_claim(self, backend, events):
        """Stopping the loop mid-run cancels the run and reports the claim before returning."""
        backend.claims.append(CLAIM)
        run = BlockedRun()
        time = FakeTime(events, polls=99)
        loop = asyncio.create_task(
            judging_loop.run(
                HOLDER, run, config, poll_seconds=POLL_SECONDS, sleep=time.sleep, clock=time.clock
            )
        )
        await run.started.wait()

        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop

        assert run.cancelled
        backend.report.assert_awaited_once_with("task-1", "claim-1", SHUTDOWN_REASON, config)
