"""Outbound reader for the existing VPS X Reader installation. No HTTP listener.

Uses the installed blueberriely/ai-social-browser read actions through X Reader's
pinned X and Xiaohongshu adapters (ai-social-browser 44fc6b6b137d482ee32d071ccb122e3d43612f1e).
Its state and service are independent of the installed X Reader 1.4.19.
"""

from __future__ import annotations

import asyncio
import base64
import getpass
import importlib.util
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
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
X_STATES = (
    "video_only",
    "no_static_found",
    "image_not_loaded",
    "unverified",
    "timeout",
    "unavailable",
)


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
    hint = {}
    if platform == "x":
        if not detail and raw.get("photo_hint") is True:
            hint["photo_hint"] = True
        if detail and raw.get("image_status") in X_STATES:
            hint["image_status"] = raw["image_status"]
    if not title and not text and (hint.get("photo_hint") or raw.get("images") or raw.get("cover")):
        title = "图片帖"
    if url and (text or title):
        return {"url": url, "title": title, "text": text, **hint}


async def x_static(twitter, ctx, url, seconds=20):
    """Use the installed X Reader's own verified media path. Never sample video."""
    if not url or public_url("x", url) != url:
        return [], "unverified"
    try:
        async with asyncio.timeout(seconds):
            result = await twitter._tide_media(
                ctx,
                {
                    "url": url,
                    "frames": 0,
                    "video_index": 1,
                    "start_seconds": 0,
                    "interval_seconds": None,
                },
            )
        meta = result.structured_content
        if meta.get("code") in ("media_stage_timeout", "media_timeout"):
            return [], "timeout"
        if meta.get("code") in (
            "post_changed",
            "post_not_found",
            "ambiguous_post",
            "post_navigation_changed",
        ):
            return [], "unverified"
        if (
            meta.get("url") != url
            or meta.get("post_id") != url.rsplit("/", 1)[1]
            or meta.get("frames") != []
            or meta.get("requested_frame_count") != 0
        ):
            return [], "unavailable"
        photos = [block.data for block in result.content if block.type == "image"]
        if (
            photos
            and len(photos) <= 4
            and len(photos) == len(meta["images"]) == meta["captured_image_count"]
            and all(
                item.get("kind") == "image" and item.get("image_block_index") == index
                for index, item in enumerate(meta["images"])
            )
        ):
            return photos, "ready"
        if meta.get("observed_image_count") or meta.get("issues"):
            return [], "image_not_loaded"
        return [], "video_only" if meta.get("observed_video_count") else "no_static_found"
    except TimeoutError:
        return [], "timeout"
    except Exception:  # noqa: BLE001 - a failed media page cannot discard the verified text
        return [], "unavailable"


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
            canonical = public_url(platform, actual)
            # X can switch between a handle and i/web for the very same status.
            same_x = platform == "x" and canonical and canonical.rsplit("/", 1)[-1] == url.rsplit("/", 1)[-1]
            if canonical != url and not same_x:
                return []
            photos = obj.get("_tide_images") or []
            image_status = None
            if (
                platform == "x"
                and not photos
                and not obj.get("_stop_media")
                and public_url("x", obj.get("url")) == canonical
            ):
                # X can reuse an article whose images were blocked in the feed.
                # Use a fresh media page only after the original card was opened.
                left = 27 - (time.monotonic() - now)
                if left >= 1:
                    photos, image_status = await x_static(self.twitter, ctx, url, min(21, left))
                else:
                    image_status = "timeout"
            item = project(
                platform,
                {
                    "url": url,
                    "title": obj.get("title"),
                    "text": obj.get("text") or obj.get("description"),
                    "images": photos,
                    "image_status": image_status,
                },
                True,
            )
            if item and photos:
                item["images"] = photos
            return [item] if item else []
        rows = []
        for raw in (data.get("tweets" if platform == "x" else "items") or [])[:4]:
            item = project(platform, raw)
            if item:
                self.links[item["url"]] = (time.monotonic() + 300, raw["url"])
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


