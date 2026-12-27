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
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

BASE = "https://api.ouoalways.com/relay/app/engawa/browser"
ACTIONS = ("x_feed", "x_search", "x_read", "xhs_feed", "xhs_search", "xhs_read")
HOME = Path.home()
SOURCE = HOME / "x-mcp-private"
STATE = HOME / ".local/share/guiting-tide"
KEY = STATE / "device"
UNIT = "guiting-tide-reader.service"
DIRECTORY = ("x_users", "xhs_users", "x_profile", "xhs_profile", "x_following", "xhs_following")
DETAILS = ("x_read", "xhs_read", "xhs_more", "x_more")
INTENTS = ("x_like", "x_reply", "x_follow", "xhs_like", "xhs_comment", "xhs_follow")
EXTENDED = DIRECTORY + ("xhs_more", "x_more")
ACTIONS = ACTIONS + EXTENDED
RESERVED = frozenset(
    [
        "i",
        "home",
        "explore",
        "messages",
        "settings",
        "notifications",
        "compose",
        "search",
        "login",
        "logout",
        "signup",
        "intent",
        "share",
        "groups",
        "about",
        "help",
        "tos",
        "privacy",
        "account",
    ]
)


def public_keyword(value):
    # A plain query is entered only into the requested site's public search.
    return bool(
        isinstance(value, str)
        and 1 <= len(value) <= 150
        and value == value.strip()
        and not re.search(
            r"(?i)[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]|://|www\.|[\w.+-]+@[\w.-]+\.|(?:token|session|cookie|password|secret|api[_-]?key)\s*[:=]|(?:sk|ghp)[_-][\w-]{12,}",
            value,
        )
    )


def profile_url(site, value):
    if not isinstance(value, str) or not value or len(value) > 4096 or re.search(r"[\s\\\x00-\x1f]", value):
        return ""
    if site == "x" and re.fullmatch(r"@?[A-Za-z0-9_]{1,15}", value):
        value = "https://x.com/" + value.lstrip("@")
    if site == "xhs" and re.fullmatch("[0-9a-fA-F]{24}", value):
        value = "https://www.xiaohongshu.com/user/profile/" + value
    try:
        u = urlsplit(value)
    except ValueError:
        return ""
    if u.scheme != "https":
        return ""
    if site == "x" and u.netloc in ("x.com", "www.x.com", "twitter.com", "www.twitter.com"):
        match = re.fullmatch(r"/([a-zA-Z0-9_]{1,15})/?", u.path)
        if match and match[1].lower() not in RESERVED:
            return "https://x.com/" + match[1].lower()
    if site == "xhs" and u.netloc in ("xiaohongshu.com", "www.xiaohongshu.com"):
        match = re.fullmatch("/user/profile/([a-fA-F0-9]{24})/?", u.path)
        if match:
            return "https://www.xiaohongshu.com/user/profile/" + match[1].lower()
    return ""


def valid_intent(action, url, comment):
    if action not in INTENTS or not isinstance(url, str) or not url or not isinstance(comment, str):
        return False
    site, op = action.split("_")
    if (profile_url if op == "follow" else public_url)(site, url) != url:
        return False
    if op not in ("reply", "comment"):
        return comment == ""
    return bool(
        comment
        and comment == comment.strip()
        and len(comment) <= (280 if site == "x" else 500)
        and not re.search(r"[\x00-\x09\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]", comment)
    )


def person(site, raw):
    if not isinstance(raw, dict):
        return None
    url = profile_url(site, raw.get("url"))
    if not url:
        return None
    return {
        "kind": "user",
        "url": url,
        "title": prose(raw.get("title"), 96) or url.rsplit("/", 1)[1],
        "text": prose(raw.get("text"), 350),
    }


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
    if platform == "xhs" and (author := profile_url(platform, raw.get("author_profile"))):
        hint["author_profile"] = author
    if platform == "x":
        if not detail and raw.get("photo_hint") is True:
            hint["photo_hint"] = True
        if detail and raw.get("image_status") in X_STATES:
            hint["image_status"] = raw["image_status"]
    if not title and not text and (hint.get("photo_hint") or raw.get("images") or raw.get("cover")):
        title = "图片帖"
    if detail:
        next_offset = raw.get("next_offset")
        if type(next_offset) is int and next_offset > 0 and not next_offset % 4:
            hint["next_offset"] = next_offset
    if url and (text or title):
        return {"url": url, "title": title, "text": text, **hint}


