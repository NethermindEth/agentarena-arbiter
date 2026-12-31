"""
The arbiter's FastAPI service: the lifespan that runs the judging loop over the judging run, and
the read-only findings route.
"""

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from app import judging_loop
from app.backend_findings import fetch_findings
from app.config import config
from app.judging_run import process_task

# Initialize logger
logger = logging.getLogger(__name__)
logger.setLevel(getattr(logging, config.log_level.upper(), logging.INFO))

# Configure logging to both console and file
log_format = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
logging.basicConfig(
    level=getattr(logging, config.log_level.upper(), logging.INFO),
    format=log_format,
    handlers=[logging.StreamHandler()],
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Run the judging loop for as long as the service serves."""
    judging = asyncio.create_task(
        judging_loop.run(
            judging_loop.holder_name(),
            process_task,
            config,
            poll_seconds=config.claim_poll_seconds,
            sleep=asyncio.sleep,
        )
    )
    logger.info(f"Started the judging loop, polling every {config.claim_poll_seconds:.0f} s")

    yield

    # Cancelling reports a claim still being judged, so it is offered again without waiting
    # out its lease.
    judging.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await judging


# Initialize FastAPI app after lifespan function definition
app = FastAPI(
    title="Security Findings API",
    description="API for managing security findings and deduplication",
    version="1.3.0",  # x-release-please-version
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3001",
    ],
    allow_credentials=True,
    allow_methods=["*"],  # Allow all methods
    allow_headers=["*"],  # Allow all headers
)


@app.get("/")
async def root():
    """Root endpoint."""
    return {"message": "Welcome to the ArbiterAgent API!"}


@app.get("/tasks/{task_id}/findings", response_model=list[dict[str, Any]])
async def get_task_findings(task_id: str, x_api_key: str = Header(..., alias="X-API-Key")):
    """
    Get all findings for a task.

    Args:
        task_id: Task identifier

    Returns:
        List of findings for the task
    """
    try:
        if x_api_key != config.backend_api_key:
            raise HTTPException(status_code=401, detail="Invalid API key")

        findings = await fetch_findings(task_id, config)
        if findings is None:
            raise HTTPException(status_code=404, detail=f"Task {task_id} not found")
        # The id is an ObjectId, which has no JSON form.
        return [
            {**finding.model_dump(mode="json", exclude={"id"}), "id": finding.str_id}
            for finding in findings
        ]
    except HTTPException:
        raise
    except Exception as e:
        # The error text can name the backend's internal URL, so it stays in the log.
        logger.error(f"Error retrieving findings for task {task_id}: {str(e)}")
        raise HTTPException(status_code=500, detail="Error retrieving findings") from e


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",  # noqa: S104  the local runner serves Docker and the LAN
        port=8004,
        reload=True,
        reload_dirs=["app"],
    )
