"""
The judging loop against the FakeBackend, through the real judging queue and findings clients;
where a test needs the real run, only its two model stages are stand-ins.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from bson import ObjectId

from app import backend_findings, judging_loop, judging_run
from app.backend_findings import WRITE_BACK_WAITS_SECONDS
from app.config import Settings
from app.judging_loop import RENEW_INTERVAL_SECONDS, SHUTDOWN_REASON, UNREADABLE_CLAIM_REASON
from app.types import Task
from tests.fake_backend import (
    API_KEY,
    RECORDED_CLAIM,
    REPOSITORY_PATH,
    FakeBackend,
    listed_finding,
    repository_zip,
)

HOLDER = "arbiter-0"
# Unlike the default, which equals the renewal interval, so FakeTime tells the two sleeps apart.
POLL_SECONDS = 45.0
TASK = Task.model_validate(RECORDED_CLAIM["task"])
CLAIM_ID = RECORDED_CLAIM["claim_id"]
CLAIM_PATH = "/api/arbiter/tasks/claim"
RENEW_PATH = f"/api/arbiter/tasks/{TASK.taskId}/renew"
FAIL_PATH = f"/api/arbiter/tasks/{TASK.taskId}/fail"
FINDINGS_PATH = f"/api/arbiter/tasks/{TASK.taskId}/findings"
TASK_REPOSITORY_PATH = f"{REPOSITORY_PATH}/{TASK.taskId}"
WRITE_BACK_PATH = "/api/insert-findings"
# What the backend receives from a run that claims a task and writes its verdicts back.
JUDGED_TASK = [CLAIM_PATH, FINDINGS_PATH, TASK_REPOSITORY_PATH, WRITE_BACK_PATH]
POLL = "poll sleep"


def claim_answer() -> httpx.Response:
    """The backend handing this arbiter the recorded claim."""
    return httpx.Response(200, json=RECORDED_CLAIM)


def unreadable_claim_answer() -> httpx.Response:
    """The recorded claim with a task this arbiter cannot read."""
    task = {**RECORDED_CLAIM["task"], "selectedFiles": 7}
    return httpx.Response(200, json={**RECORDED_CLAIM, "task": task})


class FakeTime:
    """
    The loop's injected sleep.

    A poll sleep returns at once and notes how many requests the backend had received when it
    started, which places it among them in `timeline`; the `polls`-th one raises CancelledError, as
    a shutdown would, which ends the loop. The first `renewals` renewal sleeps return at once;
    the next one comes after every renewal has had its answer, so it sets `renewals_answered` and
    waits until the run cancels it. A deadline sleep returns at once when `deadline_passes`, and
    otherwise waits until the pass cancels it. The three sleeps are told apart by their length.
    """

    def __init__(
        self,
        backend: FakeBackend,
        config: Settings,
        *,
        polls: int,
        renewals: int = 0,
        deadline_passes: bool = False,
    ):
        self.backend = backend
        self.judging_timeout = config.judging_timeout_seconds
        assert len({POLL_SECONDS, RENEW_INTERVAL_SECONDS, self.judging_timeout}) == 3, (
            "FakeTime tells the poll, renewal and deadline sleeps apart by their length"
        )
        self.polls = polls
        self.renewals = renewals
        self.deadline_passes = deadline_passes
        self.requests_before_polls: list[int] = []
        self.renewals_answered = asyncio.Event()
        self.deadlines_started = 0
        self.deadlines_cancelled = 0

    async def sleep(self, seconds: float) -> None:
        if seconds == POLL_SECONDS:
            self.requests_before_polls.append(len(self.backend.sent))
            if len(self.requests_before_polls) == self.polls:
                raise asyncio.CancelledError
            return

        if seconds == self.judging_timeout:
            await self._deadline()
            return

        assert seconds == RENEW_INTERVAL_SECONDS
        if self.renewals == 0:
            self.renewals_answered.set()
            await asyncio.Event().wait()
        self.renewals -= 1

    def timeline(self) -> list[str]:
        """The paths the backend received and the poll sleeps, in the order they happened."""
        entries = [sent.path for sent in self.backend.sent]
        # Latest first, so each insertion leaves the positions of the earlier ones in place.
        for received in reversed(self.requests_before_polls):
            entries.insert(received, POLL)

        return entries

    async def _deadline(self) -> None:
        self.deadlines_started += 1
        if self.deadline_passes:
            return

        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.deadlines_cancelled += 1
            raise


@pytest.fixture
def backend(fake_backend):
    """The FakeBackend with nothing due, every renewal holding and every failure report taken."""
    fake_backend.answer_every("POST", CLAIM_PATH, httpx.Response(204))
    fake_backend.answer_every("POST", RENEW_PATH, httpx.Response(200, json={}))
    fake_backend.answer_every("POST", FAIL_PATH, httpx.Response(204))
    return fake_backend


def loop_records(caplog) -> list[logging.LogRecord]:
    """The records the judging loop logged, without the run's own."""
    return [r for r in caplog.records if r.name == "app.judging_loop"]


