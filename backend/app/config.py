"""Environment-driven settings shared by the API and the worker."""

import os
import re
from pathlib import Path

from dotenv import load_dotenv

# Load local development settings before any provider or tracing initialization.
# Deployment environment variables always take precedence.
load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)

APP_DATABASE_URL = os.getenv(
    "APP_DATABASE_URL", "postgresql://temporal:temporal@localhost:5433/temporal"
)
DOCUMENT_STORAGE_DIR = Path(
    os.getenv(
        "DOCUMENT_STORAGE_DIR",
        str(Path(__file__).resolve().parents[1] / "data" / "documents"),
    )
).resolve()

TEMPORAL_ADDRESS = os.getenv("TEMPORAL_ADDRESS", "localhost:7233")
TASK_QUEUE = os.getenv("TEMPORAL_TASK_QUEUE", "my-task-queue")
CODEGEN_TASK_QUEUE = os.getenv("TEMPORAL_CODEGEN_TASK_QUEUE", "codegen")
IMPLEMENTATION_TASK_QUEUE = os.getenv("TEMPORAL_IMPLEMENTATION_TASK_QUEUE", "implementation")
TEST_GENERATION_TASK_QUEUE = os.getenv("TEMPORAL_TEST_GENERATION_TASK_QUEUE", "test-generation")
COMPONENT_TEST_GENERATION_TASK_QUEUE = os.getenv(
    "TEMPORAL_COMPONENT_TEST_GENERATION_TASK_QUEUE", "component-test-generation")
# The author of the repository's own unit tests, on the test side.
UNIT_TEST_GENERATION_TASK_QUEUE = os.getenv(
    "TEMPORAL_UNIT_TEST_GENERATION_TASK_QUEUE", "unit-test-generation")
VERIFICATION_TASK_QUEUE = os.getenv("TEMPORAL_VERIFICATION_TASK_QUEUE", "verification")
DIAGNOSIS_TASK_QUEUE = os.getenv("TEMPORAL_DIAGNOSIS_TASK_QUEUE", "diagnosis")
DOCUMENTATION_TASK_QUEUE = os.getenv("TEMPORAL_DOCUMENTATION_TASK_QUEUE", "documentation")
REVIEW_TASK_QUEUE = os.getenv("TEMPORAL_REVIEW_TASK_QUEUE", "review")
ROUTING_TASK_QUEUE = os.getenv("TEMPORAL_ROUTING_TASK_QUEUE", "routing")
# How many review agents the worker runs at once: the parts of one round are reviewed side
# by side. Each agent container takes up to 4 GB and two CPUs.
REVIEW_CONCURRENCY = max(int(os.getenv("REVIEW_CONCURRENCY", "3") or 3), 1)

GENERATED_CODE_DIR = Path(
    os.getenv(
        "GENERATED_CODE_DIR",
        str(Path(__file__).resolve().parents[1] / "data" / "generated"),
    )
).resolve()
OPENAPI_GENERATOR_CMD = os.getenv(
    "OPENAPI_GENERATOR_CMD",
    "java -jar " + str(
        Path(__file__).resolve().parents[1] / "tools" / "openapi-generator-cli-7.22.0.jar"
    ),
)
CODEGEN_BASE_PACKAGE = os.getenv("CODEGEN_BASE_PACKAGE", "com.example")

# The OpenAI endpoint (base URL, API key and display name) is set on the Settings page
# and stored in app.openai_endpoint; OPENAI_BASE_URL and OPENAI_API_KEY are not read.
# Encrypts the API key saved there (a Fernet key): generate once, keep it stable and store
# it apart from the database; losing it means entering the API key again.
SETTINGS_ENCRYPTION_KEY = os.getenv("SETTINGS_ENCRYPTION_KEY", "")
# Adapter, model and thinking level are stored per workflow in app.workflow_settings.
# Pi configuration directory: host Pi calls run against it, and its auth.json (and
# models.json, when present) is mounted into coding-agent containers. Pi's own
# PI_CODING_AGENT_DIR is honoured when this is unset.
PI_CREDENTIALS_DIR = Path(
    os.getenv("PI_CREDENTIALS_DIR") or os.getenv("PI_CODING_AGENT_DIR") or "~/.pi/agent"
).expanduser()
# A dedicated credential directory mounted at the same path in workers and the
# sandbox daemon can be shared whole, preserving Pi's sibling token-refresh lock.
# Keep false for a developer's Pi home, which can also contain extensions/sessions.
PI_CREDENTIALS_SHARED = os.getenv('PI_CREDENTIALS_SHARED', '').lower() in {'1', 'true', 'yes'}

# S3-compatible storage shared by every worker, such as the provider conversations a
# conversation resumes on its next turn (app.llm.saved_conversations). Only path-style
# addressing is used. Unset: each turn starts anew from the session's messages.
S3_ENDPOINT_URL = os.getenv("S3_ENDPOINT_URL", "").strip() or None
S3_REGION = os.getenv("S3_REGION", "").strip() or "us-east-1"
S3_BUCKET = os.getenv("S3_BUCKET", "").strip()
S3_ACCESS_KEY_ID = os.getenv("S3_ACCESS_KEY_ID", "").strip()
S3_SECRET_ACCESS_KEY = os.getenv("S3_SECRET_ACCESS_KEY", "").strip()

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()


def _flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes"}