async def x_static(twitter, ctx, url, seconds=20, *, progress=None):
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
            if progress is not None and len(photos) == 4 and meta.get("observed_image_count", 0) > 4:
                progress["_tide_next"] = 4
            return photos, "ready"
        if meta.get("observed_image_count") or meta.get("issues"):
            return [], "image_not_loaded"
        return [], "video_only" if meta.get("observed_video_count") else "no_static_found"
    except TimeoutError:
        return [], "timeout"
    except Exception:  # noqa: BLE001 - a failed media page cannot discard the verified text
        return [], "unavailable"


async def one(locator, timeout=6500):
    await locator.first.wait_for(state="visible", timeout=timeout)
    if await locator.count() != 1:
        raise ValueError("ambiguous control")
    return locator.first


def linked(reader, url):
    expiry, actual = reader.links.get(url, (0, url))
    return actual if expiry > time.monotonic() else url


def save_user(reader, site, raw):
    result = person(site, raw)
    if result and site == "xhs" and raw["url"].startswith("https://"):
        reader.links[result["url"]] = (time.monotonic() + 86400, raw["url"])
    return result


async def site_guard(reader, site, page, target=None):
    if site == "x":
        await reader.twitter._raise_if_challenge(page)
        if urlsplit(page.url).netloc not in (
            "x.com",
            "www.x.com",
        ) or not await reader.twitter.check_logged_in(page):
            raise ValueError("unavailable")
    else:
        await reader.red.guard(page)
    if target and profile_url(site, page.url) != target:
        raise ValueError("profile changed")


async def open_page(reader, site, ctx):
    return await reader.twitter.new_page(ctx) if site == "x" else await reader.red.new_page()


async def load_page(reader, site, page, url):
    await (reader.twitter.goto if site == "x" else reader.red.goto)(page, url)
    await site_guard(reader, site, page)


async def account_profile(reader, site, page):
    if site == "x":
        await load_page(reader, site, page, "https://x.com/home")
        selector = 'a[data-testid="AppTabBar_Profile_Link"]:visible'
    else:
        await load_page(reader, site, page, "https://www.xiaohongshu.com/explore")
        selector = '.side-bar a[href*="/user/profile/"]:visible, .sidebar a[href*="/user/profile/"]:visible, a[data-testid="my-profile"]:visible, header .user a[href*="/user/profile/"]:visible'
    link = await one(page.locator(selector))
    target = await link.evaluate("a=>a.href")
    if not profile_url(site, target):
        raise ValueError("unknown account")
    return target


