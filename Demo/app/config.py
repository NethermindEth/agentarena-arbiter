from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # An empty variable, as `KEY=` or a compose `${KEY}` with KEY unset, counts as unset, so the
    # field keeps its default instead of failing validation on "". A `.env` key with no field, such
    # as one left from a removed setting, is ignored as an unknown environment variable would be.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_ignore_empty=True, extra="ignore"
    )

    # LiteLLM proxy serving both models below
    litellm_server_url: str = Field(..., description="LiteLLM server base URL (http/https)")
    litellm_api_key: str = Field(..., description="LiteLLM API key, sent as X-LiteLLM-API-Key")
    litellm_timeout_seconds: float = Field(
        # Just above LiteLLM's default request_timeout (6000 s), so an unconfigured proxy still
        # times out first; lower both together to shorten the wait.
        6060.0,
        gt=0,
        description=(
            "Seconds to wait for one model reply; set it slightly above the LiteLLM server's"
            " request_timeout, so the proxy times out, and cancels the upstream call, first"
        ),
    )
    litellm_max_retries: int = Field(
        3, ge=0, description="Retries after a timeout, connection error, 429 or 5xx from LiteLLM"
    )

    # Configuration for evaluation
    evaluation_model: str = Field(
        "anthropic/claude-opus-5-5", description="Evaluation model key in the LiteLLM server"
    )
    evaluation_max_tokens: int = Field(60000, description="Evaluation model max tokens")
    evaluation_temperature: float | None = Field(
        None,
        description="Optional evaluation model temperature; leave unset for thinking models (claude-opus-4*, claude-opus-5*)",
    )

    # Configuration for deduplication
    deduplication_model: str = Field(
        "gemini/gemini-4-neon", description="Deduplication model key in the LiteLLM server"
    )
    deduplication_max_tokens: int = Field(
        65536, description="Deduplication model max output tokens"
    )
    deduplication_thinking_level: str | None = Field(
        None,
        description="Optional deduplication model thinking level (low/medium/high); only used for thinking models (gemini-3*, gemini-4*)",
    )
    deduplication_temperature: float | None = Field(
        None,
        description="Optional deduplication model temperature; ignored for thinking models (gemini-3*, gemini-4*)",
    )

    debug: bool = Field(False, description="Debug mode flag")
    log_level: str = Field("INFO", description="Logging level")

    backend_api_key: str = Field(..., description="Backend API key")
    backend_findings_endpoint: str = Field(..., description="Backend findings endpoint URL")
    backend_task_repository_endpoint: str = Field(
        ..., description="Backend task repository endpoint URL"
    )
    backend_tasks_endpoint: str = Field(
        ...,
        description=(
            "Backend task endpoint base URL (/api/arbiter/tasks); the judging queue's routes and"
            " the task id are appended"
        ),
    )
    # The backend allows one address 900 claims an hour; an hour's cap keeps a typo from
    # leaving the arbiter idle for good.
    claim_poll_seconds: float = Field(
        60.0,
        ge=5,
        le=3600,
        description="Seconds between asking the backend for a competition to judge",
    )
    # Long enough for a large competition, while a hung model call frees the arbiter the same day;
    # the upper bound keeps a typo, or `inf`, from turning the limit off.
    judging_timeout_seconds: float = Field(
        10800.0,
        gt=0,
        le=86400,
        description=(
            "Seconds a judging run may take before it is cancelled and reported as failed, so the"
            " backend offers the task again after its wait"
        ),
    )

    # The backend's own ARCHIVE_MAX_BYTES default; an archive the backend serves must fit.
    archive_max_bytes: int = Field(
        209715200,
        gt=0,
        description=(
            "Largest repository archive, in bytes, the arbiter downloads; keep it at or above the"
            " backend's ARCHIVE_MAX_BYTES"
        ),
    )


# Load environment variables
load_dotenv(override=True)

# Create a global settings instance
config = Settings()  # pyright: ignore[reportCallIssue]  the fields come from the environment
