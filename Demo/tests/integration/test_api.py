"""
Integration tests for all API endpoints.
Comprehensive testing including success scenarios, error handling, and edge cases.
"""

from unittest.mock import AsyncMock, patch

import pytest
from bson import ObjectId

from app.models.finding_db import FindingDB


class TestRootEndpoint:
    """Test the root endpoint."""

    def test_root_endpoint(self, client):
        """Test that root endpoint returns welcome message."""
        response = client.get("/")
        assert response.status_code == 200
        assert response.json() == {"message": "Welcome to the ArbiterAgent API!"}


class TestTaskFindingsEndpoint:
    """Test /tasks/{task_id}/findings endpoint."""

    @patch("app.main.config")
    def test_get_task_findings_success(self, mock_config, client):
        """Each finding is answered whole, its ObjectId as a string.

        Real findings, not mocks: an ObjectId has no JSON form of its own.
        """
        mock_config.backend_api_key = "test-key"
        finding = FindingDB(
            id=ObjectId(),
            agent_id="agent-1",
            title="Reentrancy",
            description="The withdraw function calls out before it updates the balance.",
            severity="High",
            file_paths=["src/Vault.sol"],
        )
        client.mock_fetch_findings.return_value = [finding]

        response = client.get("/tasks/test-task-123/findings", headers={"X-API-Key": "test-key"})

        assert response.status_code == 200
        (answered,) = response.json()
        assert answered["id"] == str(finding.id)
        assert answered["title"] == "Reentrancy"
        assert answered["status"] == "pending"

    @patch("app.main.config")
    def test_get_task_findings_empty(self, mock_config, client):
        """Test retrieval of task findings when none exist."""
        mock_config.backend_api_key = "test-key"
        client.mock_fetch_findings.return_value = []

        response = client.get("/tasks/test-task-123/findings", headers={"X-API-Key": "test-key"})

        assert response.status_code == 200
        result = response.json()

        assert result == []

    @patch("app.main.config")
    def test_get_task_findings_invalid_api_key(self, mock_config, client):
        """Test getting task findings with invalid API key."""
        mock_config.backend_api_key = "correct-key"

        response = client.get("/tasks/test-task/findings", headers={"X-API-Key": "wrong-key"})

        assert response.status_code == 401
        assert "Invalid API key" in response.text

    @patch("app.main.config")
    def test_get_task_findings_database_error(self, mock_config, client):
        """Test getting task findings when database error occurs."""
        mock_config.backend_api_key = "test-key"
        client.mock_fetch_findings.side_effect = Exception("Database connection failed")

        response = client.get("/tasks/test-task/findings", headers={"X-API-Key": "test-key"})

        assert response.status_code == 500
        assert "Error retrieving findings" in response.text
        # The error text, which can name the backend's URL, stays in the log.
        assert "Database connection failed" not in response.text

    @patch("app.main.config")
    def test_get_task_findings_unknown_task(self, mock_config, client):
        """A task the backend does not know is a 404, not a server error."""
        mock_config.backend_api_key = "test-key"
        client.mock_fetch_findings.return_value = None

        response = client.get("/tasks/missing/findings", headers={"X-API-Key": "test-key"})

        assert response.status_code == 404


class TestNoTaskTriggerRoutes:
    """The backend's judging queue alone decides what is judged; no route schedules or runs one."""

    @pytest.mark.parametrize("path", ["/schedule-task/task-1", "/tasks/task-1/process"])
    def test_removed_routes_are_404(self, client, path):
        """No route schedules a task or starts a run."""
        response = client.post(path, headers={"X-API-Key": "test-key"})

        assert response.status_code == 404


class TestLifespan:
    """The service runs the judging loop for as long as it serves."""

    def test_judging_loop_claims_at_startup(self):
        """Startup asks the backend for a claim under the host's name; shutdown stops the loop."""
        from fastapi.testclient import TestClient

        from app.judging_loop import holder_name
        from app.main import app, config

        with patch(
            "app.judging_loop.claim_task", new_callable=AsyncMock, return_value=None
        ) as claim:
            with TestClient(app) as client:
                # The loop runs beside startup; requests give it turns on the event loop.
                for _ in range(50):
                    if claim.await_count:
                        break
                    client.get("/")

        claim.assert_awaited_once_with(holder_name(), config)