async def directory(reader, site, op, choice):
    """Read only the visible people/results UI. Never infer a hidden list from other sources."""
    import xhs_search

    ctx = await reader.twitter.get_context()
    p = await open_page(reader, site, ctx)
    try:
        raw, page_no = choice.rsplit("#", 1)
        page_no = int(page_no)
        if page_no < 1:
            raise ValueError("page")
        if op == "users":
            if not public_keyword(raw):
                raise ValueError("query")
            if site == "x":
                await load_page(
                    reader,
                    site,
                    p,
                    "https://x.com/search?" + urlencode({"q": raw, "src": "typed_query", "f": "user"}),
                )
            else:
                await load_page(reader, site, p, xhs_search.search_url(raw))
                tab = await one(
                    p.locator(
                        '[role="tab"]:visible,.filter-item:visible,.channel:visible,.tab-item:visible,.tabs-list > div:visible,.search-filter > div:visible,.search-layout .tabs > div:visible'
                    ).filter(has_text=re.compile(r"^\s*用户\s*$"))
                )
                await tab.click(timeout=5000)
        else:
            if raw and profile_url(site, raw) != raw:
                raise ValueError("profile")
            target = linked(reader, raw) if raw else await account_profile(reader, site, p)
            if site == "x":
                await load_page(reader, site, p, profile_url(site, target) + "/following")
            else:
                await load_page(reader, site, p, target)
                await site_guard(reader, site, p, profile_url(site, target))
                # Only the profile's numeric count, never the Follow button.
                count = p.locator(
                    ".user-interactions .shows:visible,.user-interactions .label:visible"
                ).filter(has_text=re.compile(r"^\s*关注\s*$"))
                label = await one(count)
                if not await label.evaluate("""el=>!el.closest('button,[role=button].follow-button') &&
                    !!el.parentElement.querySelector('.count')"""):
                    raise ValueError("count missing")
                await label.click(timeout=4000)
        if site == "x":
            selector = 'main [data-testid="primaryColumn"] [data-testid="UserCell"]'
        elif op == "users":
            selector = '.user-item, .user-card, .user-list-item, .user-info-item, [data-testid="user-card"], .search-user-list .item'
        else:
            selector = '.follow-list .user-item, .follow-list .user-card, .follow-list .user, .follow-container .user-item, [role="dialog"] .user-item, .user-follow-list .item, .follow-list .item'

        async def guard():
            await site_guard(reader, site, p)
            u = urlsplit(p.url)
            if op == "users":
                if site == "xhs":
                    await xhs_search.assert_result(reader.red, p, raw)
                elif (
                    u.path != "/search"
                    or parse_qs(u.query).get("q") != [raw]
                    or parse_qs(u.query).get("f") != ["user"]
                ):
                    raise ValueError("query changed")
            elif (
                (
                    site == "x"
                    and u.path.rstrip("/").lower() != urlsplit(profile_url(site, target)).path + "/following"
                )
                or site == "xhs"
                and profile_url(site, p.url) != profile_url(site, target)
            ):
                raise ValueError("profile changed")

        cells = p.locator(selector).filter(visible=True)
        await cells.first.wait_for(timeout=9000)
        rows = {}
        while len(rows) < page_no * 12:
            await guard()
            snap = await cells.evaluate_all("""es=>es.filter(e=>!e.closest('article,.note-item,aside')).map(e=>{
                const a=e.querySelector('a[href*="/user/profile/"],a[href^="/"]:not([href*="/status/"]),a[href^="https://x.com/"]');
                return {url:a?.href,title:(e.querySelector('.user-name,.name,.nickname,[data-testid="UserName"]')||a)?.innerText,
                    text:e.innerText?.slice(0,450)}
            })""")
            await guard()
            before = len(rows)
            for entry in snap:
                item = save_user(reader, site, entry)
                if item:
                    rows[item["url"]] = item
            if len(rows) == before or len(rows) >= page_no * 12:
                break
            await cells.last.evaluate("el=>el.scrollIntoView({block:'end'})")
            await asyncio.sleep(0.8)
        return list(rows.values())[(page_no - 1) * 12 : page_no * 12]
    finally:
        await reader.twitter._close_owned_page(p)


async def profile(reader, site, url):
    if not url or profile_url(site, url) != url:
        raise ValueError("invalid profile")
    if site == "x":
        ctx = await reader.twitter.get_context()
        page = await reader.twitter.new_page(ctx)
        try:
            await load_page(reader, site, page, url)
            area = page.locator('[data-testid="primaryColumn"]')
            await area.locator('[data-testid="UserName"]').first.wait_for(timeout=8500)
            await site_guard(reader, site, page, url)
            name = await area.locator('[data-testid="UserName"]').first.inner_text()
            bio = area.locator('[data-testid="UserDescription"]')
            about = await bio.first.inner_text() if await bio.count() else ""
            with suppress(Exception):
                await page.locator('article[data-testid="tweet"]').first.wait_for(timeout=4500)
            posts = await page.evaluate(reader.twitter.EXTRACT_JS)
            await site_guard(reader, site, page, url)
        finally:
            await reader.twitter._close_owned_page(page)
    else:
        async with reader.red.lock:
            raw = await reader.red.read("profile", {"url": linked(reader, url), "n": 10})
        info = raw.get("profile") or {}
        if not raw.get("ok") or profile_url(site, info.get("url")) != url:
            return []
        name, about, posts = info.get("nickname"), info.get("description"), raw.get("items", [])
    rows = [person(site, {"url": url, "title": name, "text": about})]
    for post in posts[:10]:
        item = project(site, post)
        if item:
            reader.links[item["url"]] = (time.monotonic() + 86400, post["url"])
            rows.append(item)
    return rows


