# Workflow
## Submission Process

- Agents submit findings to the AgentArena backend, not to the arbiter. The backend stores each one
  as `Status.PENDING`, and the arbiter reads them from the backend once it claims the ended task.

## Judging Queue

The backend decides what is judged and when; the arbiter keeps no schedule of its own.

- At startup the arbiter asks `POST {BACKEND_TASKS_ENDPOINT}/claim` for a competition to judge,
  naming itself by its host name. The backend answers 204 when nothing is due, or hands one ended
  task to this arbiter alone with a claim id and a five-minute lease. After a pass that claimed a
  task, whatever became of its run, the arbiter claims again at once, so a backlog drains one run
  after another; after a pass that found nothing due, or whose claim call failed, it asks again
  `CLAIM_POLL_SECONDS` later.
- The arbiter judges one claimed task at a time. While it judges, it renews the lease every minute
  at `POST /{task_id}/renew`. A renewal answered 409 means the claim is lost: the run is cancelled
  and nothing is reported. Any other failed renewal, a 404 or no answer included, does not stop
  the run, since the write-back checks the claim.
- A run still going `JUDGING_TIMEOUT_SECONDS` after it started (3 hours by default) is cancelled
  and reported at `POST /{task_id}/fail` as `Judging ran past its limit of 10800 s`, so one hung
  model call cannot hold the claim, and the arbiter, for good; the backend's wait and retry take
  over as for any failed run.
- The verdicts go back in one write to `BACKEND_FINDINGS_ENDPOINT` with the claim id. The backend
  stores them only while that id holds the task; a 409 means the claim no longer holds it (another
  arbiter took it over, or it left approval), so the run ends without a report. A write that gets
  no answer or a 5xx is sent again, since it may have committed and the backend answers a resend
  under the same claim as it answered the first. The waits between sends grow from 5 seconds to a
  minute and add up to about nine minutes, so a finished run outlasts a backend restart; the lease
  is renewed meanwhile, and `JUDGING_TIMEOUT_SECONDS` still bounds the run, resends included.
- A run that ends without verdicts is reported at `POST /{task_id}/fail` with a short reason, such
  as `Judging failed (RuntimeError)` or `Backend answered 500 to the write-back`; so is a claim
  whose task the arbiter cannot read. A repository archive past `ARCHIVE_MAX_BYTES` is reported as
  `The task's repository archive is too large`; selected files whose declared sizes together pass
  16 MiB as `The task's selected files are too large`; and an archive that is not a ZIP, whose
  central directory cannot be loaded (an entry, selected or not, whose name is flagged as UTF-8 but
  is not, or which needs a newer ZIP version), or whose selected member is neither stored nor
  deflated or cannot be opened or inflated (encrypted, a header offset before the archive's start, a
  corrupt stream, data that ends before its declared compressed size), as `The task's repository
  archive could not be read`. None of these is downloaded again within the run. The selected docs
  have their own 16 MiB budget: they are read in the order selected while each fits in what is left
  of it, and a doc that does not fit is left out with a warning rather than failing the run. Only
  stored and deflated members are read, each inflated no further than the size its entry declares,
  so those sizes bound what a run decompresses; a member compressed otherwise (bzip2, LZMA,
  Zstandard) is refused unopened, as `_read_member` in `app/repository_archive.py` explains. An
  archive whose end records declare a central directory larger than 16 MiB is refused before the
  directory is loaded, since zipfile holds about 600 bytes of memory per member it lists, and is
  reported as `The task's repository archive is too large`. The arbiter reads the selected files and
  docs from the archive in memory and writes none of it to disk. The backend keeps the last reason
  on the task, and quotes it in the email it sends the team when the third attempt ends without
  verdicts; no page shows it, and it names no address. The backend offers the task again after its
  wait (5 minutes, then 15) and stops after three attempts; a shutdown mid-run is reported the same
  way and counts as one.
- Each claim, lost claim and run's end is logged at INFO with the task id; an empty poll is logged
  at DEBUG.

## Self-Deduplication Process

- The system identifies duplicates within the same agent's submissions
- Similarity is determined by comparing title and description
- Similarity threshold is configurable via `SIMILARITY_THRESHOLD` environment variable (default: 0.8)
- Duplicates are marked as `Status.ALREADY_REPORTED` with explanatory evaluation comments

