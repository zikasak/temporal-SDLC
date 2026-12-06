"""The registry set on the Settings page that keeps the Docker build cache of the agents
given a Docker daemon of their own (docker_agents.DockerDaemon): its address, username
and password.

Each repository's builds share one cache in it, a BuildKit registry cache at
`<address>/build-cache/<owner>/<name>-<hash>:buildcache`, so a fresh daemon does not rebuild
every layer from scratch. The worker's own build of an onboarding's Dockerfile writes it
(app.agent_workflows.host.build_image); the agents only read it, through a proxy that logs
in for them (app/agent_workflows/registry_proxy.py), so the password never reaches them.
It is stored encrypted with SETTINGS_ENCRYPTION_KEY and never shown again on the page."""
import hashlib
import re
from dataclasses import dataclass
from typing import Any

from cryptography.fernet import InvalidToken
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.db import connect
from app.settings.endpoint import EndpointError, _cipher

MAX_ADDRESS_CHARS = 512
MAX_USERNAME_CHARS = 256
MAX_PASSWORD_CHARS = 8192
# A registry host, with its port, and optionally the repository path the cache goes under.
_ADDRESS = re.compile(
    r'(?P<host>[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)(?::(?P<port>[0-9]{1,5}))?'
    r'(?P<path>(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*)')
CACHE_TAG = 'buildcache'
# The hex digits of the hash that keeps each repository's cache its own (cache_repository).
CACHE_HASH_CHARS = 16


def _clean(value: str, label: str) -> str:
    value = value.strip()
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f'{label} must not contain spaces or control characters')
    return value


def parse_address(value: str) -> tuple[str, bool]:
    """The address without its scheme, and whether the registry is plain HTTP: an address
    starting with http:// is, any other is reached over HTTPS."""
    value = _clean(value, 'Registry address').rstrip('/')
    insecure = value.lower().startswith('http://')
    value = re.sub(r'^https?://', '', value, flags=re.IGNORECASE)
    match = _ADDRESS.fullmatch(value)
    if not match or (match['port'] and not 0 < int(match['port']) < 65536):
        raise ValueError('Registry address must be a host with an optional port and path, '
                         'such as registry.example.com:5000/team, optionally after http:// '
                         'for a registry without TLS')
    # Host names are not case-sensitive: one host is always spelled the same.
    return match['host'].lower() + value[len(match['host']):], insecure


