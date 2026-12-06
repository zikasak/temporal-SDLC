"""The read-only build cache proxy against a stand-in registry with token login, over
real sockets: what it passes on, how it logs in, and what it refuses."""
import base64
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.agent_workflows import registry_proxy

TOKEN = 'issued-token'
BASIC = 'Basic ' + base64.b64encode(b'cache:registry-secret').decode()


def serve(handler) -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f'http://127.0.0.1:{server.server_address[1]}'


@pytest.fixture
def registry():
    """A registry that asks for a Bearer token from its token service, which asks for the
    Basic login; a blob is redirected to storage elsewhere."""
    seen: list[tuple[str, str, str | None]] = []
    storage_server, storage = serve(type('Storage', (BaseHTTPRequestHandler,), {
        'do_GET': lambda self: (seen.append(('storage', self.path,
                                             self.headers.get('Authorization'))),
                                self.send_response(200), self.send_header('Content-Length', '4'),
                                self.end_headers(), self.wfile.write(b'blob')),
        'log_message': lambda self, *args: None}))

    class Registry(BaseHTTPRequestHandler):
        def do_GET(self):
            authorization = self.headers.get('Authorization')
            seen.append((self.command, self.path, authorization))
            if self.path.startswith('/token'):
                if authorization != BASIC:
                    self.send_response(401)
                    self.end_headers()
                    return
                self._json({'token': TOKEN})
                return
            if authorization != f'Bearer {TOKEN}':
                self.send_response(401)
                self.send_header('WWW-Authenticate', (
                    f'Bearer realm="{base}/token",service="registry.test",'
                    'scope="repository:team/build-cache/octo/project:pull"'))
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            if '/blobs/' in self.path:
                self.send_response(307)
                self.send_header('Location', f'{storage}/presigned?signature=abc')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            self._json({'schemaVersion': 2}, 'application/vnd.oci.image.index.v1+json')

        do_HEAD = do_GET

        def _json(self, body, content_type='application/json'):
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Docker-Content-Digest', 'sha256:' + 'a' * 64)
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(data)

        def log_message(self, *args):
            pass

    registry_server, base = serve(Registry)
    upstream = registry_proxy.Upstream(base, 'cache', 'registry-secret')
    proxy_server, proxy = serve(registry_proxy.handler(
        upstream, 'build-cache/octo/project', 'team/build-cache/octo/project'))
    yield proxy, seen
    for server in (proxy_server, registry_server, storage_server):
        server.shutdown()


def fetch(url, method='GET'):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method=method)) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def test_the_proxy_reads_the_repositorys_cache_logged_in_for_the_builder(registry):
    proxy, seen = registry
    # The builder is never asked to log in.
    assert fetch(f'{proxy}/v2/')[0] == 200
    status, headers, body = fetch(f'{proxy}/v2/build-cache/octo/project/manifests/buildcache')
    assert status == 200 and json.loads(body) == {'schemaVersion': 2}
    assert headers['Content-Type'] == 'application/vnd.oci.image.index.v1+json'
    assert headers['Docker-Content-Digest'] == 'sha256:' + 'a' * 64
    # Under the registry's own name of the cache, with the token its login was given.
    assert [entry for entry in seen if entry[0] == 'GET'] == [
        ('GET', '/v2/team/build-cache/octo/project/manifests/buildcache', None),
        ('GET', '/token?service=registry.test&scope=repository%3Ateam%2Fbuild-cache%2Focto'
                '%2Fproject%3Apull', BASIC),
        ('GET', '/v2/team/build-cache/octo/project/manifests/buildcache', f'Bearer {TOKEN}')]
    seen.clear()
    status, _, body = fetch(f'{proxy}/v2/build-cache/octo/project/blobs/sha256:' + 'b' * 64)
    assert (status, body) == (200, b'blob')
    # The token is reused, and the presigned storage URL never gets the login.
    assert seen == [('GET', '/v2/team/build-cache/octo/project/blobs/sha256:' + 'b' * 64,
                     f'Bearer {TOKEN}'),
                    ('storage', '/presigned?signature=abc', None)]
    assert fetch(f'{proxy}/v2/build-cache/octo/project/manifests/buildcache', 'HEAD')[0] == 200


@pytest.mark.parametrize('method, path, status', [
    ('GET', '/v2/build-cache/octo/other/manifests/buildcache', 403),
    ('GET', '/v2/team/build-cache/octo/project/manifests/buildcache', 403),
    ('GET', '/v2/build-cache/octo/project/manifests/../../other/manifests/x', 403),
    ('GET', '/v2/_catalog', 403),
    ('PUT', '/v2/build-cache/octo/project/manifests/buildcache', 405),
    ('POST', '/v2/build-cache/octo/project/blobs/uploads/', 405),
    ('DELETE', '/v2/build-cache/octo/project/manifests/buildcache', 405),
])
def test_the_proxy_refuses_anything_but_reading_that_cache(registry, method, path, status):
    proxy, seen = registry
    assert fetch(proxy + path, method)[0] == status
    assert seen == []


def test_a_tls_handshake_gets_a_plain_http_answer(registry):
    """A builder tries HTTPS before HTTP with an insecure registry, and goes on over HTTP
    only once the answer to its handshake is plain HTTP; a closed connection fails it."""
    import socket
    proxy, _ = registry
    host, port = proxy.removeprefix('http://').split(':')
    with socket.create_connection((host, int(port))) as connection:
        # The start of a TLS ClientHello.
        connection.sendall(b'\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03' + b'\x00' * 40 + b'\r\n\r\n')
        assert connection.recv(64).startswith(b'HTTP/1.')
