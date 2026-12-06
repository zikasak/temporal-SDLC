"""Docker subprocess diagnostics at the real process boundary (no daemon required)."""
import asyncio
import json
import logging
import os
import sys

import pytest

from app import docker_agents


@pytest.mark.parametrize('outcome', ['success', 'failure', 'timeout', 'cancel'])
async def test_docker_preserves_redacted_bounded_diagnostics_and_reaps_process(
    tmp_path, monkeypatch, caplog, outcome,
):
    executable = tmp_path / 'docker'
    ready = tmp_path / 'ready'
    executable.write_text(
        f'#!{sys.executable}\n'
        'import os, pathlib, sys, time\n'
        'print("old output" * 2000, flush=True)\n'
        'print(os.environ["OPENAI_API_KEY"], flush=True)\n'
        'print(os.environ["PRIVATE_TOKEN"], file=sys.stderr, flush=True)\n'
        'print("compiler or Docker diagnostics", file=sys.stderr, flush=True)\n'
        # Written whole, then renamed: the test polls for it and must never read it empty.
        f'pathlib.Path({str(ready) + ".tmp"!r}).write_text(str(os.getpid()))\n'
        f'os.replace({str(ready) + ".tmp"!r}, {str(ready)!r})\n'
        'if os.environ["OUTCOME"] in {"timeout", "cancel"}: time.sleep(10)\n'
        'sys.exit(1 if os.environ["OUTCOME"] == "failure" else 0)\n'
    )
    executable.chmod(0o755)
    env = {**os.environ, 'PATH': str(tmp_path) + os.pathsep + os.environ['PATH'],
           'OPENAI_API_KEY': 'test-api-key', 'PRIVATE_TOKEN': 'hidden-provider-token',
           'OUTCOME': outcome}
    caplog.set_level(logging.DEBUG, logger='app.docker_agents')
    destination = tmp_path / 'artifacts/image-build.log'
    operation = docker_agents.docker(
        'build', '--build-arg', 'PASSWORD=never-log-this', '.', env=env,
        # Long enough for the fake to start and print on a loaded machine, well short of
        # its sleep.
        timeout=3 if outcome == 'timeout' else 5, log_path=destination,
    )
    if outcome == 'cancel':
        task = asyncio.create_task(operation)
        for _ in range(500):
            if ready.exists():
                break
            await asyncio.sleep(0.01)
        assert ready.exists(), 'fake Docker did not start'
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif outcome != 'success':
        expected = TimeoutError if outcome == 'timeout' else RuntimeError
        with pytest.raises(expected) as exc:
            await operation
        assert 'test-api-key' not in str(exc.value) and 'hidden-provider-token' not in str(exc.value)
    else:
        output = await operation
        assert '[redacted]' in output and 'compiler or Docker diagnostics' in output
        assert 'test-api-key' not in output and 'hidden-provider-token' not in output
        assert len(output) <= 8000
    persisted = destination.read_text()
    assert len(persisted) < 8200 and 'compiler or Docker diagnostics' in persisted
    assert '[redacted]' in persisted
    for text in (persisted, caplog.text):
        assert not any(secret in text for secret in ('test-api-key', 'hidden-provider-token', 'never-log-this'))
    assert 'started' in caplog.text and 'finished' in caplog.text
    if outcome == 'timeout':
        assert 'TimeoutError' in persisted
    if outcome == 'cancel':
        assert 'CancelledError' in persisted
    with pytest.raises(ProcessLookupError):
        os.kill(int(ready.read_text()), 0)


def test_short_settings_named_like_secrets_do_not_corrupt_output(monkeypatch):
    state = '{"Running":true,"Pid":146000,"ExitCode":0}'
    env = {'SUMMARY_MAX_TOKENS': '46000', 'AUTH_TOKEN_TTL_HOURS': '12',
           'PRIVATE_TOKEN': 'hidden-provider-token'}
    assert docker_agents.redact_output(state, env) == state
    assert docker_agents.redact_output('hidden-provider-token', env) == '[redacted]'