async def follow(reader, site, target):
    ctx = await reader.twitter.get_context()
    page = await open_page(reader, site, ctx)
    clicked = False
    try:
        await load_page(reader, site, page, linked(reader, target))

        async def control():
            await site_guard(reader, site, page, target)
            if site == "x":
                hdr = await one(
                    page.locator('[data-testid="primaryColumn"] [data-testid="UserName"]:visible').first
                )
                handle = target.rsplit("/", 1)[-1]
                if not re.search(r"@" + re.escape(handle) + r"(?!\w)", await hdr.inner_text(), re.IGNORECASE):
                    raise ValueError("profile changed")
                buttons = page.locator(
                    '[data-testid="primaryColumn"] button:not(article *,aside *,[data-testid="UserCell"] *):is([data-testid$="-follow"],[data-testid$="-unfollow"],[data-testid$="-pending"]):visible'
                )
                button = await one(buttons)
                if await button.evaluate("el=>!!el.closest('article,aside,[data-testid=UserCell]')"):
                    raise ValueError("nested")
                key = await button.get_attribute("data-testid")
                if not re.fullmatch(r"\d+-(?:follow|unfollow|pending)", key or ""):
                    raise ValueError("control")
                return button, key.endswith("-follow")
            scope = page.locator('.user-info, #userPageContainer .user-info, [data-testid="profile-header"]')
            button = await one(
                scope.locator('button:visible,[role="button"]:visible,.follow-button:visible').filter(
                    has_text=re.compile(
                        r"^\s*(?:\+?\s*关注|已关注|互相关注|已申请|Follow|Following|Requested)\s*$",
                        re.IGNORECASE,
                    )
                )
            )
            if await button.evaluate(
                "el=>!!el.closest('.user-interactions,.note-item,.user-card,.comment-item')"
            ):
                raise ValueError("nested")
            text = (await button.inner_text()).strip().lstrip("+").strip().lower()
            return button, text in ("关注", "follow")

        button, can = await control()
        if not can:
            return "already"
        await site_guard(reader, site, page, target)
        # Pin the concrete node. Never reselect a button that changed to unfollow.
        node = await button.element_handle()
        if not await node.evaluate(
            """(el,x)=>el.isConnected && (x ? /^\\d+-follow$/.test(el.dataset.testid||'') :
             /^\\+?\\s*(关注|Follow)$/i.test(el.innerText.trim()))""",
            site == "x",
        ):
            return "unavailable"
        clicked = True
        await node.click(timeout=4500)
        await asyncio.sleep(1.4)
        await page.reload(wait_until="domcontentloaded", timeout=14500)
        _, can = await control()
        return "uncertain" if can else "confirmed"
    except Exception:  # noqa: BLE001 - external browser errors after a click must never trigger a retry
        return "uncertain" if clicked else "unavailable"
    finally:
        await reader.twitter._close_owned_page(page)


async def visible_node(root, selector):
    visible = [n for n in await root.query_selector_all(selector) if await n.is_visible()]
    if len(visible) != 1:
        raise ValueError("ambiguous")
    return visible[0]


async def red_comment(reader, url, text):
    red = reader.red
    page = None
    clicked = False
    try:
        page, root, sid = await red.open_note(linked(reader, url))
        await red.assert_note(page, root, sid)
        if sid != url.rsplit("/", 1)[-1]:
            return "unavailable"

        async def own_comments(root):
            return await root.evaluate(
                """(root,text)=>{
              const myself=[...document.querySelectorAll('.side-bar a[href*="/user/profile/"],.sidebar a[href*="/user/profile/"],a[data-testid="my-profile"]')]
                .map(a=>a.pathname).filter(v=>/^\\/user\\/profile\\/[a-f0-9]{24}$/i.test(v));
              if(new Set(myself).size!==1)return null;
              return [...root.querySelectorAll('.comment-item:not(.comment-item-sub)')].filter(item=>{
                  const author=item.querySelector('a[href*="/user/profile/"]');
                  const msg=item.querySelector('.content .note-text,.comment-inner-container .note-text');
                  return author?.pathname===myself[0] && msg?.innerText.trim()===text;
              }).length
            }""",
                text,
            )

        before = await own_comments(root)
        if before:
            return "already"
        editor = await visible_node(
            root,
            '.interact-container [contenteditable="true"],.interact-container textarea,.comment-input [contenteditable="true"],#content-textarea',
        )

        async def clean_editor(expected):
            await red.assert_note(page, root, sid)
            return await editor.evaluate(
                """(el,[root,text])=>el.isConnected && root.contains(el)
               && !el.closest('.comment-item,.reply-input') && !root.querySelector('.reply-target,.reply-user,.reply-info')
               && !/回复|Reply/i.test([el.placeholder,el.dataset.placeholder,el.getAttribute('aria-label')].join(' '))
               && (el.value??el.innerText).trim()===text""",
                [root, expected],
            )

        if not await clean_editor(""):
            return "unavailable"
        await editor.fill(text, timeout=4500)
        if not await clean_editor(text):
            return "unavailable"
        submit = await visible_node(
            root,
            '.interact-container button.submit,.interact-container .submit button,.interact-container button.send-btn,.comment-input button.submit,[data-testid="submit-comment"]',
        )
        if not await submit.evaluate(
            """(el,root)=>root.contains(el)&&!el.closest('.comment-item')
            &&/^(发送|发布|Send|Post)$/i.test(el.innerText.trim())""",
            root,
        ):
            return "unavailable"
        if not await clean_editor(text):
            return "unavailable"
        clicked = True
        await submit.click(timeout=4500)
        await asyncio.sleep(1.4)
        await page.reload(wait_until="domcontentloaded", timeout=15000)
        root = await red.find_root(page, sid)
        for _ in range(6):
            await red.assert_note(page, root, sid)
            if (await own_comments(root)) == 1 and before == 0:
                return "confirmed"
            await asyncio.sleep(0.55)
        return "uncertain"
    except Exception:  # noqa: BLE001 - lost result may already have been published
        return "uncertain" if clicked else "unavailable"
    finally:
        if page is not None:
            await reader.twitter._close_owned_page(page)


