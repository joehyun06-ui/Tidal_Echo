"""Outbound reader for the existing VPS X Reader installation. No HTTP listener.

Uses the installed blueberriely/ai-social-browser read actions through X Reader's
pinned X and Xiaohongshu adapters (ai-social-browser 44fc6b6b137d482ee32d071ccb122e3d43612f1e).
Its state and service are independent of the installed X Reader 1.4.19.
"""

from __future__ import annotations

import asyncio
import getpass
import importlib.util
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

BASE = "https://api.ouoalways.com/relay/app/engawa/browser"
ACTIONS = ("x_feed", "x_search", "x_read", "xhs_feed", "xhs_search", "xhs_read")
HOME = Path.home()
SOURCE = HOME / "x-mcp-private"
STATE = HOME / ".local/share/guiting-tide"
KEY = STATE / "device"
UNIT = "guiting-tide-reader.service"


def public_url(platform, value):
    """Never take an arbitrary host, login parameter, fragment or signed link off the VPS."""
    if not isinstance(value, str) or len(value) > 4096 or re.search(r"[\x00-\x20\\]", value):
        return ""
    try:
        url = urlsplit(value)
    except ValueError:
        return ""
    if url.scheme != "https":
        return ""
    if (
        platform == "x"
        and url.netloc in ("x.com", "twitter.com", "www.x.com", "www.twitter.com")
        and re.fullmatch(r"/(?:[A-Za-z0-9_]{1,15}|i/web)/status/[0-9]{1,25}/?", url.path)
    ):
        return "https://x.com" + url.path.rstrip("/")
    if platform == "xhs" and url.netloc in ("www.xiaohongshu.com", "xiaohongshu.com"):
        found = re.fullmatch(r"/(?:explore|discovery/item|search_result)/([0-9a-fA-F]{24})/?", url.path)
        if found:
            return "https://www.xiaohongshu.com/explore/" + found[1]
    return ""


def prose(value, cap):
    if not isinstance(value, str):
        return ""
    value = re.sub(r"(?i)(?:https?://|www\.|xsec_token\s*=|access_token\s*=)\S+", "", value[:5000])
    return " ".join(value.encode("utf-8", "replace").decode().split())[:cap]


def project(platform, raw, detail=False):
    if not isinstance(raw, dict):
        return None
    url = public_url(platform, raw.get("url"))
    text = prose(raw.get("text"), 1500 if detail else 300)
    title = prose(raw.get("title"), 120)
    if url and (text or title):
        return {"url": url, "title": title, "text": text}


class Reader:
    def __init__(self, twitter, red):
        self.twitter, self.red = twitter, red
        self.links = {}

    async def execute(self, job):
        action = job["action"]
        if action not in ACTIONS:
            raise ValueError("unsupported")
        platform, op = action.split("_")
        now = time.monotonic()
        self.links = {k: v for k, v in self.links.items() if v[0] > now}
        body = {"n": 4}
        if op == "search":
            topic = job["choice"]
            if not re.fullmatch(r"[一-鿿ぁ-ゟァ-ヿ]{2,12}|[A-Za-zÀ-ÖØ-öø-ÿ -]{2,48}", topic):
                raise ValueError("topic")
            body["query"] = topic
        if op == "read":
            url = job["choice"]
            if not public_url(platform, url) or url not in self.links:
                raise ValueError("expired")
            body = {"url": self.links[url][1], "n": 1}
        if platform == "x":
            ctx = await self.twitter.get_context()
            data = await self.twitter.READ_ACTIONS["read" if op == "read" else "feed"](ctx, body)
        else:
            async with self.red.lock:
                data = await self.red.read(op, body)
        if not data.get("ok"):
            return []
        if op == "read":
            obj = data.get("tweet" if platform == "x" else "note") or {}
            actual = obj.get("url") or data.get("url") or body["url"]
            if public_url(platform, actual) != url:
                return []
            item = project(
                platform,
                {
                    "url": url,
                    "title": obj.get("title"),
                    "text": obj.get("text") or obj.get("description"),
                },
                True,
            )
            return [item] if item else []
        rows = []
        for raw in (data.get("tweets" if platform == "x" else "items") or [])[:4]:
            item = project(platform, raw)
            if item:
                self.links[item["url"]] = (time.monotonic() + 165, raw["url"])
                rows.append(item)
        return rows

    async def tidy(self):
        now = time.monotonic()
        self.links = {k: v for k, v in self.links.items() if v[0] > now}
        if not self.links:
            async with self.red.lock:
                await self.red.close_list()
            async with self.twitter._browse_lock:
                await self.twitter._drop_browse_session_locked("guiting_idle")


