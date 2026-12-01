"""Opt-in storage for explicit original requests in trusted private POSIX fixtures."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import stat
from time import monotonic, sleep
from types import MappingProxyType
import unicodedata

from .session_lifecycle_codec import StorageError, check, sha256, strictly_load
from .session_lifecycle_config_writer import ConfigWriter
from .session_lifecycle_coordination import fcntl

SCHEMA = 'gm02m-private-request-packet'
VERSION = 1
MAX_PACKET_BYTES = 256 * 1024
MAX_DEPTH = 32
MAX_NODES = 16_384
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')
_TIME = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z')
_CREDENTIAL_MARKERS = ('authorization', 'bearer', 'cookie', 'password', 'passwd', 'passphrase',
                       'credential', 'secret', 'apikey', 'accesskey', 'privatekey', 'signingkey',
                       'routetoken', 'refreshtoken', 'accesstoken', 'idtoken', 'csrftoken', 'sessiontoken')
_CREDENTIAL_FIELDS = {'key', 'token', 'oauth', 'refresh', 'auth', 'routekey', 'clientkey'}


class PacketConflict(StorageError):
    """The immutable request slot is occupied by different bytes."""


class PacketAuthorizationError(StorageError):
    """The trusted guard did not authorize this packet access."""


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _encode(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                          allow_nan=False).encode('utf-8')
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise StorageError('invalid packet JSON') from None


def _identity(value):
    check(type(value) is str and _ID.fullmatch(value), 'invalid packet identifier')


def _created_at(value):
    check(type(value) is str and _TIME.fullmatch(value), 'fixed UTC packet creation time required')
    try:
        datetime.fromisoformat(value)
    except ValueError:
        raise StorageError('invalid UTC packet creation time') from None


@dataclass(frozen=True)
class PacketNamespace:
    """A resource binding supplied by the trusted fixture, never by packet arguments."""

    gate_directory: Path
    binding: str

    @classmethod
    def for_coordinator(cls, writer, *, allow_sidecar=False):
        check(type(writer) is ConfigWriter and (writer.canonical is not None or allow_sidecar is True),
              'canonical coordinator binding required')
        journal_path = writer.canonical if writer.canonical is not None else writer._sidecar
        check(writer.metadata == journal_path, 'coordinator journal binding mismatch')
        try:
            journal, config, gate = (path.resolve(strict=True) for path in (
                journal_path, writer.path, writer.gate.directory,
            ))
        except (OSError, RuntimeError):
            raise StorageError('packet coordinator resources unavailable') from None
        check((journal, config, gate) == (journal_path, writer.path, writer.gate.directory),
              'resolved packet coordinator paths required')
        domain = 'gm02c-canonical-v1' if writer.canonical is not None else 'gm02c-sidecar-v1'
        binding = _digest(_encode([domain, str(journal), str(config), str(gate / writer.gate.namespace)]))
        return cls(gate, binding)


@dataclass(frozen=True)
class PacketAccess:
    """Identity supplied by a trusted caller. A guard must still authorize it."""

    request_id: str
    action: str
    target: str
    principal_digest: str
    auth_context_digest: str

    def __post_init__(self):
        for value in (self.request_id, self.action, self.target):
            _identity(value)
        sha256(self.principal_digest)
        sha256(self.auth_context_digest)


@dataclass(frozen=True)
class PacketIngressBinding:
    """Optional trusted ingress evidence outside the domain packet arguments."""

    scope_sha: str
    request_sha: str

    def __post_init__(self):
        sha256(self.scope_sha)
        sha256(self.request_sha)


@dataclass(frozen=True)
class PacketReference:
    request_id: str
    packet_sha: str
    version: int = VERSION

    def __post_init__(self):
        _identity(self.request_id)
        sha256(self.packet_sha)
        check(type(self.version) is int and self.version == VERSION, 'unsupported packet reference version')


@dataclass(frozen=True)
class PacketAuthorization:
    operation: str
    namespace_binding: str
    access: PacketAccess
    packet_sha: str
    contract: str
    contract_version: int


@dataclass(frozen=True)
class PrivateRequestPacketV1:
    namespace_binding: str
    access: PacketAccess
    contract: str
    contract_version: int
    created_at: str
    body_sha: str
    arguments: MappingProxyType = field(repr=False)
    schema: str = SCHEMA
    version: int = VERSION
    ingress: PacketIngressBinding | None = None


def _validate_json(arguments):
    check(type(arguments) is dict, 'packet arguments must be a JSON object')
    remaining = MAX_PACKET_BYTES
    nodes = 0
    pending = [(arguments, 1)]
    while pending:
        value, depth = pending.pop()
        nodes += 1
        check(depth <= MAX_DEPTH and nodes <= MAX_NODES, 'packet arguments exceed structural bounds')
        kind = type(value)
        if kind is dict:
            check(len(value) <= MAX_NODES - nodes - len(pending), 'packet arguments exceed structural bounds')
            for key, child in value.items():
                check(type(key) is str and 0 < len(key) <= 128 and not any(ord(c) < 32 for c in key)
                      and unicodedata.normalize('NFC', key) == key, 'invalid packet argument key')
                token = re.sub(r'[^a-z0-9]', '', unicodedata.normalize('NFKC', key).casefold())
                check(token not in _CREDENTIAL_FIELDS and not any(mark in token for mark in _CREDENTIAL_MARKERS),
                      'credential argument forbidden')
                remaining -= len(key)
                pending.append((child, depth + 1))
        elif kind is list:
            check(len(value) <= MAX_NODES - nodes - len(pending), 'packet arguments exceed structural bounds')
            pending.extend((child, depth + 1) for child in value)
        elif kind is str:
            remaining -= len(value)
            check(not value.lstrip().casefold().startswith(('bearer ', 'basic '))
                  and not ('-----BEGIN ' in value and 'PRIVATE KEY-----' in value), 'credential value forbidden')
        elif kind is int:
            check(-(2**63) <= value < 2**63, 'packet integer exceeds bounds')
        elif kind is float:
            check(math.isfinite(value), 'invalid packet JSON number')
        else:
            check(value is None or kind is bool, 'invalid packet JSON argument type')
        check(remaining >= 0, 'packet arguments exceed byte bounds')


def _freeze(value):
    if type(value) is dict:
        return MappingProxyType({key: _freeze(child) for key, child in value.items()})
    if type(value) is list:
        return tuple(_freeze(child) for child in value)
    return value


def _version(version):
    check(type(version) is int and 1 <= version <= 65535, 'invalid operation contract version')


def _packet(namespace, access, contract, version, created_at, arguments, ingress=None):
    check(type(access) is PacketAccess, 'explicit packet access required')
    _identity(contract)
    _version(version)
    _created_at(created_at)
    _validate_json(arguments)
    value = dict(schema=SCHEMA, version=VERSION, namespace_binding=namespace, scope=asdict(access),
                 contract=contract, contract_version=version, created_at=created_at,
                 body_sha=_digest(_encode(arguments)), arguments=arguments)
    if ingress is not None:
        check(type(ingress) is PacketIngressBinding, 'invalid trusted packet ingress binding')
        value['ingress'] = asdict(ingress)
    raw = _encode(value)
    check(len(raw) <= MAX_PACKET_BYTES, 'packet exceeds byte limit')
    return raw


def _decode(raw):
    value = strictly_load(raw, MAX_PACKET_BYTES)
    required = {'schema', 'version', 'namespace_binding', 'scope', 'contract', 'contract_version',
                'created_at', 'body_sha', 'arguments'}
    check(type(value) is dict and value.keys() - {'ingress'} == required, 'invalid packet envelope fields')
    ingress = None
    if 'ingress' in value:
        fields = value['ingress']
        check(type(fields) is dict and fields.keys() == {'scope_sha', 'request_sha'},
              'invalid packet ingress fields')
        ingress = PacketIngressBinding(**fields)
    check(value['schema'] == SCHEMA and type(value['version']) is int and value['version'] == VERSION,
          'unsupported packet schema')
    scope = value['scope']
    check(type(scope) is dict and scope.keys() == {
        'request_id', 'action', 'target', 'principal_digest', 'auth_context_digest',
    }, 'invalid packet scope fields')
    access = PacketAccess(**scope)
    namespace = sha256(value['namespace_binding'])
    expected = _packet(namespace, access, value['contract'], value['contract_version'],
                       value['created_at'], value['arguments'], ingress)
    check(expected == raw, 'invalid packet body digest or canonical bytes')
    return PrivateRequestPacketV1(namespace, access, value['contract'], value['contract_version'],
                                  value['created_at'], value['body_sha'], _freeze(value['arguments']), ingress=ingress)


def _private_directory(info):
    check(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
          and stat.S_IMODE(info.st_mode) == 0o700, 'packet directory must be owner-only mode 0700')


def _private_file(info, links):
    check(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
          and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink in links,
          'packet must be an owner-only regular file with the expected link count')
    check(0 < info.st_size <= MAX_PACKET_BYTES, 'packet file size outside bounds')


def _inode(info):
    return info.st_dev, info.st_ino


def _file_state(info):
    return (*_inode(info), info.st_uid, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _entry(directory, name):
    try:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _read(directory, name, *, links=(1,), sync=False):
    before = _entry(directory, name)
    if before is None:
        return None
    _private_file(before, links)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with os.fdopen(os.open(name, flags, dir_fd=directory), 'rb') as stream:
        opened = os.fstat(stream.fileno())
        _private_file(opened, links)
        check(_file_state(opened) == _file_state(before), 'packet file changed while opening')
        raw = stream.read(MAX_PACKET_BYTES + 1)
        if sync:
            os.fsync(stream.fileno())
        latest = os.fstat(stream.fileno())
        _private_file(latest, links)
        check(len(raw) == before.st_size and _file_state(latest) == _file_state(before),
              'packet file changed while reading')
    current = _entry(directory, name)
    check(current is not None and _file_state(current) == _file_state(before), 'packet path changed while reading')
    return raw, latest


def _stage(directory, name, data):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=directory), 'wb') as stream:
        stream.write(data)
        stream.flush()
        _private_file(os.fstat(stream.fileno()), (1,))
        os.fsync(stream.fileno())
    verified = _read(directory, name)
    check(verified is not None and verified[0] == data, 'packet stage failed verification')


def _finish_link(directory, final, stage, raw):
    found = _read(directory, final, links=(1, 2))
    check(found is not None, 'packet publication disappeared')
    if found[0] != raw:
        raise PacketConflict('immutable packet request conflict')
    info = found[1]
    if info.st_nlink == 2:
        alias = _read(directory, stage, links=(2,))
        check(alias is not None and _inode(alias[1]) == _inode(info) and alias[0] == raw,
              'unattested double link requires packet reconciliation')
        os.unlink(stage, dir_fd=directory)
        final_file = _read(directory, final)
        check(final_file is not None and _inode(final_file[1]) == _inode(info) and final_file[0] == raw,
              'packet link finalization drift')
    os.fsync(directory)


class PrivateRequestPacketStore:
    """Explicit prepare/load only. The caller retains the reference and chooses recovery."""

    production_supported = False
    automatic_recovery_supported = False
    cross_store_atomic = False

    def __init__(self, root=None, *, namespace=None, authorize=None, validate_arguments=None, enabled=False):
        self._root = root
        self._namespace = namespace
        self._authorize = authorize
        self._validate_arguments = validate_arguments
        self._enabled = enabled

    def _check(self):
        check(self._enabled is True, 'private packet store disabled')
        check(os.name == 'posix' and fcntl is not None and hasattr(os, 'O_NOFOLLOW'),
              'private POSIX packet store unavailable')
        check(type(self._namespace) is PacketNamespace and callable(self._authorize)
              and callable(self._validate_arguments) and isinstance(self._root, (str, Path)),
              'trusted packet fixture dependencies required')
        sha256(self._namespace.binding)
        root = Path(self._root)
        check(root.is_absolute() and root.parent == self._namespace.gate_directory
              and root.name not in ('.', '..') and not {'web', 'public', 'static', '.git'}.intersection(root.parts),
              'explicit private packet directory under the fixture gate required')
        return root

    @contextmanager
    def _directory(self, root, *, write):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            directory = os.open(root, flags)
            try:
                info = os.fstat(directory)
                _private_directory(info)
                deadline = monotonic() + 2
                while True:
                    try:
                        fcntl.flock(directory, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        check(monotonic() < deadline, 'packet directory busy')
                        sleep(0.01)
                self._verify_directory(root, info)
                yield directory
                self._verify_directory(root, info)
            finally:
                os.close(directory)
        except OSError:
            raise StorageError('packet filesystem operation failed or outcome uncertain') from None

    @staticmethod
    def _verify_directory(root, info):
        current = root.lstat()
        _private_directory(current)
        check(_inode(current) == _inode(info), 'packet directory changed')

    def _slot(self, request_id):
        return 'packet-' + _digest(_encode([self._namespace.binding, request_id]))

    def _authorize_packet(self, operation, packet, packet_sha):
        ticket = PacketAuthorization(operation, packet.namespace_binding, packet.access, packet_sha,
                                     packet.contract, packet.contract_version)
        try:
            allowed = self._authorize(ticket) is True
        except Exception:
            raise PacketAuthorizationError('packet authorization denied') from None
        if not allowed:
            raise PacketAuthorizationError('packet authorization denied')
        try:
            # Trusted fixture checks the fixed operation's credential-free argument shape.
            valid = self._validate_arguments(packet) is True
        except Exception:
            raise StorageError('packet argument contract rejected') from None
        check(valid, 'packet argument contract rejected')

    def prepare(self, access, *, contract, contract_version, created_at, arguments, ingress=None):
        root = self._check()
        raw = _packet(self._namespace.binding, access, contract, contract_version, created_at, arguments, ingress)
        packet = _decode(raw)
        packet_sha = _digest(raw)
        slot = self._slot(access.request_id)
        stage = f'.stage-{slot}-{packet_sha}'
        with self._directory(root, write=True) as directory:
            self._authorize_packet('prepare', packet, packet_sha)
            if _entry(directory, slot) is None:
                previous = _read(directory, stage, sync=True)
                if previous is None:
                    _stage(directory, stage, raw)
                else:
                    check(previous[0] == raw, 'unstable packet stage requires reconciliation')
                os.link(stage, slot, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            _finish_link(directory, slot, stage, raw)
        return PacketReference(access.request_id, packet_sha)

    def _retry_prepare(self, access, *, contract, contract_version, created_at, verify_original, ingress=None):
        """Reissue an exact, currently authorized prepare, without exposing a packet lookup."""
        root = self._check()
        check(type(access) is PacketAccess and callable(verify_original), 'explicit prepare retry required')
        _created_at(created_at)
        slot = self._slot(access.request_id)
        with self._directory(root, write=True) as directory:
            found = _read(directory, slot, links=(1, 2))
            if found is None:
                return None
            raw, _ = found
            packet = _decode(raw)
            if (packet.namespace_binding, packet.access, packet.contract, packet.contract_version,
                packet.created_at, packet.ingress) != (self._namespace.binding, access, contract, contract_version,
                                                       created_at, ingress):
                raise PacketConflict('immutable packet request conflict')
            packet_sha = _digest(raw)
            self._authorize_packet('prepare', packet, packet_sha)
            verify_original(packet.arguments)
            _finish_link(directory, slot, f'.stage-{slot}-{packet_sha}', raw)
        return PacketReference(access.request_id, packet_sha)

    def load(self, reference, access, *, expected_namespace, ingress_scope=None):
        root = self._check()
        check(type(reference) is PacketReference and type(access) is PacketAccess
              and reference.request_id == access.request_id, 'explicit matching packet reference required')
        check(sha256(expected_namespace) == self._namespace.binding, 'packet namespace mismatch')
        with self._directory(root, write=False) as directory:
            found = _read(directory, self._slot(reference.request_id))
            check(found is not None, 'original request packet unavailable')
            raw, _ = found
            check(hmac.compare_digest(_digest(raw), reference.packet_sha), 'packet SHA mismatch')
            packet = _decode(raw)
            check(packet.namespace_binding == expected_namespace and packet.access == access,
                  'packet scope or namespace mismatch')
            scope = packet.ingress.scope_sha if packet.ingress is not None else None
            check(scope == ingress_scope, 'packet ingress scope mismatch')
            self._authorize_packet('load', packet, reference.packet_sha)
        return packet