class BuildCacheInput(BaseModel):
    """The body of PUT /settings/build-cache."""

    model_config = ConfigDict(extra='forbid')

    address: str = Field(max_length=MAX_ADDRESS_CHARS)
    username: str = Field(default='', max_length=MAX_USERNAME_CHARS)
    # None keeps the saved password; '' saves the registry without one.
    password: str | None = Field(default=None, max_length=MAX_PASSWORD_CHARS)

    @field_validator('address')
    @classmethod
    def valid_address(cls, value: str) -> str:
        address, insecure = parse_address(value)
        return f'http://{address}' if insecure else address

    @field_validator('username')
    @classmethod
    def valid_username(cls, value: str) -> str:
        return _clean(value, 'Username')

    @field_validator('password')
    @classmethod
    def valid_password(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError('Password must not contain control characters')
        return value

    @model_validator(mode='after')
    def login_needs_username(self):
        # Docker logs in with both; a password alone would leave the agents logged out.
        if self.password and not self.username:
            raise ValueError('Enter the username the password belongs to')
        return self


@dataclass(frozen=True)
class StoredRegistry:
    """The saved row, the password still encrypted."""

    address: str
    insecure: bool
    username: str | None
    encrypted_password: bytes | None


@dataclass(frozen=True)
class BuildCacheRegistry:
    address: str
    insecure: bool
    username: str | None
    password: str | None

    @property
    def host(self) -> str:
        """The registry's host and port, without the path: what Docker logs in to."""
        return self.address.split('/', 1)[0]

    @property
    def upstream(self) -> str:
        """The registry's base URL."""
        return f'{"http" if self.insecure else "https"}://{self.host}'

    @property
    def path(self) -> str:
        """The repository path the caches go under, after the host; '' for none."""
        return self.address.partition('/')[2]

    def cache_ref(self, repository: str) -> str:
        """The cache of a repository named `owner/name` in the registry."""
        return f'{self.address}/{cache_repository(repository)}:{CACHE_TAG}'

    def remote_repository(self, repository: str) -> str:
        """The registry's own name of that cache, the path included."""
        return '/'.join(part for part in (self.path, cache_repository(repository)) if part)


def cache_repository(repository: str) -> str:
    """`build-cache/<owner>/<name>-<hash>` for a repository named `owner/name`: each part
    made a valid path component of an image reference, which can make two names alike
    (app_core and app-core), so the name ends with a hash of the repository's whole name.
    GitHub's names are not case-sensitive: neither is the hash."""
    parts = [re.sub(r'[^a-z0-9]+', '-', part.lower()).strip('-') or 'repository'
             for part in repository.split('/') if part]
    digest = hashlib.sha256(repository.strip('/').lower().encode()).hexdigest()[:CACHE_HASH_CHARS]
    parts[-1] = f'{parts[-1]}-{digest}'
    return '/'.join(['build-cache', *parts])


async def ensure_schema(conn) -> None:
    await conn.execute('''
        CREATE TABLE IF NOT EXISTS app.build_cache_registry (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            address text NOT NULL,
            insecure boolean NOT NULL DEFAULT false,
            username text,
            -- Null while the registry needs no password.
            encrypted_password bytea,
            updated_at timestamptz NOT NULL DEFAULT now()
        )
    ''')


async def get_stored() -> StoredRegistry | None:
    async with await connect() as conn:
        row = await (await conn.execute(
            'SELECT address, insecure, username, encrypted_password '
            'FROM app.build_cache_registry')).fetchone()
    if row is None:
        return None
    return StoredRegistry(
        address=row['address'], insecure=row['insecure'], username=row['username'],
        encrypted_password=(None if row['encrypted_password'] is None
                            else bytes(row['encrypted_password'])))


def encrypt_password(password: str) -> bytes:
    return _cipher().encrypt(password.encode('utf-8'))


def resolve(stored: StoredRegistry | None) -> BuildCacheRegistry | None:
    if stored is None:
        return None
    password = None
    if stored.encrypted_password is not None:
        try:
            password = _cipher().decrypt(stored.encrypted_password).decode('utf-8')
        except InvalidToken:
            raise EndpointError(
                503, 'The saved build cache registry password cannot be read with this '
                'SETTINGS_ENCRYPTION_KEY. Restore the key it was saved with, or enter the '
                'password again.') from None
    return BuildCacheRegistry(address=stored.address, insecure=stored.insecure,
                              username=stored.username, password=password)


async def get_registry() -> BuildCacheRegistry | None:
    """The saved registry with its password decrypted; None while none is saved."""
    return resolve(await get_stored())


def updated(section: BuildCacheInput, current: StoredRegistry | None) -> StoredRegistry:
    """What saving `section` over the `current` registry stores: the saved password is
    kept when the section gives none, but never for another registry host."""
    address, insecure = parse_address(section.address)
    if section.password is not None:
        encrypted = encrypt_password(section.password) if section.password else None
    else:
        encrypted = current.encrypted_password if current is not None else None
        if encrypted is not None and current is not None and (
                current.address.split('/', 1)[0] != address.split('/', 1)[0]):
            raise EndpointError(422, 'Enter the password for the new registry host, or save '
                                'an empty password to use it without one.')
    return StoredRegistry(address=address, insecure=insecure,
                          username=section.username or None, encrypted_password=encrypted)


async def write(stored: StoredRegistry | None) -> None:
    """Replace the saved registry with `stored`, or remove it (None)."""
    async with await connect() as conn:
        if stored is None:
            await conn.execute('DELETE FROM app.build_cache_registry')
            return
        await conn.execute('''
            INSERT INTO app.build_cache_registry
                (singleton, address, insecure, username, encrypted_password)
            VALUES (true, %s, %s, %s, %s)
            ON CONFLICT (singleton) DO UPDATE SET address = EXCLUDED.address,
                insecure = EXCLUDED.insecure, username = EXCLUDED.username,
                encrypted_password = EXCLUDED.encrypted_password, updated_at = now()
        ''', (stored.address, stored.insecure, stored.username, stored.encrypted_password))


async def save(section: BuildCacheInput | None) -> StoredRegistry | None:
    """Save `section` (updated) or remove the registry (None); returns what is saved now."""
    stored = None if section is None else updated(section, await get_stored())
    await write(stored)
    return stored


def view(stored: StoredRegistry | None) -> dict[str, Any]:
    """The build_cache section of GET /settings, for the administrator only: the password
    is never in it."""
    if stored is None:
        return {'address': None, 'username': None, 'password_set': False}
    return {'address': f'http://{stored.address}' if stored.insecure else stored.address,
            'username': stored.username, 'password_set': stored.encrypted_password is not None}