def browser():
    # Never start another MCP server, load tunnel credentials, or touch its tab ledger.
    sys.path.insert(0, str(SOURCE))
    import server
    from xhs_runtime import Runtime

    path = SOURCE / "upstream/app.py"
    server.checked_source(path)
    os.environ["TW_CDP_URL"] = "http://127.0.0.1:9333"
    os.environ["TW_STATE_PATH"] = str(STATE / "tabs.json")
    spec = importlib.util.spec_from_file_location("tide_x", path)
    x = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(x)
    x.LOG_PATH = STATE / "actions.log"
    x.WRITE_ACTIONS.clear()
    x.READ_ACTIONS = {k: x.READ_ACTIONS[k] for k in ("feed", "read")}
    # The full reader tries to collect five extra replies. Sparse threads can
    # take a minute to scroll. This worker needs only the selected post.
    collect = x.collect_tweets

    async def collect_visible(page, n):
        if n > 4:
            sid = x._status_id(page.url)
            if sid:
                await x._raise_if_challenge(page)
                items = await page.evaluate(x.EXTRACT_JS)
                selected = [t for t in items if x._status_id(t.get("url")) == sid]
                if selected:
                    return selected[:1]
        return await collect(page, n)

    x.collect_tweets = collect_visible
    red = Runtime(x, asyncio.Lock())
    red.source.ACTIONS = {
        k: red.source.ACTIONS[k] for k in ("feed", "search", "read") if k in red.source.ACTIONS
    }
    return Reader(x, red)


class Direct(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def send(token, op, **kw):
    req = Request(
        BASE,
        data=json.dumps(dict(op=op, **kw), ensure_ascii=False).encode(),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
    )
    with build_opener(Direct).open(req, timeout=32) as res:
        result = json.loads(res.read(8193))
        if result.get("ok") is not True:
            raise ValueError("relay")
        return result


async def preflight():
    reader = browser()
    try:
        await asyncio.wait_for(reader.twitter.get_context(), 12)
    finally:
        await reader.twitter._shutdown()


async def run():
    device = KEY.read_text().strip()
    reader = browser()
    task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        await reader.twitter._start_sweeper()
        await reader.red.start()
        await poll(reader, device)
    except asyncio.CancelledError:
        return
    finally:
        await reader.red.stop()
        await reader.twitter._shutdown()


async def poll(reader, device):
    delay = 2
    while True:
        try:
            await asyncio.wait_for(reader.twitter.get_context(), 8)
            response = await asyncio.to_thread(send, device, "wait")
            job = response.get("job")
            if job:
                try:
                    rows = await asyncio.wait_for(reader.execute(job), 17)
                except Exception:  # noqa: BLE001 - never forward a browser exception
                    rows = []
                await asyncio.to_thread(send, device, "finish", id=job["id"], rows=rows)
            else:
                await reader.tidy()
            delay = 2
            continue
        except HTTPError as e:
            if e.code == 401:
                print("归汀配对已解除。")
                return
        except Exception as exc:  # noqa: BLE001 - isolate the remote browser
            print("浏览器暂不可用，稍后重连", type(exc).__name__, flush=True)
        await asyncio.sleep(delay)
        delay = min(60, delay * 2)


def install():
    if (
        os.getuid() == 0
        or not re.fullmatch(r"/home/[a-zA-Z0-9_-]+", str(HOME))
        or HOME.stat().st_uid != os.getuid()
    ):
        sys.exit("请用安装 X Reader 的普通账户运行。")
    python = SOURCE / "venv/bin/python"
    if not (python.is_file() and (SOURCE / "server.py").is_file()):
        sys.exit("未找到当前账户的 ~/x-mcp-private，未安装。")
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = STATE / "tide_reader.py"
    staged = STATE / "reader.new"
    staged.write_bytes(Path(__file__).read_bytes())
    subprocess.run([str(python), "-I", str(staged), "check"], check=True)
    unit = STATE / UNIT
    unit.write_text(f"""[Unit]
Description=Guiting read-only social browser
After=network-online.target x-mcp-private.service
[Service]
User={HOME.name}
WorkingDirectory={STATE}
ExecStart={python} -I {target} run
Restart=on-failure
RestartSec=30
UMask=0077
NoNewPrivileges=yes
[Install]
WantedBy=multi-user.target
""")

    def sudo(*args):
        subprocess.run(["sudo", *args], check=True)

    sudo("-v")
    code = getpass.getpass("归汀 → 潮间带 → 订阅 → 连接社交浏览器，输入一次性配对码（输入时隐藏）：").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{24}", code):
        sys.exit("配对码格式不正确。")
    device = secrets.token_urlsafe(32)
    try:
        send(code, "pair", device=device)
    except (ValueError, OSError, RuntimeError):
        sys.exit("未能配对，请检查网络或重新生成配对码。")
    staged.replace(target)
    temporary = STATE / "device.new"
    temporary.write_text(device)
    temporary.replace(KEY)
    sudo("install", "-m", "0644", str(unit), "/etc/systemd/system/" + UNIT)
    sudo("systemctl", "daemon-reload")
    sudo("systemctl", "enable", UNIT)
    sudo("systemctl", "restart", UNIT)
    print("已配对。请在归汀刷新订阅页，确认社交浏览器在线。")


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["run"]:
        asyncio.run(run())
    elif sys.argv[1:] == ["check"]:
        asyncio.run(preflight())
    elif sys.argv[1:] == ["install"]:
        install()
    else:
        sys.exit("Usage: tide_reader.py install")
