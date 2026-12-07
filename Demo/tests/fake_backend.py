"""
A stand-in for the AgentArena backend's HTTP side, served to the real httpx client through
`httpx.MockTransport`, so the clients' status handling runs against real responses.
"""

import json
from dataclasses import dataclass
from typing import Any

import httpx

BACKEND = "http://backend.test"
TASKS_ENDPOINT = f"{BACKEND}/api/arbiter/tasks"
FINDINGS_ENDPOINT = f"{BACKEND}/api/insert-findings"
API_KEY = "test-key"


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
    Answers each request with the next answer queued for its method and path, a response or an
    exception to raise, and records every request. A path with nothing queued answers 404.
    """

    def __init__(self):
        self.queued: dict[str, list[httpx.Response | Exception]] = {}
        self.sent: list[SentRequest] = []

    def answer(self, method: str, path: str, *answers: httpx.Response | Exception) -> None:
        """Queue answers for requests to `path`, in order."""
        self.queued.setdefault(f"{method} {path}", []).extend(answers)

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Record the request and give its queued answer."""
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
        answers = self.queued.get(f"{request.method} {path}", [])
        if not answers:
            return httpx.Response(404, json={"detail": "Not Found"})

        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer

        return answer

    def requests_to(self, method: str, path: str) -> list[SentRequest]:
        """The requests sent with `method` to `path`, in order."""
        return [sent for sent in self.sent if sent.method == method and sent.path == path]
