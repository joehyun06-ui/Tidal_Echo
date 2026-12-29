"""Bounded legacy HTTP+SSE and a fixed, local-only stdio profile."""
import json
import socket
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from . import web_mcp_inspection as wire


def registered(plugin):
    return (plugin['transport'] == 'stdio' and plugin.get('command') == 'guiting-text'
            and plugin.get('args') == [] and not plugin['options'].get('env_vars')
            and 'cwd' not in plugin['options'])


@contextmanager
def bounded(deadline, expire):
    timer = threading.Timer(wire.remaining(deadline), expire)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


class Stdio:
    def __init__(self, plugin, deadline, **auth):
        if not registered(plugin) or auth:
            raise wire.InspectionError('stdio_not_registered')
        self.deadline = deadline
        self.workdir = tempfile.TemporaryDirectory()
        try:
            program = Path(__file__).resolve().with_name('guiting_text_stdio.py')
            # The setup-python interpreter in a container may require its own libpython.
            # Never inherit PATH, authentication or loader settings from the relay or plugin.
            env = {}
            if sys.platform.startswith('linux'):
                env['LD_LIBRARY_PATH'] = str(Path(sys.base_prefix) / 'lib')
            self.process = subprocess.Popen(
                [sys.executable, '-I', '-B', '-S', '-u', str(program)], env=env, cwd=self.workdir.name,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except BaseException:
            self.workdir.cleanup()
            raise

    def request(self, message, version, session):
        with bounded(self.deadline, self.process.kill):
            self.process.stdin.write(json.dumps(message, allow_nan=False).encode() + b'\n')
            self.process.stdin.flush()
            if 'id' not in message:
                return 202, None, None
            line = self.process.stdout.readline(wire.LIMIT + 1)
            if len(line) > wire.LIMIT or not line.endswith(b'\n'):
                raise wire.InspectionError('invalid_response')
            return 200, json.loads(line), None

    def close(self):
        try:
            self.process.kill()
            self.process.wait()
        finally:
            self.process.stdout.close()
            self.process.stdin.close()
            self.workdir.cleanup()


def endpoint(parsed, uri):
    """Accept the server's opaque session query only on the original TLS origin."""
    if (not uri or len(uri) > 4096 or '#' in uri or '\\' in uri or uri.startswith('//')
            or any(not 33 <= ord(ch) <= 126 for ch in uri)):
        raise wire.InspectionError('invalid_endpoint')
    try:
        target = urlsplit(urljoin(parsed.geturl(), uri))
        if (target.scheme != 'https' or target.hostname != parsed.hostname or target.port not in (None, 443)
                or target.username is not None or target.password is not None or target.path.startswith('//')):
            raise ValueError
    except ValueError:
        raise wire.InspectionError('invalid_endpoint') from None
    return (target.path or '/') + ('?' + target.query if target.query else '')


def read_endpoint(stream, sock, deadline, parsed):
    event, data, size = '', [], 0
    while True:
        sock.settimeout(wire.remaining(deadline))
        line = stream.readline(wire.LIMIT + 1)
        size += len(line)
        if size > wire.LIMIT:
            raise wire.InspectionError('response_too_large')
        if not line:
            raise wire.InspectionError('invalid_endpoint')
        line = line.decode('utf-8').rstrip('\r\n')
        if not line:
            if data:
                if event != 'endpoint' or len(data) != 1:
                    raise wire.InspectionError('invalid_endpoint')
                return endpoint(parsed, data[0])
            event = ''
        elif line.startswith('event:'):
            event = line[6:].removeprefix(' ')
        elif line.startswith('data:'):
            data.append(line[5:].removeprefix(' '))


def shutdown(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def check(status):
    if status in (401, 403):
        raise wire.InspectionError('authentication_required')
    if status == 429:
        raise wire.InspectionError('rate_limited')
    if 300 <= status < 400:
        raise wire.InspectionError('redirect_not_allowed')
    if status not in (200, 202):
        raise wire.InspectionError('invalid_response')


class LegacySSE:
    def __init__(self, plugin, deadline, bearer_token=None, http_headers=None):
        self.deadline = deadline
        self.parsed, self.address = wire.resolve(plugin['url'])
        self.headers = {'Accept': 'text/event-stream', 'Connection': 'close', **(http_headers or {})}
        if bearer_token:
            self.headers['Authorization'] = 'Bearer ' + bearer_token
        self.stack = ExitStack()
        try:
            stream = self.connection(self.stack)
            self.sock = stream.sock
            with bounded(deadline, lambda: shutdown(self.sock)):
                stream.request('GET', self.parsed.path or '/', headers=self.headers)
                self.stream = self.stack.enter_context(stream.getresponse())
                check(self.stream.status)
                kind = self.stream.getheader('Content-Type', '').split(';')[0].strip().lower()
                if self.stream.status != 200 or kind != 'text/event-stream':
                    raise wire.InspectionError('invalid_response')
                self.url = read_endpoint(self.stream, self.sock, deadline, self.parsed)
        except BaseException:
            self.close()
            raise

    def connection(self, stack):
        conn = wire.PinnedHTTPS(self.parsed.hostname, self.address, wire.remaining(self.deadline))
        stack.callback(conn.close)
        conn.connect()
        conn.sock.settimeout(wire.remaining(self.deadline))
        return conn

    def request(self, message, version, session):
        with ExitStack() as stack:
            conn = self.connection(stack)
            sock = conn.sock
            with bounded(self.deadline, lambda: shutdown(sock)):
                conn.request('POST', self.url, body=json.dumps(message, allow_nan=False).encode(),
                             headers={**self.headers, 'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'})
                response = stack.enter_context(conn.getresponse())
                check(response.status)
        if 'id' not in message:
            return 202, None, None
        with bounded(self.deadline, lambda: shutdown(self.sock)):
            return 200, wire.decode_response(self.stream, message['id'], self.deadline, self.sock), None

    def close(self):
        self.stack.close()
