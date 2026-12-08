"""
Integration test for loading a claimed task's context: `fetch_task_data` downloads a real
repository ZIP from an HTTP server on a local socket and reads the selected files from it.
"""

import io
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.types import TaskCache
from tests.fake_backend import API_KEY


class MockHTTPHandler(BaseHTTPRequestHandler):
    """Test HTTP handler for mock server."""

    def do_GET(self):
        if self.path.startswith("/repo/") and self.headers.get("X-API-Key") == API_KEY:
            # Serve a real ZIP containing the selected file, so the app reads it from the archive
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

    async def test_fetch_task_data_with_real_http_server(
        self, mock_http_server, backend_config, monkeypatch
    ):
        """Test fetch_task_data with real HTTP server."""
        from app import judging_run
        from tests.conftest import create_sample_task

        sample_task = create_sample_task(
            task_id="TEST123", description="A task for integration testing"
        )

        server_config = backend_config.model_copy(
            update={"backend_task_repository_endpoint": f"{mock_http_server}/repo"}
        )
        monkeypatch.setattr(judging_run, "config", server_config)

        result = await judging_run.fetch_task_data(sample_task)

        # Verify task cache was created successfully
        assert isinstance(result, TaskCache)
        assert result.taskId == "TEST123"
        assert result.selectedFilesContent
        assert "contract Vault { function withdraw() public {} }" in result.selectedFilesContent
