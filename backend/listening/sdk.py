"""Small, private JSON-lines client for the pinned NetEase SDK. No public port."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import tempfile

ROOT = Path(__file__).resolve().parents[2] / 'adapters' / 'netease'


class ListenError(Exception):
    def __init__(self, code, status=400, *, reason=None):
        super().__init__(code)
        self.code, self.status = code, status
        self.reason = reason or code


def require(condition, code='invalid', status=400, *, reason=None):
    if not condition:
        raise ListenError(code, status, reason=reason)


class Adapter:
    def __init__(self):
        self.work = None
        self.installer = self.proc = self.reaper = None
        self.io = asyncio.Lock()

    def env(self):
        # No relay secrets, agent config, proxy credentials, or request data in child env.
        return dict(PATH=os.environ['PATH'], HOME=self.work.name, TMPDIR=self.work.name,
                    NODE_ENV='production', LANG='C.UTF-8', NO_UPDATE_NOTIFIER='1')

    async def setup(self):
        # Render uses a Python build. Install only on explicit demand and only into
        # a private, temporary directory. Local development can use npm ci ahead of time.
        if self.work is None:
            self.work = tempfile.TemporaryDirectory(prefix='guiting-listening-')
        if (ROOT / 'node_modules/NeteaseCloudMusicApi/main.js').is_file():
            return ROOT
        for filename in ('package.json', 'package-lock.json', 'adapter.cjs'):
            shutil.copyfile(ROOT / filename, Path(self.work.name) / filename)
        # Let npm use the host's package proxy and CA. Do not pass installer
        # settings on to the SDK child that holds the music login.
        install_env = self.env()
        for key in ('NPM_CONFIG_HTTPS_PROXY','NPM_CONFIG_PROXY','NPM_CONFIG_NOPROXY','NODE_EXTRA_CA_CERTS'):
            if key in os.environ:
                install_env[key] = os.environ[key]
        proc = await asyncio.create_subprocess_exec(
            'npm', 'ci', '--omit=dev', '--ignore-scripts', '--no-audit', '--no-fund',
            '--fetch-retries=1', '--fetch-timeout=25000', '--maxsockets=5',
            cwd=self.work.name, env=install_env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            require(await asyncio.wait_for(proc.wait(), 100) == 0, 'setup', 503)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        return Path(self.work.name)

    async def prepare(self):
        if not self.installer:
            self.installer = asyncio.create_task(self.setup())
            self.installer.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        if not self.installer.done():
            await asyncio.wait([self.installer], timeout=.6)
        if not self.installer.done():
            return False
        try:
            self.installer.result()
        except Exception:
            self.installer = None
            raise ListenError('setup', 503) from None
        return True

    async def _kill(self):
        if self.proc is not None:
            proc, self.proc = self.proc, None
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.wait()

    async def _idle(self):
        await asyncio.sleep(45)
        async with self.io:
            await self._kill()

    async def _exchange(self, request):
        if self.proc is None or self.proc.returncode is not None:
            root = self.installer.result()
            self.proc = await asyncio.create_subprocess_exec(
                'node', '--max-old-space-size=72', 'adapter.cjs', cwd=root, env=self.env(),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=700000)
        self.proc.stdin.write(json.dumps(request).encode()+b'\n')
        await self.proc.stdin.drain()
        return json.loads(await self.proc.stdout.readline())

    async def call(self, op, cookie=None, **args):
        async with self.io:
            if self.reaper:
                self.reaper.cancel()
            try:
                if not await self.prepare():
                    raise ListenError('preparing', 503)
                reply = await asyncio.wait_for(
                    self._exchange(dict(op=op, cookie=cookie or {}, args=args)), 8)
                if reply.get('error'):
                    raise ListenError(reply['error'], 502)
                return reply['data']
            except ListenError:
                raise
            except (ValueError, AttributeError, OSError, KeyError, TimeoutError, asyncio.CancelledError) as error:
                # Never reuse a pipe with an uncertain reply. A timed-out write is
                # reconciled via the room state, never blindly reissued.
                await self._kill()
                if isinstance(error, asyncio.CancelledError):
                    raise
                raise ListenError('network', 502) from None
            finally:
                if self.proc:
                    self.reaper = asyncio.create_task(self._idle())

    async def close(self):
        if self.reaper:
            self.reaper.cancel()
        if self.installer and not self.installer.done():
            self.installer.cancel()
            await asyncio.gather(self.installer, return_exceptions=True)
        await self._kill()
        if self.work:
            await asyncio.to_thread(self.work.cleanup)
