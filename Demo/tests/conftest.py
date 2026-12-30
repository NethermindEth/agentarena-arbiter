"""
Pytest configuration and shared fixtures.
"""

import asyncio
import tempfile
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from bson import ObjectId

from app.config import Settings
from app.models.finding_db import Severity, Status
from app.types import Task, TaskCache, default_languages
from tests.fake_backend import (
    API_KEY,
    FINDINGS_ENDPOINT,
    REPOSITORY_ENDPOINT,
    TASKS_ENDPOINT,
    FakeBackend,
)


@pytest.fixture
def event_loop():
    """Create an instance of the default event loop for the test session."""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


def create_sample_task(
    task_id: str = "test-task-123",
    title: str = "Test Task",
    description: str = "A task for testing",
    start_time: str = "1735689600",  # 2025-01-01 00:00:00 UTC
    deadline: str = "1893456000",  # 2030-01-01 00:00:00 UTC
) -> Task:
    """Create a sample task for testing with customizable parameters."""
    return Task(
        taskId=task_id,
        projectRepo="https://example.com/repo.git",
        title=title,
        description=description,
        bounty=None,
        status="Open",
        startTime=start_time,
        deadline=deadline,
        selectedBranch="main",
        selectedFiles=["contracts/Vault.sol"],
        selectedDocs=[],
        additionalLinks=[],
        additionalDocs=None,
        qaResponses=[],
    )


@pytest.fixture
def sample_task() -> Task:
    """Create a sample task fixture for testing."""
    return create_sample_task()


@pytest.fixture
def sample_task_cache() -> TaskCache:
    """Create a sample task cache for testing."""
    return TaskCache(
        taskId="test-task-123",
        startTime=datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC),
        deadline=datetime(2030, 1, 1, 0, 0, 0, tzinfo=UTC),
        selectedFilesContent="contract Test { function withdraw() {} }",
        languages=default_languages(),
        selectedDocsContent="Documentation for the test contract",
        additionalLinks=[],
        additionalDocs="",
        qaResponses=[],
    )


@pytest.fixture
def sample_findings() -> list[Mock]:
    """Create mock findings for testing (avoiding database initialization)."""
    base_time = datetime.now(UTC)

    def create_mock_finding(
        title: str, description: str, severity: Severity, file_paths: list[str], agent_id: str
    ) -> Mock:
        """Helper function to create a mock finding with standard initialization."""
        finding = Mock()
        finding._id = ObjectId()
        finding.str_id = str(finding._id)
        finding.title = title
        finding.description = description
        finding.severity = severity
        finding.file_paths = file_paths
        finding.agent_id = agent_id
        finding.status = Status.PENDING
        finding.created_at = base_time
        finding.updated_at = base_time
        finding.model_dump = lambda: {
            "_id": finding.str_id,
            "title": finding.title,
            "description": finding.description,
            "severity": finding.severity.value,
            "file_paths": finding.file_paths,
            "agent_id": finding.agent_id,
            "status": finding.status.value,
            "created_at": finding.created_at.isoformat(),
            "updated_at": finding.updated_at.isoformat(),
        }
        return finding

    # Create mock findings with different data
    findings = [
        create_mock_finding(
            title="Reentrancy vulnerability in withdraw function",
            description="The withdraw function allows external calls before updating balances",
            severity=Severity.HIGH,
            file_paths=["contracts/Vault.sol"],
            agent_id="agent_alice",
        ),
        create_mock_finding(
            title="Reentrancy in withdrawal method",
            description="External call made before balance reduction in withdraw",
            severity=Severity.HIGH,
            file_paths=["contracts/Vault.sol"],
            agent_id="agent_bob",
        ),
        create_mock_finding(
            title="Missing access control",
            description="Admin function lacks proper authorization",
            severity=Severity.MEDIUM,
            file_paths=["contracts/Access.sol"],
            agent_id="agent_alice",
        ),
    ]

    return findings


@pytest.fixture
def mock_httpx_client():
    """Mock httpx AsyncClient for HTTP requests."""
    mock = AsyncMock()
    mock_client = AsyncMock()
    mock_client.get = AsyncMock()
    mock_client.post = AsyncMock()
    mock.__aenter__.return_value = mock_client
    return mock


@pytest.fixture
def client():
    """Create FastAPI test client with the backend calls mocked."""
    # Import here to avoid circular imports and initialization issues
    from fastapi.testclient import TestClient

    from app.main import app

    with patch(
        "app.main.fetch_findings", new_callable=AsyncMock, return_value=[]
    ) as mock_fetch_findings:
        # Created without its lifespan, so the judging loop does not start
        client = TestClient(app, base_url="http://testserver")

        # Attach the mock to the client so tests can configure it
        client.mock_fetch_findings = mock_fetch_findings

        yield client


@pytest.fixture
def fake_backend():
    """Serve every httpx client the code under test creates from a FakeBackend."""
    backend = FakeBackend()
    real_client = httpx.AsyncClient

    def client_on_fake_backend(**kwargs):
        return real_client(transport=httpx.MockTransport(backend.handle), **kwargs)

    with patch("httpx.AsyncClient", client_on_fake_backend):
        yield backend


@pytest.fixture
def backend_config() -> Settings:
    """
    Settings naming the FakeBackend's endpoints and key, with placeholder model settings, as no
    test reaches a model. No `.env` file is read and every setting a test depends on is given
    here, so the developer's environment cannot change them.
    """
    return Settings(
        _env_file=None,
        litellm_server_url="http://litellm.test",
        litellm_api_key=API_KEY,
        backend_api_key=API_KEY,
        backend_findings_endpoint=FINDINGS_ENDPOINT,
        backend_task_repository_endpoint=REPOSITORY_ENDPOINT,
        backend_tasks_endpoint=TASKS_ENDPOINT,
        judging_timeout_seconds=10800.0,
    )


@pytest.fixture
def run_config(backend_config, monkeypatch) -> Settings:
    """Point the judging run, which reads the global settings, at the FakeBackend."""
    from app import judging_run

    monkeypatch.setattr(judging_run, "config", backend_config)
    return backend_config


@pytest.fixture
def watched_disk(tmp_path, monkeypatch):
    """
    Point temporary files and the working directory at an empty folder, so a test can assert that
    the code under test wrote nothing to disk.
    """
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return tmp_path