# Deterministic checks that skip a review agent's run or emit a finding in its place
# where they are certain (plans/deterministic-checks.md). Each is off until compared with
# the reviews without it.
# A later review round does not review again a file an earlier round judged clean and no
# correction changed since.
REVIEW_SKIP_SETTLED = _flag("REVIEW_SKIP_SETTLED")
# A regression review is answered by the host when an acceptance criterion has no added
# test tagged with it, or a tag names no requirement of the brief.
REVIEW_REQUIREMENT_TAGS = _flag("REVIEW_REQUIREMENT_TAGS")
# A Python seam's diff is checked by the host: changes beyond inserted symbols of its
# modules are findings, and a seam of minimal, unreferenced symbols is not reviewed.
REVIEW_SEAM_CHECKS = _flag("REVIEW_SEAM_CHECKS")
# Secrets scanner and linter results on the changed lines reach the delivery review.
REVIEW_STATIC_CHECKS = _flag("REVIEW_STATIC_CHECKS")

# An onboarding's agent gets a Docker daemon of its own, a privileged Docker-in-Docker
# container beside it, to build and run the Dockerfile it writes before it finishes. Only
# for a worker whose Docker is itself sandboxed (the Sysbox `sandbox` service of
# docker-compose.coolify.yml): on any other daemon, privileged means root on its host.
AGENT_DOCKER_DAEMON = _flag("AGENT_DOCKER_DAEMON")

# Shared GitHub connector: encrypts the saved GitHub App private key. Persist it
# separately from the database.
GITHUB_TOKEN_ENCRYPTION_KEY = os.getenv("GITHUB_TOKEN_ENCRYPTION_KEY", "")
GITHUB_ALLOWED_ORIGINS = frozenset(
    origin.strip() for origin in os.getenv(
        "GITHUB_ALLOWED_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:8000,http://127.0.0.1:8000",
    ).split(",") if origin.strip()
)

# The public address GitHub delivers webhook events to, such as
# https://app.example.com/api/connectors/github/events behind the web client. Without
# it, a connection check derives it from the request and its proxy headers.
GITHUB_WEBHOOK_URL = os.getenv("GITHUB_WEBHOOK_URL", "").strip()
if not re.fullmatch(r"https?://[^\s/?#]+(/[^\s?#]*)?", GITHUB_WEBHOOK_URL):
    # Not an http or https URL: derived from the request instead.
    GITHUB_WEBHOOK_URL = ""


def _check_interval_seconds() -> float:
    """PULL_REQUEST_CHECK_INTERVAL_SECONDS: how often a delivery waiting after its push
    asks GitHub whether its pull request was merged or closed; one hour by default, at
    least one minute and at most one day."""
    try:
        seconds = float(os.getenv("PULL_REQUEST_CHECK_INTERVAL_SECONDS", "3600"))
    except ValueError:
        return 3600.0
    if seconds != seconds:  # NaN
        return 3600.0
    return min(max(seconds, 60.0), 86400.0)


PULL_REQUEST_CHECK_INTERVAL_SECONDS = _check_interval_seconds()


def _provider_lists_max_age_seconds() -> float:
    """PROVIDER_LISTS_MAX_AGE_SECONDS: how old the stored provider model lists may get
    before the Settings tab refreshes them in the background; one hour by default."""
    try:
        seconds = float(os.getenv("PROVIDER_LISTS_MAX_AGE_SECONDS", "3600"))
    except ValueError:
        return 3600.0
    if seconds != seconds or seconds < 0:  # NaN or negative
        return 3600.0
    return seconds


PROVIDER_LISTS_MAX_AGE_SECONDS = _provider_lists_max_age_seconds()

# Signs session tokens: at least 32 random characters, the same for every API replica.
# Changing it signs everyone out.
AUTH_JWT_SECRET = os.getenv("AUTH_JWT_SECRET", "")
# How long an access token lasts; the web app renews it with its refresh token before then.
AUTH_ACCESS_TOKEN_TTL_MINUTES = float(os.getenv("AUTH_ACCESS_TOKEN_TTL_MINUTES", "15"))
# A session without activity for this long can no longer be renewed.
AUTH_SESSION_IDLE_DAYS = float(os.getenv("AUTH_SESSION_IDLE_DAYS", "7"))
# A session can no longer be renewed this long after the sign-in that started it.
AUTH_SESSION_MAX_DAYS = float(os.getenv("AUTH_SESSION_MAX_DAYS", "30"))
# Sign-in attempts allowed per client address per minute, successful or not.
AUTH_LOGIN_ATTEMPTS_PER_MINUTE = int(os.getenv("AUTH_LOGIN_ATTEMPTS_PER_MINUTE", "10"))
# Refresh attempts allowed per client address per minute, successful or not.
AUTH_REFRESH_ATTEMPTS_PER_MINUTE = int(os.getenv("AUTH_REFRESH_ATTEMPTS_PER_MINUTE", "30"))
# Reverse proxies between the client and the API that append to X-Forwarded-For. With 0
# the header is ignored and the connecting address is the client.
AUTH_TRUSTED_PROXY_HOPS = int(os.getenv("AUTH_TRUSTED_PROXY_HOPS", "0"))

# Days a task flow's own requirements are kept in the requirements store after the flow
# completed or was cancelled; the branch baselines they overlaid are kept.
REQUIREMENTS_RETENTION_DAYS = float(os.getenv("REQUIREMENTS_RETENTION_DAYS", "30"))