def failure_reports(backend: FakeBackend) -> list[str]:
    """The reasons the backend received at the claimed task's fail route, each under the claim."""
    reports = [sent.body for sent in backend.requests_to("POST", FAIL_PATH)]
    assert all(report["claim_id"] == CLAIM_ID for report in reports)

    return [report["reason"] for report in reports]


async def run_loop(judge, config: Settings, time: FakeTime) -> None:
    """Run the loop until FakeTime ends it."""
    with pytest.raises(asyncio.CancelledError):
        await judging_loop.run(HOLDER, judge, config, poll_seconds=POLL_SECONDS, sleep=time.sleep)


class RecordedRun:
    """A judging run that ends at once, recording the task and the claim id it was given."""

    def __init__(self):
        self.given: list[tuple[Task, str]] = []

    async def __call__(self, task, claim_id):
        self.given.append((task, claim_id))


class BlockedRun:
    """A judging run, or a stage of one, that waits until released, recording a cancellation."""

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def __call__(self, *_args):
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


@pytest.fixture
def stubbed_run(backend, run_config, monkeypatch):
    """
    The real judging run on the FakeBackend, which lists two findings, serves the repository and
    takes the write-back; both model stages are stand-ins, and a write-back is resent at once.
    """
    finding_ids = [str(ObjectId()), str(ObjectId())]
    listing = [
        listed_finding(finding_id, file_paths=["src/Cred.sol"]) for finding_id in finding_ids
    ]
    backend.answer_every("GET", FINDINGS_PATH, httpx.Response(200, json=listing))
    archive = repository_zip({"src/Cred.sol": "contract Cred {}"})
    backend.answer_every("GET", TASK_REPOSITORY_PATH, httpx.Response(200, content=archive))
    backend.answer_every("POST", WRITE_BACK_PATH, httpx.Response(200, json=len(listing)))
    monkeypatch.setattr(
        backend_findings, "WRITE_BACK_WAITS_SECONDS", (0,) * len(WRITE_BACK_WAITS_SECONDS)
    )
    with (
        patch.object(
            judging_run.deduplicator, "process_findings", new_callable=AsyncMock
        ) as deduplicate,
        patch.object(
            judging_run.evaluator, "evaluate_all_findings", new_callable=AsyncMock
        ) as evaluate,
    ):
        deduplicate.return_value = {
            "deduplication": {"duplicate_relationships": []},
            "summary": {"originals_found": 2, "duplicates_found": 0},
        }
        evaluate.return_value = {
            "application_results": {"valid_count": 2, "disputed_count": 0, "failed_count": 0}
        }
        yield SimpleNamespace(
            judge=judging_run.process_task,
            finding_ids=finding_ids,
            deduplicate=deduplicate,
            evaluate=evaluate,
        )


@pytest.mark.asyncio
class TestPolling:
    async def test_idle_loop_polls_each_interval(self, backend, backend_config, caplog):
        """With nothing due, the loop claims at startup and once per interval, and judges nothing."""
        judge = RecordedRun()
        time = FakeTime(backend, backend_config, polls=3)

        with caplog.at_level(logging.DEBUG, logger="app.judging_loop"):
            await run_loop(judge, backend_config, time)

        assert time.timeline() == [CLAIM_PATH, POLL] * 3
        assert [(sent.body, sent.api_key) for sent in backend.sent] == [
            ({"holder": HOLDER}, API_KEY)
        ] * 3
        assert judge.given == []
        # An empty poll is logged below INFO.
        assert [r.levelno for r in loop_records(caplog)] == [logging.DEBUG] * 3

    async def test_failed_claim_call_does_not_stop_the_loop(self, backend, backend_config, caplog):
        """A claim that cannot reach the backend, or that it refuses, is logged and asked again."""
        backend.answer("POST", CLAIM_PATH, httpx.ConnectError("refused"), httpx.Response(500))
        time = FakeTime(backend, backend_config, polls=3)

        with caplog.at_level(logging.INFO, logger="app.judging_loop"):
            await run_loop(RecordedRun(), backend_config, time)

        assert time.timeline() == [CLAIM_PATH, POLL] * 3
        assert [r.levelno for r in loop_records(caplog)] == [logging.ERROR] * 2