async def test_container_output_reaches_the_worker_log_at_its_own_level(tmp_path, monkeypatch, caplog):
    """A sandboxed container's output, as `docker logs --follow` streams it, is re-logged
    line by line at the level each line names, with known secrets redacted."""
    executable = tmp_path / 'docker'
    executable.write_text(
        f'#!{sys.executable}\n'
        'import sys\n'
        'assert sys.argv[1:] == ["logs", "--follow", "agent-1"], sys.argv\n'
        'print("Implementation completed")\n'
        'print("2025-01-01T00:00:00Z  ERROR 1 --- [main] o.s.Boot: Port in use")\n'
        'print("\\tat o.s.Boot.run(Boot.java:1)")\n'
        'print("12:00:00.000 [main] WARN  c.e.Orders - Slow query")\n'
        'print("DEBUG app.llm.pi: request sent", file=sys.stderr)\n'
        'print("ERROR app.agent: failed with hidden-provider-token", file=sys.stderr)\n'
        'print("  File \\"/opt/agent.py\\", line 1", file=sys.stderr)\n'
        'print("npm notice something", file=sys.stderr, end="")\n'
    )
    executable.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    caplog.set_level(logging.DEBUG, logger='app.containers')

    async with docker_agents.forward_logs('agent-1', 'implementation agent s1',
                                          {'PRIVATE_TOKEN': 'hidden-provider-token'}):
        await asyncio.sleep(0)

    records = {(record.levelname, record.getMessage()) for record in caplog.records
               if record.name == 'app.containers'}
    label = '[implementation agent s1] '
    assert records == {(level, label + line) for level, line in [
        ('INFO', 'Implementation completed'),
        ('ERROR', '2025-01-01T00:00:00Z  ERROR 1 --- [main] o.s.Boot: Port in use'),
        ('ERROR', '\tat o.s.Boot.run(Boot.java:1)'),
        ('WARNING', '12:00:00.000 [main] WARN  c.e.Orders - Slow query'),
        ('DEBUG', 'DEBUG app.llm.pi: request sent'),
        ('ERROR', 'ERROR app.agent: failed with [redacted]'),
        ('ERROR', '  File "/opt/agent.py", line 1'),
        ('WARNING', 'npm notice something'),
    ]}


async def test_unavailable_container_logs_never_fail_the_observed_run(tmp_path, monkeypatch):
    monkeypatch.setenv('PATH', str(tmp_path))  # no docker executable at all
    observed = []
    async with docker_agents.forward_logs('agent-1', 'agent'):
        observed.append('ran')
    assert observed == ['ran']
    # The observed run's own failure still reaches its caller unchanged.
    with pytest.raises(ValueError, match='run failed'):
        async with docker_agents.forward_logs('agent-1', 'agent'):
            raise ValueError('run failed')


async def test_stage_turn_budgets_reach_the_agent_container(tmp_path, monkeypatch):
    """A worker's *_MAX_TURNS setting is forwarded by name into `docker create`."""
    calls = []

    async def fake_docker(*args, **kwargs):
        calls.append(args)
        if args[0] == 'create':
            raise RuntimeError('stop after create')
        return ''

    async def fake_settings(role):
        return docker_agents.ModelSettings()

    monkeypatch.setattr(docker_agents, 'docker', fake_docker)
    monkeypatch.setattr(docker_agents, 'get_workflow_settings', fake_settings)
    monkeypatch.setattr(docker_agents, 'pi_container_args', lambda settings: [])
    monkeypatch.setattr(docker_agents, 'claude_container_args', lambda settings: [])
    monkeypatch.setattr(docker_agents, 'container_trace_environment', lambda *a: {})
    monkeypatch.setenv('IMPLEMENTATION_MAX_TURNS', '400')
    monkeypatch.delenv('REVIEW_MAX_TURNS', raising=False)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()

    with pytest.raises(RuntimeError, match='stop after create'):
        await docker_agents.run_agent(
            'implementation', 's1', workspace, tmp_path / 'out', 'out', tmp_path / 'agent.log',
            image_build=docker_agents.AgentImageBuild(context=tmp_path, dockerfile=tmp_path / 'Dockerfile'),
            paused=tmp_path / 'paused')

    create = next(args for args in calls if args[0] == 'create')
    pairs = list(zip(create, create[1:]))
    assert ('-e', 'IMPLEMENTATION_MAX_TURNS') in pairs
    assert ('-e', 'REVIEW_MAX_TURNS') not in pairs
    # The value never travels as an argument; container names hold random hex, so match
    # the value as a whole argument or an assignment rather than as any substring.
    assert '400' not in create
    assert not any('MAX_TURNS=' in arg or arg.endswith('=400') for arg in create)