def attach_photos(x, red):
    """Collect from the already opened, verified detail, before restoring/closing it."""
    import media_actions as tw
    import xhs_media as xm

    configure = x._configure_page_resources
    x._tide_media = tw.install_media_actions(x)
    x_detail = x._extract_tweet_detail
    red_detail = red.wait_detail

    async def configure_page(page, block_images=True):
        if not block_images and not hasattr(page, "_tide_images"):
            page._tide_images = (tw.PageImages(page), xm.Images(page))
        await configure(page, block_images=block_images)

    def append(images, blob):
        if 0 < len(blob) <= 600_000 and len(images) < 4:
            images.append(base64.b64encode(blob).decode("ascii"))

    async def read_loaded(source, info):
        # A cache hit may not emit a new response. Capture only the exact,
        # visible and verified element in this case, never a full browser page.
        try:
            return await asyncio.wait_for(source.read(info), timeout=1.4)
        except (TimeoutError, tw.MediaStop) as err:
            if isinstance(err, tw.MediaStop) and err.code not in (
                "image_not_loaded",
                "image_size_limit",
            ):
                raise
            raise tw.MediaStop("image_not_loaded", "no local response") from err

    async def photo(page, el, source, observer, info):
        try:
            blob, _ = await read_loaded(observer, info)
        except tw.MediaStop as err:
            if err.code != "image_not_loaded":
                raise
            blob = await xm.capture_image(page, el, source)
        return blob

    async def x_photos(page, sid, images):
        root = await tw.find_article(page, sid, timeout=1.0)

        async def check():
            await x._raise_if_challenge(page)
            return x._status_id(public_url("x", page.url)) == sid and await root.evaluate(tw.IDENTITY_JS, sid)

        if not await check():
            return
        rows = await tw.collect_elements(root, sid, "img")
        if not rows:
            await asyncio.sleep(0.35)
            rows = await tw.collect_elements(root, sid, "img")
        for el, info in rows[:4]:
            src = tw.image_url(info.get("source_url"))
            if not src or not await check():
                continue
            try:
                blob = await photo(page, el, src, page._tide_images[0], info)
                current = await el.evaluate(tw.MEDIA_JS, sid)
                if current and current.get("source_url") == src and await check():
                    append(images, blob)
            except tw.MediaStop:
                continue

    async def x_read(page, sid, n):
        result = await x_detail(page, sid, n)
        obj = result.get("tweet") or {}
        if result.get("ok") and x._status_id(obj.get("url")) == sid:
            images = []
            try:
                async with asyncio.timeout(5):
                    await x_photos(page, sid, images)
            except x.ChallengeDetected:
                obj["_stop_media"] = True
                images.clear()
            except Exception:  # noqa: BLE001, S110 - a partially loaded article can still have valid text
                pass
            obj["_tide_images"] = images
        return result

    async def red_photos(page, sid, images):
        root = await red.find_root(page, sid)
        try:
            carousel = await xm.Carousel.find(red, page, root, sid)
            observer = page._tide_images[1]
            if carousel:

                class Loaded:
                    async def read(self, source):
                        return await read_loaded(observer, source)

                try:
                    await xm.read_carousel_images(
                        carousel,
                        Loaded(),
                        {"image_offset": 0, "max_images": 4},
                        {},
                        [],
                        lambda blob, _: append(images, blob),
                    )
                finally:
                    await carousel.slider.dispose()
                return
            for el, info in (await xm.collect(root))[:4]:
                src = xm.asset_url(info.get("source_url"))
                if not src:
                    continue
                try:
                    await xm.assert_media_root(red, page, root, sid)
                    blob = await photo(page, el, src, observer, src)
                    await xm.assert_media_root(red, page, root, sid)
                    if await el.evaluate(
                        "(el,[root,url])=>el.isConnected&&root.contains(el)&&(el.currentSrc||el.src)===url",
                        [root, src],
                    ):
                        append(images, blob)
                except tw.MediaStop:
                    continue
                finally:
                    await el.dispose()
        finally:
            await root.dispose()

    async def read_note(page, root, sid, n, **kwargs):
        detail, comments = await red_detail(page, root, sid, n, **kwargs)
        if detail.get("found") and detail.get("note"):
            images = []
            with suppress(Exception):
                async with asyncio.timeout(9):
                    await red_photos(page, sid, images)
            detail["note"]["_tide_images"] = images
        return detail, comments

    x._configure_page_resources = configure_page
    x._extract_tweet_detail = x_read
    red.wait_detail = read_note