@pytest.mark.asyncio
class TestJudging:
    async def test_backlog_is_claimed_without_a_poll_sleep(self, backend, backend_config):
        """After a pass that claimed a task the loop claims again at once; an empty one waits."""
        backend.answer("POST", CLAIM_PATH, claim_answer(), claim_answer())
        time = FakeTime(backend, backend_config, polls=1)

        await run_loop(RecordedRun(), backend_config, time)

        assert time.timeline() == [CLAIM_PATH, CLAIM_PATH, CLAIM_PATH, POLL]

    async def test_run_within_the_deadline_is_not_affected(self, backend, backend_config):
        """A run that ends before the deadline is judged as usual, and its deadline ends with it."""
        backend.answer("POST", CLAIM_PATH, claim_answer())
        judge = RecordedRun()
        time = FakeTime(backend, backend_config, polls=1)

        await judging_loop.judge_next(HOLDER, judge, backend_config, sleep=time.sleep)

        assert judge.given == [(TASK, CLAIM_ID)]
        assert failure_reports(backend) == []
        assert time.deadlines_started == 1
        assert time.deadlines_cancelled == 1

    async def test_run_ending_with_the_deadline_is_judged(self, backend, backend_config):
        """When the run ends in the same turn the deadline passes, the run's outcome wins."""
        backend.answer("POST", CLAIM_PATH, claim_answer())
        judge = RecordedRun()
        time = FakeTime(backend, backend_config, polls=1, deadline_passes=True)

        await judging_loop.judge_next(HOLDER, judge, backend_config, sleep=time.sleep)

        assert judge.given == [(TASK, CLAIM_ID)]
        assert failure_reports(backend) == []
        # The deadline was not cancelled: it had passed by the time the pass looked.
        assert time.deadlines_started == 1
        assert time.deadlines_cancelled == 0

    async def test_run_past_the_deadline_is_cancelled_and_reported(self, backend, backend_config):
        """A run held past the deadline is cancelled and reported once, and the loop goes on."""
        backend.answer("POST", CLAIM_PATH, claim_answer())
        run = BlockedRun()
        time = FakeTime(backend, backend_config, polls=1, deadline_passes=True)

        await run_loop(run, backend_config, time)

        assert run.cancelled
        limit = backend_config.judging_timeout_seconds
        assert failure_reports(backend) == [f"Judging ran past its limit of {limit:.0f} s"]
        assert time.timeline() == [CLAIM_PATH, FAIL_PATH, CLAIM_PATH, POLL]

    async def test_claimed_task_is_judged_and_written_with_its_claim(
        self, backend, backend_config, stubbed_run, caplog
    ):
        """A claim is logged, judged by the real run and written back once with its claim id."""
        backend.answer("POST", CLAIM_PATH, claim_answer())
        time = FakeTime(backend, backend_config, polls=1)

        with caplog.at_level(logging.INFO, logger="app.judging_loop"):
            await run_loop(stubbed_run.judge, backend_config, time)

        assert time.timeline() == [*JUDGED_TASK, CLAIM_PATH, POLL]
        [write_back] = backend.requests_to("POST", WRITE_BACK_PATH)
        assert (write_back.body["task_id"], write_back.body["claim_id"]) == (TASK.taskId, CLAIM_ID)
        assert [finding["id"] for finding in write_back.body["findings"]] == stubbed_run.finding_ids
        assert failure_reports(backend) == []
        # One INFO line when the task is claimed and one when its run ends, each naming it.
        info = [r.getMessage() for r in loop_records(caplog) if r.levelno == logging.INFO]
        assert len(info) == 2
        assert all(TASK.taskId in message and CLAIM_ID in message for message in info)

    async def test_one_task_is_judged_at_a_time(self, backend, backend_config):
        """The loop does not claim again while a run is in progress."""
        backend.answer("POST", CLAIM_PATH, claim_answer())
        run = BlockedRun()
        time = FakeTime(backend, backend_config, polls=1)
        loop = asyncio.create_task(
            judging_loop.run(
                HOLDER, run, backend_config, poll_seconds=POLL_SECONDS, sleep=time.sleep
            )
        )

        await run.started.wait()
        for _ in range(10):
            await asyncio.sleep(0)
        assert len(backend.requests_to("POST", CLAIM_PATH)) == 1

        run.release.set()
        with pytest.raises(asyncio.CancelledError):
            await loop
        assert len(backend.requests_to("POST", CLAIM_PATH)) == 2

    async def test_lease_is_renewed_while_judging(self, backend, backend_config):
        """A run held open for three minutes renews the lease each minute with its claim id."""
        time = FakeTime(backend, backend_config, polls=1, renewals=3)

        async def three_minute_run(task, claim_id):
            await time.renewals_answered.wait()

        backend.answer("POST", CLAIM_PATH, claim_answer())

        await judging_loop.judge_next(HOLDER, three_minute_run, backend_config, sleep=time.sleep)

        renewals = backend.requests_to("POST", RENEW_PATH)
        assert [(sent.body, sent.api_key) for sent in renewals] == [
            ({"claim_id": CLAIM_ID}, API_KEY)
        ] * 3
        assert failure_reports(backend) == []

    async def test_lost_claim_cancels_the_run(self, backend, backend_config, caplog):
        """A renewal answered "claim lost" cancels the run, which writes and reports nothing."""
        backend.answer("POST", CLAIM_PATH, claim_answer())
        backend.answer("POST", RENEW_PATH, httpx.Response(409))
        run = BlockedRun()
        time = FakeTime(backend, backend_config, polls=1, renewals=1)

        with caplog.at_level(logging.INFO, logger="app.judging_loop"):
            await run_loop(run, backend_config, time)

        assert run.cancelled
        assert time.timeline() == [CLAIM_PATH, RENEW_PATH, CLAIM_PATH, POLL]
        # Claimed, lost at renewal, and the run's end.
        assert [r.levelno for r in loop_records(caplog)] == [logging.INFO] * 3
        assert all(TASK.taskId in r.getMessage() for r in loop_records(caplog))

    async def test_lost_claim_stops_the_real_run_before_its_write_back(
        self, backend, backend_config, stubbed_run
    ):
        """A 409 at renewal stops the real run mid-judging: nothing is written back or reported."""
        held_stage = BlockedRun()

        async def held_deduplication(*_args):
            await held_stage()

        stubbed_run.deduplicate.side_effect = held_deduplication

        async def claim_lost_while_judging() -> httpx.Response:
            await held_stage.started.wait()
            return httpx.Response(409)

        backend.answer("POST", CLAIM_PATH, claim_answer())
        backend.answer("POST", RENEW_PATH, claim_lost_while_judging)
        time = FakeTime(backend, backend_config, polls=1, renewals=1)

        await run_loop(stubbed_run.judge, backend_config, time)

        assert held_stage.cancelled
        assert len(backend.requests_to("POST", RENEW_PATH)) == 1
        assert backend.requests_to("POST", WRITE_BACK_PATH) == []
        assert failure_reports(backend) == []

    @pytest.mark.parametrize(
        "failed_renewal",
        [
            pytest.param(lambda: httpx.ConnectError("refused"), id="unreachable"),
            pytest.param(lambda: httpx.Response(404), id="404"),
            pytest.param(lambda: httpx.Response(503), id="503"),
        ],
    )
    async def test_failed_renewal_does_not_cancel_the_run(
        self, backend, backend_config, stubbed_run, failed_renewal
    ):
        """A renewal that fails other than with 409 leaves the real run going to its write-back."""
        time = FakeTime(backend, backend_config, polls=1, renewals=2)
        deduplicated = stubbed_run.deduplicate.return_value

        async def deduplicate_after_the_renewals(*_args):
            await time.renewals_answered.wait()
            return deduplicated

        stubbed_run.deduplicate.side_effect = deduplicate_after_the_renewals
        backend.answer("POST", CLAIM_PATH, claim_answer())
        backend.answer("POST", RENEW_PATH, failed_renewal(), failed_renewal())

        await run_loop(stubbed_run.judge, backend_config, time)

        assert len(backend.requests_to("POST", RENEW_PATH)) == 2
        [write_back] = backend.requests_to("POST", WRITE_BACK_PATH)
        assert write_back.body["claim_id"] == CLAIM_ID
        assert failure_reports(backend) == []


