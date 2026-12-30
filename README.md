# Temporal project

A web application that turns a task described in conversation into requirements, an API design and verified code published to GitHub. A user picks a repository and branch, describes a task (a new service, an API change, a bugfix or a documentation change) and answers an LLM interviewer's questions. The application then records the requirements, designs the API where the task needs one, has separate coding agents write the service and its contract tests, verifies them against each other and pushes the result to a new branch of the repository. It also offers a free-form chat with the LLM and a list of workflow executions.

## Technology stack

- **Backend:** Python 3.12, FastAPI, in `backend/`.
- **Workflows:** Temporal, with several workers (main, codegen, implementation and test generation).
- **Storage:** PostgreSQL for application data and Temporal persistence; uploaded originals on disk; S3-compatible storage for the provider conversations (Claude sessions, OpenAI and Pi messages with their tool calls) that conversations resume across turns.
- **Frontend:** React and TypeScript, built with Vite, in `frontend/`.
- **LLM access:** a LangGraph agent over a configured provider (for example an OpenAI-compatible endpoint or Google Gemini) and the Pi adapter; optional Langfuse tracing.
- **Coding agents:** run in isolated Docker containers.
- **Repository integration:** a shared GitHub App connection.
- **Deployment:** Docker Compose, including a Coolify deployment.

## Architecture

The browser talks to the FastAPI backend, which starts and queries Temporal workflows. Temporal workers run the workflows and activities, call the LLM provider, read and write documents in PostgreSQL and on disk, and start isolated Docker containers for the coding agents. Verified work is pushed to GitHub through the GitHub App.

```mermaid
flowchart LR
    user["User"] --> ui["React frontend"]
    ui -->|"HTTP"| api["FastAPI backend"]
    api -->|"Start, query, update"| temporal["Temporal server"]
    api <--> pg[("PostgreSQL")]
    temporal <-->|"Tasks and results"| workers["Temporal workers"]
    workers <--> pg
    workers <-->|"Chat and tool calling"| llm["LLM provider"]
    workers -->|"Build and run"| agents["Isolated coding agents (Docker)"]
    workers -->|"Checkout and push"| github["GitHub"]
```

See the [project interaction schema](docs/interaction-schema.md) for the detailed diagram.

## Quick start

### Locally

Start Temporal and PostgreSQL from the project root:

```sh
docker compose -f backend/docker-compose.yml up
```

