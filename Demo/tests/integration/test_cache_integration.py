"""
Integration tests for task data functionality.
Tests real behavior with actual HTTP servers and file system operations.
"""

import io
import shutil
import tempfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest

from app.types import TaskCache


@pytest.fixture
def test_data_dir():
    """Create and cleanup test data directory."""
    temp_dir = tempfile.mkdtemp()
    yield temp_dir
    shutil.rmtree(temp_dir, ignore_errors=True)


class MockHTTPHandler(BaseHTTPRequestHandler):
    """Test HTTP handler for mock server."""

    def do_GET(self):
        if self.path.startswith("/repo/") and self.headers.get("X-API-Key") == "test_key":
            # Serve a real ZIP containing selected files so the app can extract and read them
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
                # Create a proper repository structure with a root directory
                # This mimics how real repository ZIPs are structured (e.g., from GitHub)
                zf.writestr(
                    "repo-main/contracts/Vault.sol",
                    "contract Vault { function withdraw() public {} }",
                )
            zip_bytes = buffer.getvalue()
            self.send_response(200)
            self.send_header("Content-type", "application/zip")
            self.send_header("Content-Length", str(len(zip_bytes)))
            self.end_headers()
            self.wfile.write(zip_bytes)
        else:
            self.send_response(401)
            self.end_headers()

    def log_message(self, format, *args):
        pass  # Suppress server logs


@pytest.fixture
def mock_http_server():
    """Create a mock HTTP server for testing."""
    server = HTTPServer(("127.0.0.1", 0), MockHTTPHandler)
    port = server.server_address[1]

    server_thread = threading.Thread(target=server.serve_forever)
    server_thread.daemon = True
    server_thread.start()

    yield f"http://127.0.0.1:{port}"

    server.shutdown()
    server_thread.join(timeout=1)


@pytest.mark.asyncio
class TestFetchTaskDataIntegration:
    """Integration tests for fetch_task_data with real HTTP communication and file operations."""

    async def test_fetch_task_data_with_real_http_server(self, mock_http_server, test_data_dir):
        """Test fetch_task_data with real HTTP server."""
        from app import judging_run
        from tests.conftest import create_sample_task

        sample_task = create_sample_task(
            task_id="TEST123", description="A task for integration testing"
        )

        with patch("app.judging_run.config") as mock_config:
            mock_config.backend_task_repository_endpoint = f"{mock_http_server}/repo"
            mock_config.backend_api_key = "test_key"
            mock_config.data_dir = test_data_dir

            result = await judging_run.fetch_task_data(sample_task)

            # Verify task cache was created successfully
            assert isinstance(result, TaskCache)
            assert result.taskId == "TEST123"
            assert result.selectedFilesContent
            assert "contract Vault { function withdraw() public {} }" in result.selectedFilesContent

    async def test_fetch_task_data_directory_creation(self, mock_http_server):
        """Test that fetch_task_data creates data directories as needed."""
        import os

        from app import judging_run
        from tests.conftest import create_sample_task

        sample_task = create_sample_task(
            task_id="TEST123", description="A task for integration testing"
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            # Use nested directory that doesn't exist
            data_dir = f"{temp_dir}/nested/cache_data"

            # Verify the directory doesn't exist initially
            assert not os.path.exists(data_dir)

            with patch("app.judging_run.config") as mock_config:
                mock_config.backend_task_repository_endpoint = f"{mock_http_server}/repo"
                mock_config.backend_api_key = "test_key"
                mock_config.data_dir = data_dir

                result = await judging_run.fetch_task_data(sample_task)

                # Verify the data directory was created
                assert os.path.exists(data_dir)
                assert os.path.isdir(data_dir)

                # Verify task repository was stored
                repo_dir = os.path.join(data_dir, "repo_TEST123")
                assert os.path.exists(repo_dir)
                assert os.path.isdir(repo_dir)

                # Verify the selected file exists in the repository
                contracts_file = os.path.join(repo_dir, "contracts", "Vault.sol")
                assert os.path.exists(contracts_file)

                # Verify the file content matches what we put in the mock ZIP
                with open(contracts_file) as f:
                    content = f.read()
                    assert "contract Vault { function withdraw() public {} }" in content

                # Verify result contains processed content
                assert result is not None
                assert result.selectedFilesContent
                assert (
                    "contract Vault { function withdraw() public {} }"
                    in result.selectedFilesContent
                )