def browser(state=None):
    # Never start another MCP server, load tunnel credentials, or touch its tab ledger.
    sys.path.insert(0, str(SOURCE))
    import server
    from xhs_runtime import Runtime

    path = SOURCE / "upstream/app.py"
    server.checked_source(path)
    os.environ["TW_CDP_URL"] = "http://127.0.0.1:9333"
    state = state or STATE
    os.environ["TW_STATE_PATH"] = str(state / "tabs.json")
    spec = importlib.util.spec_from_file_location("tide_x", path)
    x = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(x)
    x.LOG_PATH = state / "actions.log"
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
        items = await collect(page, n)
        if n <= 4:
            # A feed may have disabled image loads but still show /photo/ links.
            # Keep the hint separate from actual bytes and ignore quoted links.
            with suppress(Exception):
                links = await page.evaluate("""() => Array.from(
                    document.querySelectorAll('article[data-testid="tweet"] a[href*="/photo/"]'),
                    a => a.closest('[data-testid="quoteTweet"],[data-testid="card.wrapper"]') ? '' : a.href
                )""")
                ids = {
                    x._status_id(public_url("x", re.sub(r"/photo/[1-4]/?$", "", link)))
                    for link in links
                    if isinstance(link, str)
                }
                for item in items:
                    sid = x._status_id(item.get("url"))
                    if sid and sid in ids:
                        item["photo_hint"] = True
        return items

    x.collect_tweets = collect_visible
    red = Runtime(x, asyncio.Lock())
    red.source.ACTIONS = {
        k: red.source.ACTIONS[k] for k in ("feed", "search", "read") if k in red.source.ACTIONS
    }
    attach_photos(x, red)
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


async def check_x(url):
    """Optional local, owner-invoked check. No feed, history, model or social writes."""
    if not url or public_url("x", url) != url:
        sys.exit("请用公开 X 帖子的完整链接验证。")
    with tempfile.TemporaryDirectory() as folder:
        reader = browser(Path(folder))
        try:
            ctx = await asyncio.wait_for(reader.twitter.get_context(), 12)
            photos, state = await x_static(reader.twitter, ctx, url, 28)
            if not photos:
                print("X 静态图验证未取到图片", state)
                return
            receipt = await asyncio.to_thread(send, KEY.read_text().strip(), "check_x", images=photos)
            print(f"X 静态图验证 · 浏览器取到 {len(photos)} 张，归汀解码 {receipt['count']} 张。")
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
            response = await asyncio.to_thread(send, device, "wait", visual=3)
            job = response.get("job")
            if job:
                try:
                    rows = await asyncio.wait_for(
                        reader.execute(job),
                        30 if job["action"].endswith("_read") else 17,
                    )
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


def install(*, upgrade=False, verify_url=None):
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

    if upgrade:
        if (
            not target.is_file()
            or not KEY.is_file()
            or not re.fullmatch(r"[a-zA-Z0-9_-]{43}", KEY.read_text().strip())
        ):
            sys.exit("未找到已配对的浏览器，请先在归汀配对。")
        sudo("-v")
        backup = STATE / "reader.previous"
        backup.write_bytes(target.read_bytes())
        staged.replace(target)
        try:
            sudo("systemctl", "restart", UNIT)
            time.sleep(2)
            sudo("systemctl", "is-active", "--quiet", UNIT)
        except subprocess.CalledProcessError:
            backup.replace(target)
            sudo("systemctl", "restart", UNIT)
            sys.exit("升级未成功，已恢复旧版。")
        print("已更新图文阅读，保留原配对。稍后刷新潮间带的订阅页即可。")
        if verify_url:
            try:
                subprocess.run(
                    [str(python), "-I", str(target), "check-x", verify_url],
                    check=True,
                    timeout=85,
                    stderr=subprocess.DEVNULL,
                )
            except subprocess.SubprocessError:
                print("读取器已升级。这次图片验证未完成。")
        return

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
    elif sys.argv[1:] == ["upgrade"]:
        install(upgrade=True)
    elif (
        len(sys.argv) == 3 and sys.argv[1] == "upgrade" and public_url("x", sys.argv[2]) == sys.argv[2] != ""
    ):
        install(upgrade=True, verify_url=sys.argv[2])
    elif len(sys.argv) == 3 and sys.argv[1] == "check-x":
        asyncio.run(check_x(sys.argv[2]))
    else:
        sys.exit("Usage: tide_reader.py install|upgrade [public X post URL]|check-x URL")