## Cross-Agent Comparison

- Non-duplicate findings are compared against findings with `Status.UNIQUE_VALID` or `Status.SIMILAR_VALID` from other agents
- Similar findings are marked as `Status.SIMILAR_VALID` and inherit attributes from the original finding
- All similar findings inherit the same **category**, **category_id**, and **evaluated_severity**
- When a finding is marked as similar, any related `UNIQUE_VALID` finding is recategorized as `SIMILAR_VALID`
- Findings with the same **category_id** are aggregated for reporting and analysis

## Final Evaluation

- Remaining `PENDING` findings undergo evaluation using the Claude AI model
- The evaluation assesses:
    - Validity: determines if the finding is a genuine smart contract vulnerability
    - Category: assigns a standard smart contract vulnerability category
    - Severity: evaluates severity as `High`, `Medium`, `Low`, or `Info`
- Results are applied as follows:
    - Valid findings → `Status.UNIQUE_VALID` with assigned category, category_id, and evaluated_severity
    - Invalid findings → `Status.DISPUTED` with category, category_id, and evaluated_severity set to `None`
- Each unique category receives a distinct **category_id** for tracking similar issues

## Setup and Installation

### Prerequisites
- [uv](https://docs.astral.sh/uv/), which installs the pinned Python 3.14 itself
- A LiteLLM server serving the Claude and Gemini models, and an API key for it

### Environment Setup
1. Create a `.env` file based on `.env.example`
2. Set `LITELLM_SERVER_URL` and `LITELLM_API_KEY` in the `.env` file
3. Set the `BACKEND_*` values to the AgentArena backend the arbiter judges for
4. Set desired similarity threshold (default: 0.8)

### Installation

#### Local Setup
```bash
# Navigate to Demo directory and install the locked dependencies into Demo/.venv
cd Demo
uv sync

# Start Application
uv run python -m app.main
```

Dependencies are declared in `pyproject.toml` and locked in `uv.lock`; after
changing a dependency, run `uv lock` and commit both files. The test tools, Ruff
and Pyright are in the `dev` group, which `uv sync` installs as well.

## Development checks

Ruff and Pyright run in CI (`.github/workflows/ci-tests.yaml`, jobs `lint` and
`typecheck`) with the versions locked in `uv.lock`; `pyproject.toml` holds their
settings. Run them locally the same way:

```bash
uv run ruff check .          # lint; add --fix to apply the safe fixes
uv run ruff format .         # format at 100 columns
uv run pyright               # type check (downloads Node on first run if absent)
```

`.pre-commit-config.yaml` at the repository root runs the same three on commit;
its header has the one-time setup.

## Running Tests

### 🚀 Running Tests

```bash
# Run all tests (uv sync already installed the test tools)
uv run pytest

# Run with coverage report
uv run pytest --cov=app --cov-report=term-missing
```

Settings are read at import time, so the required variables must be set;
placeholders do, since the LLM and backend calls are mocked.
`.github/workflows/ci-tests.yaml` lists them.

`tests/live/` makes real calls through the LiteLLM server and is the check to run after
changing a model, the LiteLLM server or a result schema. It runs whenever the environment (or
`.env`) holds real values for `LITELLM_SERVER_URL`, `LITELLM_API_KEY`, `EVALUATION_MODEL` and
`DEDUPLICATION_MODEL`, and is skipped with the reason otherwise: a variable unset, a placeholder
URL such as CI's `http://litellm.test`, or a model key that is not `<provider>/<model>`. The
optional `EVALUATION_MAX_TOKENS`, `EVALUATION_TEMPERATURE`, `DEDUPLICATION_MAX_TOKENS`,
`DEDUPLICATION_THINKING_LEVEL` and `DEDUPLICATION_TEMPERATURE` apply when set, and an invalid
value also skips the tests. Since the settings load `.env`, a filled-in `.env` makes a plain
`uv run pytest` spend tokens; add `-m "not external"` to leave the live tests out.

```bash
uv run pytest tests/live -v
```

Each stage is checked with the configured model, the default one and a list of others
(`tests/live/live_settings.py`): `claude-opus-4-8`, `claude-opus-5`, `claude-opus-5-5` and
`claude-sonnet-5-5` for evaluation, `gemini-3.8-flash` and `gemini-4-neon` for deduplication, each
with both structured-output methods. A listed model the server does not serve at `/models` is
skipped; the configured models are never skipped. `LITELLM_LIVE_EVALUATION_MODELS` and
`LITELLM_LIVE_DEDUPLICATION_MODELS` (comma-separated LiteLLM keys) replace the lists.

### 🧪 Writing Tests

#### Unit Tests
Test individual components in isolation with mocks:

```python
@pytest.mark.asyncio
async def test_process_findings_no_duplicates(deduplicator, sample_findings):
    with patch("app.core.deduplication.find_duplicates_structured") as mock:
        mock.return_value = []
        result = await deduplicator.process_findings("task", sample_findings, cache)
        assert result["summary"]["duplicates_found"] == 0
```

#### Integration Tests  
Test components working together:

```python
def test_get_task_findings_success(client):
    response = client.get("/tasks/task-1/findings", headers={"X-API-Key": "test-key"})
    assert response.status_code == 200
```

### 🐛 Debugging Tests

```bash
# Run specific test
uv run pytest tests/unit/test_models.py::TestFindingDB::test_creation

# Stop on first failure  
uv run pytest -x

# Drop to debugger on failure
uv run pytest --pdb

# Show full traceback
uv run pytest --tb=long
```

#### Docker Setup
```bash
# Build and start the services
docker-compose build
docker-compose up -d

# Check service status
docker-compose ps

# View logs
docker-compose logs -f
```

The API will be available at http://localhost:8004.

### Stopping Docker Services
```bash
docker-compose down
```

## API Usage

### Retrieve Findings
```bash
curl http://localhost:8004/tasks/test-task-1/findings | python -m json.tool
```

## Data Models

### Finding
```python
class Finding(BaseModel):
    title: str
    description: str
    severity: Severity  # Enum: HIGH, MEDIUM, LOW, or INFO
    file_paths: List[str]
```

### Finding in Database
```python
class FindingDB(Finding):
    agent_id: str
    status: Status  # Enum: PENDING, ALREADY_REPORTED, SIMILAR_VALID, BEST_VALID, UNIQUE_VALID, or DISPUTED
    category: Optional[str]  # None for disputed findings
    category_id: Optional[str]  # None for disputed findings
    evaluated_severity: Optional[Severity]  # Enum: HIGH, MEDIUM, LOW, or INFO
    evaluation_comment: Optional[str]
    created_at: datetime
    updated_at: datetime
```

### Task languages
The backend's task payload carries `selectedProfiles`, the language profiles the task's code is
written in, in the task's order; the arbiter ignores any other field of a profile, such as its
`color`.
```python
class LanguageDefinition(BaseModel):
    slug: str  # also the code fence tag when the task has a single language
    name: str  # the name the prompts use, e.g. "Rust"
    source_patterns: list[str] = []  # e.g. ["**/*.rs"]
    excluded_patterns: list[str] = []  # e.g. ["**/tests/**"], checked after source_patterns
```
The patterns are globs over a file's whole path, matched as the backend matches them
(`PurePosixPath.full_match`, case ignored); `**` matches any number of folders, none included. A
finding's path is matched without a trailing line reference (`:42`, `#L10-L20`) or a leading `./`
or `/`.

A profile that fails validation is dropped with a warning, so it costs only that language rather
than the claim that carries the task. A task whose `selectedProfiles` is missing, null or empty,
such as one from a backend older than the profiles, is treated as Solidity and logged as a warning.
A null pattern list reads as an empty one.
The deduplication and evaluation prompts state the languages of the files the findings refer to in
a `Language: ...` line (all of the task's languages when no file matches any).

## Configuration
The application requires the following environment variables:

- `LITELLM_SERVER_URL`: Base URL (`http://...` or `https://...`) of the LiteLLM server that serves both models through its OpenAI-compatible API
- `LITELLM_API_KEY`: LiteLLM API key, sent in the `X-LiteLLM-API-Key` header
- `LITELLM_TIMEOUT_SECONDS`: Seconds to wait for one model reply (default: 6060, just above LiteLLM's default `request_timeout` of 6000 seconds). Replies are not streamed, so this bounds the whole reply; size it for the longest evaluation batch (up to `EVALUATION_MAX_TOKENS` of output). Keep it slightly above the LiteLLM server's own `request_timeout` (per model or global): to shorten the wait, lower the server's value first and this one with it. That way the proxy times out first, ends its upstream call and returns an error, and the client's retry starts a fresh call. With the client timeout below the server's, the client disconnects and retries while the proxy may still be generating the first reply, unless the deployment cancels upstream calls on client disconnect, so the same long generation can be billed twice. Connecting to the server times out after 10 seconds.
- `LITELLM_MAX_RETRIES`: Retries after a timeout, connection error, 429 or 5xx from LiteLLM (default: 3). Each retry repeats the whole call, so a run can wait up to (retries + 1) × `LITELLM_TIMEOUT_SECONDS` per call.
- `EVALUATION_MODEL`: LiteLLM model key used for evaluation (Claude) (default: `anthropic/claude-opus-5-5`)
- `EVALUATION_MAX_TOKENS`: Maximum tokens for Claude AI model (default: 60000)
- `EVALUATION_TEMPERATURE`: Optional temperature for Claude (0.0-1.0). Unset by default. Ignored with a warning for extended-thinking models (`claude-opus-4*` and `claude-opus-5*`, e.g. `claude-opus-4-8`, `claude-opus-5-5`).
- `DEDUPLICATION_MODEL`: LiteLLM model key used for deduplication (Gemini) (default: `gemini/gemini-4-neon`)
- `DEDUPLICATION_MAX_TOKENS`: Maximum output tokens for Gemini AI model (default: 65536)
- `DEDUPLICATION_THINKING_LEVEL`: Optional thinking level (`low`/`medium`/`high`), sent to LiteLLM as the reasoning effort. Used only for thinking models (`gemini-3*` and `gemini-4*`); ignored with a warning for other Gemini models.
- `DEDUPLICATION_TEMPERATURE`: Optional temperature for Gemini (0.0-2.0). Unset by default. Used only for non-thinking Gemini models; ignored with a warning for thinking models (`gemini-3*` and `gemini-4*`).
- `DEBUG`: Enable debug mode (default: true)
- `LOG_LEVEL`: Set logging level (default: INFO)
- `BACKEND_API_KEY`: API key for AgentArena backend
- `BACKEND_FINDINGS_ENDPOINT`: The backend's `/api/insert-findings` endpoint. A run's only write: once deduplication and evaluation have decided every finding in memory, the arbiter posts all of the task's findings with their verdicts and the claim id in one request, so a run that fails earlier leaves the backend unchanged and the next attempt judges all the findings again
- `BACKEND_TASK_REPOSITORY_ENDPOINT`: Endpoint for retrieving task repositories from AgentArena backend
- `BACKEND_TASKS_ENDPOINT`: The backend's `/api/arbiter/tasks` endpoint, called with `X-API-Key: BACKEND_API_KEY`. The arbiter claims a task at `POST /claim`, renews and reports its claim at `POST /{task_id}/renew` and `POST /{task_id}/fail` (see Judging Queue), and reads a task's findings at `GET /{task_id}/findings` (query filters `agent_id`, `since_timestamp`); the arbiter has no database of its own.
- `CLAIM_POLL_SECONDS`: Seconds between asking the backend for a competition to judge while nothing is due (default: 60, from 5 to 3600); after a judged task the arbiter claims again at once. The backend allows 900 claims an hour, counted per caller address, so every arbiter behind one address shares that limit: two arbiters polling at the 5-second floor would exceed it.
- `JUDGING_TIMEOUT_SECONDS`: Seconds a judging run may take before it is cancelled and reported as failed (default: 10800, three hours; above 0 and at most 86400, a day). The longest run measured on staging took 53 minutes. The backend then offers the task again after its wait, as for any failed run (see Judging Queue).
- `ARCHIVE_MAX_BYTES`: Largest repository archive, in bytes, the arbiter downloads (default: 209715200, 200 MiB, the backend's own `ARCHIVE_MAX_BYTES` default; must be above 0). Keep it at or above the backend's `ARCHIVE_MAX_BYTES`, or a task whose archive the backend serves fails as too large. A download is refused as soon as its `Content-Length`, or the bytes received, pass it.

## API Endpoints

- `GET /tasks/{task_id}/findings`: Retrieve all findings for a specific task
