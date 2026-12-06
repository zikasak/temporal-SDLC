"""The container images the sandbox worker pulls ahead of use, by digest, so that no
delivery waits for a large pull and a registry outage does not fail a run
(plans/browser-route.md, section 3.8). No other module may import anything here but
these constants: the languages generate their Dockerfiles' base images from them.

Upgrading one is a deliberate change of its reference here and of whatever must agree
with it (the browser suite's `@playwright/test` version, checked by a backend test). The
next worker start pulls the new image; the old one stays until a person removes it, so a
delivery still running on it is not broken mid-run. Any cleanup of the sandbox's Docker
daemon must spare every image of PREPULLED_IMAGES."""

# Playwright's runner image, whose bundled Chromium and fonts are the ones
# `@playwright/test` 1.65.2 expects: the base of the browser tests' runner and of the
# page contract's conformance check. The digest is the multi-arch index's.
PLAYWRIGHT_VERSION = '1.65.2'
PLAYWRIGHT_IMAGE = (
    f'mcr.microsoft.com/playwright:v{PLAYWRIGHT_VERSION}-noble'
    '@sha256:d25b33f3d4d72b7cdc149823ebe8ced8df5d9cd2ceb543cfc92e1bfac071d2e5')

# The Docker daemon an agent gets of its own (docker_agents.DockerDaemon); its Docker CLI
# in the agent image (app/agent_workflows/Dockerfile) is the same version. Pulled at its
# first use only: only workers with AGENT_DOCKER_DAEMON run it.
DOCKER_DAEMON_IMAGE = (
    'docker:29.10.1-dind'
    '@sha256:788c403e819858c41171119a6fa32ac79431d3ea5b50596a9712a5a7db5a1679')

PREPULLED_IMAGES: tuple[str, ...] = (PLAYWRIGHT_IMAGE,)