async def approved_action(reader, intent):
    if (
        not isinstance(intent, dict)
        or set(intent) != {"action", "url", "comment"}
        or not valid_intent(**intent)
    ):
        return "unavailable"
    site, kind = intent["action"].split("_")
    url, comment = intent["url"], intent["comment"]
    if kind == "follow":
        return await follow(reader, site, url)
    if site == "x":
        body = {"url": url}
        if kind == "reply":
            body["text"] = comment
        data = await reader.twitter._tide_approved[kind](await reader.twitter.get_context(), body)
    else:
        async with reader.red.lock:
            if kind == "comment":
                return await red_comment(reader, url, comment)
            from xhs_writes import toggle

            data = await toggle(reader.red, {"url": linked(reader, url), "enabled": True}, "like")
    if data.get("outcome") == "confirmed" and data.get("ok"):
        return "already" if data.get("changed") is False else "confirmed"
    return "unavailable" if data.get("changed") is False else "uncertain"


async def interact(reader, device, ticket):
    # The relay consumes the specific owner's approval before returning the target.
    receipt = await asyncio.to_thread(send, device, "begin", id=ticket)
    try:
        async with asyncio.timeout(70):
            state = await approved_action(reader, receipt["intent"])
    except Exception:  # noqa: BLE001 - do not replay an approved external action
        state = "uncertain"
    await asyncio.to_thread(send, device, "receipt", id=ticket, state=state)