Then install the backend dependencies and start a worker, the API and the frontend, as described in [frontend/README.md](frontend/README.md#start-locally). Set `AUTH_JWT_SECRET` (at least 32 characters) in `backend/.env` before signing in, and create the first account on the sign-in page.

Sign-in sessions are kept on the server and renewed with rotating refresh tokens. Their settings, in `backend/.env` (see `backend/.env.example`):

| Setting | Default | Meaning |
| --- | --- | --- |
| `AUTH_ACCESS_TOKEN_TTL_MINUTES` | 15 minutes | Lifetime of an access token; replaces `AUTH_TOKEN_TTL_HOURS`, which is no longer read. |
| `AUTH_SESSION_IDLE_DAYS` | 7 days | A session without activity for this long can no longer be refreshed. |
| `AUTH_SESSION_MAX_DAYS` | 30 days | A session can no longer be refreshed this long after its sign-in. |
| `AUTH_REFRESH_ATTEMPTS_PER_MINUTE` | 30 per minute | `POST /auth/refresh` attempts per client address, separate from the sign-in limit. |

Tokens issued before sessions were tracked are rejected, so every user signs in once again after upgrading.

### Roles and permissions

The first account is an administrator. Administrators have every permission and manage
the other accounts on the Users page: they register accounts, promote or demote users to
and from administrator, and grant or revoke individual permissions. The last
administrator cannot be demoted, so an instance always keeps one. A non-administrator
has only the permissions granted to them; each is enforced by the backend on the
request, not just hidden in the interface. The permissions are:

| Permission | Allows |
| --- | --- |
| `flows.delete` | Removing a task flow |
| `settings.change` | Changing the workflow and agent settings |
| `settings.change_endpoint` | Changing the OpenAI endpoint |
| `settings.change_build_cache` | Changing the build-cache registry |
| `onboarding.start` | Starting an onboarding |
| `requirements.start` | Starting a requirements session |
| `github.configure` | Configuring the GitHub connection |
| `skills.manage` | Managing the global skills |
| `surfaces.decide` | Approving or rejecting surface runner code |

The same changes can be made from the host with `python -m app.auth.users promote`,
`demote`, `grant` and `revoke` (see `python -m app.auth.users --help`).

Each task flow's requirements are kept in PostgreSQL (the requirements store): a baseline per repository and branch, synced from the branch's `contracts/requirements.json` when a requirements or onboarding flow starts, and the flow's own changes on top of it. Its setting, in `backend/.env`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `REQUIREMENTS_RETENTION_DAYS` | 30 days | How long a task flow's own requirements are kept after the flow completed or was cancelled; branch baselines are kept. |

### Skills and AGENTS.md

Agents of every stage (and chats that work in a chosen repository) can use skills in the [Agent Skills](https://agentskills.io) format: a folder holding a `SKILL.md` whose YAML frontmatter gives the skill's `name` and `description`, plus optional files.

- **Local skills:** each folder `.agents/skills/<name>/` at the root of the session's repository that holds a valid `SKILL.md` is offered to the agents of every stage working on that repository, and to no other repository. Folders without a `SKILL.md`, or whose frontmatter lacks a name or description, are skipped.
- **Global skills:** the administrator uploads them on the Settings page (Global skills) as a `.zip` of the skill folder or a single `SKILL.md`, at most 5 MB, and selects the stages (workflow types) they apply to; every user's agents get them in those stages. The administrator can change a skill's stages, replace it with a new upload and delete it; other users see the list read-only. They are kept in the document storage (`DOCUMENT_STORAGE_DIR/skills` and PostgreSQL). A local skill takes the place of a global one with the same name.
- **Skill tools:** skills are not put into the agent's context up front. Agents get `list_skills` (names and descriptions), `read_skill` (a skill's `SKILL.md` and the list of its files) and `read_skill_file` (a named text file of the skill, cut at 64 KB); their system message says when to use them. Skill files are only ever returned as text: the platform never runs a skill's scripts or programs. Claude's and Pi's own skill and context-file loading stays disabled.
- **AGENTS.md:** the repository's root `AGENTS.md` (never one in a subfolder) is put into the system message of the agents of every stage. The AGENTS.md size limit on the Settings page (`agent.agents_md_chars` of `GET`/`PUT /settings`, default 32000 characters, 0 for no limit) cuts a longer file, followed by a notice that it was truncated.

### On Coolify

Deploy `docker-compose.coolify.yml`, configure the provider keys (`OPENAI_API_KEY` or `ANTHROPIC_API_KEY`), `AUTH_JWT_SECRET` and the S3 storage (`S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` and `S3_ENDPOINT_URL`, your storage's address, empty to reach AWS S3 itself) in Coolify, and create the first account before exposing the deployment. For ChatGPT OAuth models see [Pi OAuth in Coolify](docs/pi-oauth.md). Agent containers cannot reach private addresses; if the OpenAI-compatible endpoint in Settings is on one (such as `http://192.168.1.191:1234/v1`), set `SANDBOX_ALLOWED_PRIVATE` to its `address:port` (comma-separated for several) and redeploy the `sandbox` service. Onboarding agents build and run their Dockerfile with a Docker daemon of their own (`AGENT_DOCKER_DAEMON`, on by default there). To keep the build cache between runs, save a registry under **Build cache registry** in Settings: its address, and a username and password that can push and pull under `build-cache/`. The worker's own builds write each repository's cache there; agents only read it, through a proxy that logs in for them, so they never get the password. A registry on a private address needs `SANDBOX_ALLOWED_PRIVATE` too, and one without TLS (`http://` in Settings) needs its `host:port` in `SANDBOX_INSECURE_REGISTRIES`; redeploy the `sandbox` service after either.

## Documentation

- [docs/architecture-stage.md](docs/architecture-stage.md): the architecture stage between requirements and API design.
- [docs/asyncio.md](docs/asyncio.md): async execution.
- [docs/github-connector.md](docs/github-connector.md): the GitHub connector.
- [docs/interaction-schema.md](docs/interaction-schema.md): project interaction schema.
- [docs/langfuse-tracing.md](docs/langfuse-tracing.md): Langfuse tracing.
- [docs/pi-oauth.md](docs/pi-oauth.md): Pi OAuth in Coolify.
- [docs/service-implementation.md](docs/service-implementation.md): service implementation, tests and verification workers.
- [docs/task-flows.md](docs/task-flows.md): the top-level task flow of every task and its stages.
- [frontend/README.md](frontend/README.md): the web client, sign-in, model settings and local start.
- [backend/app/languages/java/test_suite/README.md](backend/app/languages/java/test_suite/README.md): Java service contract tests.
- [backend/app/languages/python/test_suite/README.md](backend/app/languages/python/test_suite/README.md): Python service contract tests.
