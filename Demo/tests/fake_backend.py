"""
A stand-in for the AgentArena backend's HTTP side, served to the real httpx client through
`httpx.MockTransport`, so the clients' status handling runs against real responses.
"""

import io
import json
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from bson import ObjectId

BACKEND = "http://backend.test"
TASKS_ENDPOINT = f"{BACKEND}/api/arbiter/tasks"
FINDINGS_ENDPOINT = f"{BACKEND}/api/insert-findings"
REPOSITORY_PATH = "/api/task-repository"
REPOSITORY_ENDPOINT = f"{BACKEND}{REPOSITORY_PATH}"
API_KEY = "test-key"

# An answer the compose backend served to POST /api/arbiter/tasks/claim on 2026-12-07.
RECORDED_CLAIM = json.loads((Path(__file__).parent / "resources" / "claim.json").read_text())

# A response, an exception to raise, or a coroutine function awaited for a late answer.
Answer = httpx.Response | Exception | Callable[[], Awaitable[httpx.Response]]


@dataclass(frozen=True)
class SentRequest:
    """One request a client sent, as the backend received it."""

    method: str
    path: str
    params: dict[str, str]
    api_key: str | None
    body: Any
    read_timeout: float | None


class FakeBackend:
    """
    Answers each request with the next answer queued for its method and path, or else with the
    standing answer set for them, and records every request. A path with neither answers 404.
    """

    def __init__(self):
        self.queued: dict[str, list[Answer]] = {}
        self.standing: dict[str, httpx.Response] = {}
        self.sent: list[SentRequest] = []

    def answer(self, method: str, path: str, *answers: Answer) -> None:
        """Queue answers for requests to `path`, in order."""
        self.queued.setdefault(f"{method} {path}", []).extend(answers)

    def answer_every(self, method: str, path: str, answer: httpx.Response) -> None:
        """Answer every request to `path` that finds nothing queued with `answer`."""
        self.standing[f"{method} {path}"] = answer

    async def handle(self, request: httpx.Request) -> httpx.Response:
        """Record the request and give its answer."""
        # The raw path keeps percent-escapes, so a test sees how a task id was escaped.
        path = request.url.raw_path.decode().split("?")[0]
        self.sent.append(
            SentRequest(
                method=request.method,
                path=path,
                params=dict(request.url.params),
                api_key=request.headers.get("X-API-Key"),
                body=json.loads(request.content) if request.content else None,
                read_timeout=request.extensions["timeout"]["read"],
            )
        )
        route = f"{request.method} {path}"
        answers = self.queued.get(route, [])
        if answers:
            return await _given(answers.pop(0))

        standing = self.standing.get(route)
        if standing is not None:
            # A fresh copy each time, as a client owns the response it was handed.
            return httpx.Response(
                standing.status_code, headers=standing.headers, content=standing.content
            )

        return httpx.Response(404, json={"detail": "Not Found"})

    def requests_to(self, method: str, path: str) -> list[SentRequest]:
        """The requests sent with `method` to `path`, in order."""
        return [sent for sent in self.sent if sent.method == method and sent.path == path]


async def _given(answer: Answer) -> httpx.Response:
    """Return the response an answer stands for, raising it if it is an exception."""
    if isinstance(answer, Exception):
        raise answer

    if isinstance(answer, httpx.Response):
        return answer

    return await answer()


def listed_finding(finding_id: ObjectId, **overrides: Any) -> dict[str, Any]:
    """A finding as the backend's findings listing returns it."""
    listed_at = "2026-01-02T00:00:00Z"
    return {
        "_id": str(finding_id),
        "title": "Reentrancy",
        "description": "withdraw",
        "severity": "High",
        "file_paths": ["a.sol"],
        "agent_id": "agent-1",
        "status": "pending",
        "duplicateOf": None,
        "deduplication_comment": None,
        "evaluated_severity": None,
        "evaluation_comment": None,
        "created_at": listed_at,
        "updated_at": listed_at,
        **overrides,
    }


def repository_zip(files: dict[str, str]) -> bytes:
    """Return a ZIP holding `files` under one root directory, as the backend serves a repository."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, content in files.items():
            archive.writestr(f"repo-main/{path}", content)

    return buffer.getvalue()