def test_claude_agent_containers_use_the_five_minute_prompt_cache(monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-test-key')
    args = docker_agents.claude_container_args(
        docker_agents.ModelSettings(adapter='claude', model='claude-sonnet-4-5'))
    assert ('-e', 'FORCE_PROMPT_CACHING_5M=1') in list(zip(args, args[1:]))


async def test_an_agent_with_a_docker_daemon_of_its_own_reads_the_cache_without_its_login(
        tmp_path, monkeypatch):
    """The agent's own daemon runs beside it on a network of their own, the agent reaches
    it by DOCKER_HOST, and its builds read the repository's cache through a proxy that
    alone holds the registry's login; the agent never gets it. The daemon, its storage,
    the proxy and the network go with the agent."""
    calls, environments = [], {}

    async def fake_docker(*args, **kwargs):
        calls.append(args)
        if args[0] in {'run', 'create'}:
            environments[args[args.index('--name') + 1]] = kwargs.get('env') or {}
        if args[0] == 'start':
            raise RuntimeError('stop at start')
        return ''

    async def fake_settings(role):
        return docker_agents.ModelSettings()

    monkeypatch.setattr(docker_agents, 'docker', fake_docker)
    monkeypatch.setattr(docker_agents, 'get_workflow_settings', fake_settings)
    monkeypatch.setattr(docker_agents, 'pi_container_args', lambda settings: [])
    monkeypatch.setattr(docker_agents, 'claude_container_args', lambda settings: [])
    monkeypatch.setattr(docker_agents, 'container_trace_environment', lambda *a: {})
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    registry = docker_agents.BuildCacheRegistry(
        address='registry.test:5000/team', insecure=False, username='cache',
        password='registry-secret')
    daemon = docker_agents.DockerDaemon(registry=registry, repository='Octo/Project')
    assert daemon.cache_ref() == 'cache:5000/build-cache/octo/project-e22085eac688c5cf:buildcache'

    with pytest.raises(RuntimeError, match='stop at start'):
        await docker_agents.run_agent(
            'implementation', 's1', workspace, tmp_path / 'out', 'out', tmp_path / 'agent.log',
            image_build=docker_agents.AgentImageBuild(context=tmp_path, dockerfile=tmp_path / 'Dockerfile'),
            paused=tmp_path / 'paused', daemon=daemon)

    create = next(args for args in calls if args[0] == 'create')
    name = create[create.index('--name') + 1]
    network = next(args for args in calls if args[:2] == ('network', 'create'))[2]
    sidecar, proxy = (args for args in calls if args[0] == 'run')
    assert sidecar[sidecar.index('--network') + 1] == network
    assert sidecar[sidecar.index('--network-alias') + 1] == 'docker'
    assert '--privileged' in sidecar and docker_agents.DOCKER_DAEMON_IMAGE in sidecar
    # The sidecar trusts the proxy's plain HTTP alone, never the registry itself.
    assert sidecar[-2:] == ('--insecure-registry', 'cache:5000')
    assert proxy[proxy.index('--network') + 1] == network
    assert proxy[proxy.index('--network-alias') + 1] == 'cache'
    assert '--privileged' not in proxy and proxy[-1] == '/opt/registry_proxy.py'
    proxy_environment = environments[proxy[proxy.index('--name') + 1]]
    assert {key: proxy_environment[key] for key in (
        'CACHE_UPSTREAM', 'CACHE_LOCAL_REPOSITORY', 'CACHE_REMOTE_REPOSITORY',
        'CACHE_USERNAME', 'CACHE_PASSWORD')} == {
        'CACHE_UPSTREAM': 'https://registry.test:5000',
        'CACHE_LOCAL_REPOSITORY': 'build-cache/octo/project-e22085eac688c5cf',
        'CACHE_REMOTE_REPOSITORY': 'team/build-cache/octo/project-e22085eac688c5cf',
        'CACHE_USERNAME': 'cache', 'CACHE_PASSWORD': 'registry-secret'}
    pairs = list(zip(create, create[1:]))
    assert ('--network', network) in pairs
    assert ('-e', f'DOCKER_HOST={docker_agents.DOCKER_DAEMON_HOST}') in pairs
    # The login is in no argument, nor in the agent's environment.
    assert not any('registry-secret' in arg for args in calls for arg in args)
    assert not any(key.startswith('CACHE_') for key in environments[name])
    assert 'registry-secret' not in environments[name].values()
    assert not any(args[0] == 'cp' and args[-1].endswith(':/home/agent') for args in calls)
    assert docker_agents.redact_output('registry-secret') == '[redacted]'
    removed = [args for args in calls if args[0] == 'rm' or args[:2] == ('network', 'rm')]
    assert removed == [('rm', '-f', name),
                       ('rm', '-f', '-v', sidecar[sidecar.index('--name') + 1]),
                       ('rm', '-f', '-v', proxy[proxy.index('--name') + 1]),
                       ('network', 'rm', network)]


async def test_an_agent_without_a_docker_daemon_starts_as_before(tmp_path, monkeypatch):
    calls = []

    async def fake_docker(*args, **kwargs):
        calls.append(args)
        if args[0] == 'create':
            raise RuntimeError('stop after create')
        return ''

    async def fake_settings(role):
        return docker_agents.ModelSettings()

    monkeypatch.setattr(docker_agents, 'docker', fake_docker)
    monkeypatch.setattr(docker_agents, 'get_workflow_settings', fake_settings)
    monkeypatch.setattr(docker_agents, 'pi_container_args', lambda settings: [])
    monkeypatch.setattr(docker_agents, 'claude_container_args', lambda settings: [])
    monkeypatch.setattr(docker_agents, 'container_trace_environment', lambda *a: {})
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    with pytest.raises(RuntimeError, match='stop after create'):
        await docker_agents.run_agent(
            'implementation', 's1', workspace, tmp_path / 'out', 'out', tmp_path / 'agent.log',
            image_build=docker_agents.AgentImageBuild(context=tmp_path, dockerfile=tmp_path / 'Dockerfile'),
            paused=tmp_path / 'paused')
    assert not any(args[0] in {'run', 'network'} for args in calls)
    create = next(args for args in calls if args[0] == 'create')
    assert '--network' not in create and not any('DOCKER_HOST' in arg for arg in create)