class Reader:
    def __init__(self, twitter, red):
        self.twitter, self.red = twitter, red
        self.links = {}
        self.last_use = 0

    async def execute(self, job):
        action = job["action"]
        if action not in ACTIONS:
            raise ValueError("unsupported")
        platform, op = action.split("_")
        now = time.monotonic()
        self.last_use = now
        self.links = {k: v for k, v in self.links.items() if v[0] > now}
        body = {"n": 4}
        offset = 0
        if op == "profile":
            return await profile(self, platform, job["choice"])
        if op in ("users", "following"):
            return await directory(self, platform, op, job["choice"])
        if op == "search":
            topic = job["choice"]
            if not public_keyword(topic):
                raise ValueError("topic")
            body["query"] = topic
        if op in ("read", "more"):
            url = job["choice"]
            if op == "more":
                url, num = url.rsplit("#", 1)
                offset = int(num)
                if offset <= 0 or offset % 4:
                    raise ValueError("offset")
                op = "read"
            if not public_url(platform, url) or url not in self.links:
                raise ValueError("expired")
            body = {"url": self.links[url][1], "n": 1}
        if platform == "x":
            ctx = await self.twitter.get_context()
            if offset:
                return await self.twitter._tide_more(ctx, url, offset)
            data = await self.twitter.READ_ACTIONS["read" if op == "read" else "feed"](ctx, body)
        else:
            async with self.red.lock:
                self.red._tide_offset = offset
                try:
                    data = await self.red.read(op, body)
                finally:
                    self.red._tide_offset = 0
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
                    photos, image_status = await x_static(self.twitter, ctx, url, min(21, left), progress=obj)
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
                    "next_offset": obj.get("_tide_next"),
                },
                True,
            )
            if item and photos:
                item["images"] = photos
            if item and platform == "xhs" and isinstance(obj.get("author"), dict):
                author = obj["author"]
                info = save_user(self, platform, {"url": author.get("url"), "title": author.get("nickname")})
                if info:
                    item["author_profile"] = info["url"]
            return [item] if item else []
        rows = []
        for raw in (data.get("tweets" if platform == "x" else "items") or [])[:4]:
            item = project(platform, raw)
            if item:
                self.links[item["url"]] = (time.monotonic() + 86400, raw["url"])
                if platform == "xhs":
                    author = save_user(
                        self, platform, {"url": raw.get("author_url"), "title": raw.get("author")}
                    )
                    if author:
                        item["author_profile"] = author["url"]
                rows.append(item)
        return rows

    async def tidy(self):
        now = time.monotonic()
        self.links = {k: v for k, v in self.links.items() if v[0] > now}
        if self.last_use and now - self.last_use >= 300:
            self.last_use = 0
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

    async def x_photos(page, sid, images, offset=0):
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
        for el, info in rows[offset : offset + 4]:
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

        if len(images) == 4 and len(rows) > offset + 4:
            return offset + 4
        return None

    async def x_more(ctx, url, offset):
        # Open only the same verified post. The upstream media tool returns
        # its first four photos; never replay those as a later batch.
        sid = x._status_id(url)
        page = await x.new_page(ctx, block_images=False)
        try:
            await page.add_init_script(tw.MUTE_JS)
            await page.unroute("**/*")
            await x.goto(page, url)
            if await x.wait_tweets(page):
                return []
            root = await tw.find_article(page, sid)
            await root.scroll_into_view_if_needed(timeout=4000)
            photos = []
            next_offset = await x_photos(page, sid, photos, offset)
            if not photos:
                return []
            row = {"url": url, "title": "续看配图", "images": photos}
            if next_offset:
                row["next_offset"] = next_offset
            return [row]
        finally:
            await x._close_owned_page(page)

    async def x_read(page, sid, n):
        result = await x_detail(page, sid, n)
        obj = result.get("tweet") or {}
        if result.get("ok") and x._status_id(obj.get("url")) == sid:
            images = []
            try:
                async with asyncio.timeout(5):
                    obj["_tide_next"] = await x_photos(page, sid, images)
            except x.ChallengeDetected:
                obj["_stop_media"] = True
                images.clear()
            except Exception:  # noqa: BLE001, S110 - a partially loaded article can still have valid text
                pass
            obj["_tide_images"] = images
        return result

    async def red_photos(page, sid, images, meta):
        offset = getattr(red, "_tide_offset", 0)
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
                        {"image_offset": offset, "max_images": 4},
                        meta,
                        [],
                        lambda blob, _: append(images, blob),
                    )
                finally:
                    await carousel.slider.dispose()
                return
            elements = await xm.collect(root)
            meta["observed_image_count"] = len(elements)
            for el, info in elements[offset : offset + 4]:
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
            meta = {}
            offset = getattr(red, "_tide_offset", 0)
            with suppress(Exception):
                async with asyncio.timeout(23 if offset else 10):
                    await red_photos(page, sid, images, meta)
            if len(images) == 4 and meta.get("observed_image_count", 0) > offset + 4:
                detail["note"]["_tide_next"] = offset + 4
            detail["note"]["_tide_images"] = images
        return detail, comments

    x._configure_page_resources = configure_page
    x._extract_tweet_detail = x_read
    x._tide_more = x_more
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
    from write_guards import install_write_guards

    guarded = install_write_guards(x)
    x._tide_approved = {k: guarded[k] for k in ("like", "reply")}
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
        k: red.source.ACTIONS[k] for k in ("feed", "search", "read", "profile") if k in red.source.ACTIONS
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
            response = await asyncio.to_thread(send, device, "wait", visual=4)
            job = response.get("job")
            if job and job.get("action") == "interaction":
                await interact(reader, device, job["id"])
            elif job:
                try:
                    rows = await asyncio.wait_for(
                        reader.execute(job),
                        35 if job["action"] in DETAILS + DIRECTORY else 25,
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
Description=Guiting social browser (owner-approved interactions)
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
        print("已升级潮间带，保留原配对。稍后刷新「订阅」页。互动只在归汀逐条确认后执行。")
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
