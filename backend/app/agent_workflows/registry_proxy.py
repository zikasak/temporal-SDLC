"""A read-only proxy to one repository's build cache in the build cache registry, run
beside an agent that has a Docker daemon of its own (docker_agents.DockerDaemon).

The agent's builds import the cache from http://cache:5000/<CACHE_LOCAL_REPOSITORY>
without any login: this proxy logs in to the registry for them, with the credentials only
it has, and passes on only reads (GET and HEAD) of that one repository's manifests and
blobs, CACHE_REMOTE_REPOSITORY at CACHE_UPSTREAM. Every other request is refused. It uses
the standard library alone: it runs from the agent image."""
import base64
import json
import logging
import os
import re
import shutil
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 5000
# Headers of the registry's answer the builder needs.
PASSED_HEADERS = ('Content-Type', 'Content-Length', 'Docker-Content-Digest', 'ETag',
                  'Docker-Distribution-API-Version')
TIMEOUT_SECONDS = 300
CHUNK_BYTES = 1024 * 1024
# The first byte of a TLS handshake record.
TLS_HANDSHAKE = b'\x16'
logger = logging.getLogger('registry_proxy')


def parse_challenge(header: str) -> tuple[str, dict[str, str]]:
    """The scheme and parameters of a WWW-Authenticate header."""
    scheme, _, rest = header.strip().partition(' ')
    return scheme.lower(), {key.lower(): value for key, value in
                            re.findall(r'(\w+)="([^"]*)"', rest)}


class Upstream:
    """The registry, logged in to as its challenge asks: Basic, or a Bearer token fetched
    with the credentials from the token service it names."""

    def __init__(self, base: str, username: str, password: str) -> None:
        self.base = base.rstrip('/')
        self._basic = ('Basic ' + base64.b64encode(f'{username}:{password}'.encode()).decode()
                       if username or password else None)
        self._authorization: str | None = None
        self._lock = threading.Lock()
        self._opener = urllib.request.build_opener()

    def _open(self, method: str, url: str, headers: dict[str, str],
              authorization: str | None):
        request = urllib.request.Request(url, method=method, headers=headers)
        # Unredirected: a redirect, such as to a blob's presigned storage URL, is followed
        # without the registry's login.
        if authorization:
            request.add_unredirected_header('Authorization', authorization)
        try:
            return self._opener.open(request, timeout=TIMEOUT_SECONDS)
        except urllib.error.HTTPError as error:
            return error

    def _login(self, challenge: str) -> str | None:
        scheme, params = parse_challenge(challenge)
        if scheme == 'basic':
            return self._basic
        if scheme != 'bearer' or not params.get('realm'):
            return None
        query = urllib.parse.urlencode({key: params[key] for key in ('service', 'scope')
                                        if key in params})
        url = params['realm'] + ('&' if '?' in params['realm'] else '?') + query
        response = self._open('GET', url, {}, self._basic)
        with response:
            if response.status != 200:
                logger.warning('The registry token service answered HTTP %s', response.status)
                return None
            body = json.loads(response.read(1024 * 1024))
        token = body.get('token') or body.get('access_token')
        return f'Bearer {token}' if token else None

    def open(self, method: str, path: str, headers: dict[str, str]):
        """The registry's answer to `method` `path`, logged in to when it asks."""
        url = self.base + path
        with self._lock:
            authorization = self._authorization
        response = self._open(method, url, headers, authorization)
        challenge = response.headers.get('WWW-Authenticate')
        if response.status != 401 or not challenge:
            return response
        response.close()
        authorization = self._login(challenge)
        with self._lock:
            self._authorization = authorization
        return self._open(method, url, headers, authorization)


def handler(upstream: Upstream, local: str, remote: str) -> type[BaseHTTPRequestHandler]:
    allowed = re.compile(r'/v2/' + re.escape(local)
                         + r'/(manifests|blobs)/([A-Za-z0-9_.+-]+(?::[A-Za-z0-9=_-]+)?)')

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def handle_one_request(self) -> None:
            # A builder tries HTTPS first with an insecure registry and goes on over HTTP
            # only once its handshake gets a plain HTTP answer, as Go's servers give one;
            # the base would answer it as HTTP/0.9, without a status line.
            if self.rfile.peek(1)[:1] == TLS_HANDSHAKE:
                self.wfile.write(b'HTTP/1.0 400 Bad Request\r\nContent-Length: 0\r\n'
                                 b'Connection: close\r\n\r\n')
                self.close_connection = True
                return
            super().handle_one_request()

        def _answer(self, status: int, body: dict | None = None) -> None:
            data = json.dumps(body or {}).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Docker-Distribution-API-Version', 'registry/2.0')
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(data)

        def _refuse(self, status: int, code: str, message: str) -> None:
            self._answer(status, {'errors': [{'code': code, 'message': message}]})

        def _read(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path in ('/v2', '/v2/'):
                # No login asked of the builder: the proxy logs in for it.
                self._answer(200)
                return
            match = allowed.fullmatch(path)
            if not match:
                self._refuse(403, 'DENIED', f'Only the build cache of {local} can be read.')
                return
            headers = {key: value for key, value in (('Accept', self.headers.get('Accept')),
                                                     ('Range', self.headers.get('Range')))
                       if value}
            remote_path = f'/v2/{remote}/{match[1]}/{match[2]}'
            try:
                response = upstream.open(self.command, remote_path, headers)
            except OSError as exc:
                logger.warning('The registry is unreachable: %s', type(exc).__name__)
                self._refuse(502, 'UNAVAILABLE', 'The build cache registry is unreachable.')
                return
            with response:
                self.send_response(response.status)
                for name in PASSED_HEADERS:
                    if (value := response.headers.get(name)) is not None:
                        self.send_header(name, value)
                length = response.headers.get('Content-Length')
                if length is None and self.command != 'HEAD':
                    # Without a length the connection ends the body.
                    self.send_header('Connection', 'close')
                    self.close_connection = True
                self.end_headers()
                if self.command != 'HEAD':
                    shutil.copyfileobj(response, self.wfile, CHUNK_BYTES)

        do_GET = do_HEAD = _read

        def _write(self) -> None:
            self._refuse(405, 'UNSUPPORTED', 'The build cache is read-only here.')

        do_POST = do_PUT = do_PATCH = do_DELETE = _write

        def log_message(self, format: str, *args) -> None:  # noqa: A002 - the base's name
            # Also for a request that could not be parsed, without a command or path.
            logger.info('%s %s', getattr(self, 'command', None) or '-',
                        urllib.parse.urlsplit(getattr(self, 'path', '') or '').path or '-')

    return Handler


def main() -> None:
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    environment = {key: os.environ.pop(key, '') for key in (
        'CACHE_UPSTREAM', 'CACHE_LOCAL_REPOSITORY', 'CACHE_REMOTE_REPOSITORY',
        'CACHE_USERNAME', 'CACHE_PASSWORD')}
    upstream = Upstream(environment['CACHE_UPSTREAM'], environment['CACHE_USERNAME'],
                        environment['CACHE_PASSWORD'])
    server = ThreadingHTTPServer(('0.0.0.0', PORT), handler(
        upstream, environment['CACHE_LOCAL_REPOSITORY'], environment['CACHE_REMOTE_REPOSITORY']))
    server.daemon_threads = True
    logger.info('Serving the build cache of %s read-only on port %s',
                environment['CACHE_LOCAL_REPOSITORY'], PORT)
    server.serve_forever()


if __name__ == '__main__':
    main()