def model_stage_raises(backend: FakeBackend, run: SimpleNamespace) -> None:
    run.evaluate.side_effect = RuntimeError("LiteLLM at http://litellm.internal:4000 refused")


def selected_files_missing(backend: FakeBackend, run: SimpleNamespace) -> None:
    archive = repository_zip({"README.md": "no code"})
    backend.answer("GET", TASK_REPOSITORY_PATH, httpx.Response(200, content=archive))


def write_back_refused(backend: FakeBackend, run: SimpleNamespace) -> None:
    backend.answer_every("POST", WRITE_BACK_PATH, httpx.Response(500))


def write_back_unreachable(backend: FakeBackend, run: SimpleNamespace) -> None:
    attempts = len(WRITE_BACK_WAITS_SECONDS) + 1
    errors = [httpx.ConnectError("refused by backend.internal") for _ in range(attempts)]
    backend.answer("POST", WRITE_BACK_PATH, *errors)


@pytest.mark.asyncio
class TestFailures:
    @pytest.mark.parametrize(
        ("fault", "reason"),
        [
            pytest.param(
                model_stage_raises,
                "Judging failed (RuntimeError)",
                id="a-model-stage-raises",
            ),
            pytest.param(
                selected_files_missing,
                "None of the task's selected files could be read",
                id="context-not-loaded",
            ),
            pytest.param(
                write_back_refused,
                "Backend answered 500 to the write-back",
                id="write-back-refused",
            ),
            pytest.param(
                write_back_unreachable,
                "Backend not reached for the write-back (ConnectError)",
                id="write-back-unreachable",
            ),
        ],
    )
    async def test_failed_run_is_reported(
        self, backend, backend_config, stubbed_run, fault, reason
    ):
        """A run that ends without verdicts is reported once, with a reason that names no address."""
        fault(backend, stubbed_run)
        backend.answer("POST", CLAIM_PATH, claim_answer())
        time = FakeTime(backend, backend_config, polls=1)

        await run_loop(stubbed_run.judge, backend_config, time)

        assert failure_reports(backend) == [reason]
        assert "http" not in reason and "internal" not in reason
        assert time.timeline()[-3:] == [FAIL_PATH, CLAIM_PATH, POLL]

    async def test_stale_write_is_not_reported(self, backend, backend_config, stubbed_run, caplog):
        """A write-back refused as stale (409) is logged; the claim is no longer this arbiter's."""
        backend.answer("POST", WRITE_BACK_PATH, httpx.Response(409))
        backend.answer("POST", CLAIM_PATH, claim_answer())
        time = FakeTime(backend, backend_config, polls=1)

        with caplog.at_level(logging.INFO, logger="app.judging_loop"):
            await run_loop(stubbed_run.judge, backend_config, time)

        assert time.timeline() == [*JUDGED_TASK, CLAIM_PATH, POLL]
        # Claimed, and the run's end.
        assert [r.levelno for r in loop_records(caplog)] == [logging.INFO] * 2
        assert all(TASK.taskId in r.getMessage() for r in loop_records(caplog))

    async def test_unreported_failure_does_not_stop_the_loop(
        self, backend, backend_config, stubbed_run
    ):
        """A failure report that cannot reach the backend is logged and the loop polls again."""
        stubbed_run.evaluate.side_effect = RuntimeError("model down")
        backend.answer("POST", FAIL_PATH, httpx.ConnectError("refused"))
        backend.answer("POST", CLAIM_PATH, claim_answer())
        time = FakeTime(backend, backend_config, polls=1)

        await run_loop(stubbed_run.judge, backend_config, time)

        assert failure_reports(backend) == ["Judging failed (RuntimeError)"]
        assert time.timeline()[-3:] == [FAIL_PATH, CLAIM_PATH, POLL]


