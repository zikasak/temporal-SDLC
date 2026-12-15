FROM maven:3.9.16-eclipse-temurin-25 AS java
FROM node:24-slim AS node
# The Rust toolchain of the agents that write Cargo projects (languages/rust).
FROM rust:1-slim AS rust
# The Docker CLI and its buildx plugin, the version of app.images.DOCKER_DAEMON_IMAGE, for
# an agent given a Docker daemon of its own (docker_agents.DockerDaemon) by DOCKER_HOST.
FROM docker:29.10.1-cli@sha256:4e60c31615e83523afbb59773b25d055c0da9edcd5f80a4c6a6eebad49de1a25 AS docker
FROM python:3.12-slim
# Git: repositories' own tests and checks scripts may call it, and so may the agents.
RUN apt-get update && apt-get install -y --no-install-recommends git gcc libc6-dev pkg-config libssl-dev \
    && rm -rf /var/lib/apt/lists/*
COPY --from=java /opt/java/openjdk /opt/java/openjdk
COPY --from=java /usr/share/maven /usr/share/maven
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx
COPY --from=rust /usr/local/cargo /usr/local/cargo
COPY --from=rust /usr/local/rustup /usr/local/rustup
ENV JAVA_HOME=/opt/java/openjdk
# The toolchain is shared and read-only; cargo's registry and build cache live in the agent's
# own home, which is writable.
ENV RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/home/agent/.cargo
ENV PATH="/opt/java/openjdk/bin:/usr/share/maven/bin:/usr/local/cargo/bin:${PATH}"
# Node and the Pi CLI serve the pi and openai adapters; Pi's credentials are mounted at
# run time. The Langfuse plugin traces its sessions (app/llm/pi.py).
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && npm install --global @earendil-works/pi-coding-agent@1.6.0 \
        @langfuse/pi-observability-plugin@0.1.2 && npm cache clean --force
ENV PI_LANGFUSE_PLUGIN=/usr/local/lib/node_modules/@langfuse/pi-observability-plugin
# Package managers of repositories' CI, for their checks scripts and the agents: pnpm, which
# switches to the version a package.json pins in `packageManager`, and corepack, bundled
# with Node, for the other managers it provides (its shims need `corepack enable
# --install-directory` to a writable directory, since the agent is not root).
RUN ln -s ../lib/node_modules/corepack/dist/corepack.js /usr/local/bin/corepack \
    && npm install --global pnpm@12.26.0 && npm cache clean --force \
    && corepack --version && pnpm --version
ENV COREPACK_ENABLE_DOWNLOAD_PROMPT=0
RUN pip install --no-cache-dir langchain==1.4.2 langfuse==4.16.0
# The Claude Agent SDK bundles the Claude Code CLI that serves the Claude adapter; its
# credentials arrive as environment variables at run time. Its MCP package serves the
# flow's tools to Pi as well.
RUN pip install --no-cache-dir claude-agent-sdk==0.2.186
# Static tools the host runs over a delivery before its review, without a network
# (app/languages/static_checks.py): a secrets scanner, Python's linter and, for
# TypeScript parts, ESLint with its pinned configuration.
RUN arch="$(uname -m | sed 's/x86_64/x64/; s/aarch64/arm64/')" \
    && python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], '/tmp/gitleaks.tgz')" \
        "https://github.com/gitleaks/gitleaks/releases/download/v8.21.2/gitleaks_8.21.2_linux_${arch}.tar.gz" \
    && tar -xzf /tmp/gitleaks.tgz -C /usr/local/bin gitleaks && rm /tmp/gitleaks.tgz \
    && gitleaks version
RUN pip install --no-cache-dir ruff==0.8.4
COPY app/languages/typescript/static_check/package.json app/languages/typescript/static_check/package-lock.json app/languages/typescript/static_check/eslint.config.mjs app/languages/typescript/static_check/no-duplicate-sibling-keys.mjs /opt/eslint/
RUN cd /opt/eslint && npm ci --no-audit --no-fund && npm cache clean --force
ARG AGENT_ROLE
ARG WORKSPACE_NAME
COPY app/__init__.py app/asyncio_utils.py app/tracing.py /opt/app/
COPY app/agent_workflows/__init__.py app/agent_workflows/runtime.py /opt/app/agent_workflows/
COPY app/llm/__init__.py app/llm/factory.py app/llm/native.py app/llm/native_sessions.py app/llm/saved_conversations.py app/llm/claude.py app/llm/mcp.py app/llm/claude_trace_hook.py app/llm/pi.py app/llm/pi_extension.ts app/llm/pi_trace.py app/llm/questions.py app/llm/limits.py /opt/app/llm/
COPY app/llm/plugins/ /opt/app/llm/plugins/
COPY app/settings/__init__.py app/settings/models.py /opt/app/settings/
COPY app/skills/__init__.py app/skills/files.py /opt/app/skills/
# The routing agent builds its prompt from the surface registry (a standalone module).
COPY app/surfaces/__init__.py app/surfaces/registry.py /opt/app/surfaces/
COPY app/${AGENT_ROLE}/agent.py /opt/agent.py
# The read-only proxy to a build cache, run from this image beside an agent with a Docker
# daemon of its own (docker_agents.DockerDaemon).
COPY app/agent_workflows/registry_proxy.py /opt/registry_proxy.py
RUN useradd --create-home --uid 10001 agent && mkdir -p /workspace/${WORKSPACE_NAME} && chown -R agent:agent /workspace
USER agent
# Mount points for Pi credentials must exist and belong to the agent.
RUN mkdir -p /home/agent/.pi/agent
WORKDIR /workspace/${WORKSPACE_NAME}
ENTRYPOINT ["python", "/opt/agent.py"]