@pytest.mark.asyncio
class TestUnreadableClaim:
    async def test_unreadable_claim_is_reported(self, backend, backend_config, caplog):
        """A claim whose task cannot be read is logged with its task and reported at once."""
        backend.answer("POST", CLAIM_PATH, unreadable_claim_answer())
        judge = RecordedRun()
        time = FakeTime(backend, backend_config, polls=1)

        with caplog.at_level(logging.INFO, logger="app.judging_loop"):
            await run_loop(judge, backend_config, time)

        assert judge.given == []
        assert failure_reports(backend) == [UNREADABLE_CLAIM_REASON]
        assert [r.levelno for r in loop_records(caplog)] == [logging.INFO]
        assert TASK.taskId in loop_records(caplog)[0].getMessage()
        # The claim is followed by the next one at once, and the empty pass by one poll sleep.
        assert time.timeline() == [CLAIM_PATH, FAIL_PATH, CLAIM_PATH, POLL]


@pytest.mark.asyncio
class TestShutdown:
    async def test_shutdown_reports_the_open_claim(self, backend, backend_config):
        """Stopping the loop mid-run cancels the run and reports the claim before returning."""
        backend.answer("POST", CLAIM_PATH, claim_answer())
        run = BlockedRun()
        time = FakeTime(backend, backend_config, polls=99)
        loop = asyncio.create_task(
            judging_loop.run(
                HOLDER, run, backend_config, poll_seconds=POLL_SECONDS, sleep=time.sleep
            )
        )
        await run.started.wait()

        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop

        assert run.cancelled
        assert failure_reports(backend) == [SHUTDOWN_REASON]
