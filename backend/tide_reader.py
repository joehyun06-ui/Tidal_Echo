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
READER_VERSION = 9
SOCIAL_VERSIONS = (4, 5, 6, 7, 8, 9)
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


# Return only these bounded codes to the relay. Browser exceptions can contain
# signed URLs, selectors and details of the account.
READ_ERRORS = frozenset(
    {
        "timeout",
        "browser_busy",
        "unavailable",
        "login_required",
        "challenge",
        "wrong_target",
        "card_not_found",
        "note_changed",
        "note_404",
        "ambiguous_note",
        "note_unavailable",
        "detail_not_ready",
        "short_link_failed",
        "short_link_unresolved",
        "profile_link_required",
        "profile_unavailable",
        "user_search_unavailable",
        "no_visible_matches",
        "following_not_visible",
        "following_count_unavailable",
        "following_links_unavailable",
        "following_private",
        "following_app_required",
        "user_page_not_loaded",
        "account_unavailable",
        "page_unavailable",
        "expired_reference",
        "http_error",
        "navigation_changed",
        "navigation_failed",
        "search_query_changed",
        "search_cards_unreadable",
        "search_result_not_ready",
        "search_navigation_changed",
    }
)
IMAGE_STATES = frozenset(X_STATES) | {
    "unreported",
    "transfer_failed",
    "decode_failed",
    "image_http_error",
    "image_size_limit",
    "image_not_loaded",
    "carousel_ambiguous",
    "carousel_changed",
    "carousel_next_unavailable",
    "carousel_not_advanced",
    "carousel_image_changed",
    "carousel_position_changed",
    "image_host_unverified",
    "live_preview_unavailable",
    "partial",
    "note_changed",
    "note_404",
    "image_capture_failed",
    "challenge",
    "login_required",
    "ambiguous_note",
}


RETRY_IMAGES = frozenset(
    {
        "timeout",
        "partial",
        "image_not_loaded",
        "live_preview_unavailable",
        "carousel_not_advanced",
        "carousel_position_changed",
    }
)


class ReadError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def reason(exc, media=False):
    code = getattr(exc, "code", None)
    if (
        isinstance(exc, TimeoutError)
        or type(exc).__name__ == "TimeoutError"
        or code in ("media_stage_timeout", "media_timeout", "navigation_timeout", "document_timeout")
    ):
        return "timeout"
    if type(exc).__name__ == "ChallengeDetected":
        return "challenge"
    if code in (IMAGE_STATES if media else READ_ERRORS):
        return code
    return "image_capture_failed" if media else "unavailable"


def short_profile(value):
    if not isinstance(value, str) or len(value) > 600:
        return ""
    found = re.findall(
        r"(?i)(?<![a-z0-9_./])https?://((?:www\.)?xhslink\.(?:com|cn))/(?:([a-z0-9_-]{1,32})/)?([a-z0-9_-]{4,120})/?(?=$|[?\s#，。！,])",
        value,
    )
    if len(found) != 1 or len(re.findall(r"(?i)https?://", value)) != 1:
        return ""
    host, prefix, code = found[0]
    return "https://" + host.lower() + "/" + (prefix + "/" if prefix else "") + code


def remember(reader, site, canonical, actual):
    # Keep a site's original navigation URL locally. A later bare card must
    # not replace the verified link from an earlier search/author result.
    if not canonical or not actual:
        return
    if canonical not in (public_url(site, actual), profile_url(site, actual)):
        return
    previous = linked(reader, canonical)
    if site == "xhs" and "xsec_token=" in previous and "xsec_token=" not in actual:
        return
    reader.links[canonical] = (time.monotonic() + 86400, actual)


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
    if platform == "x" and not detail and raw.get("photo_hint") is True:
        hint["photo_hint"] = True
    if detail and isinstance(raw.get("image_status"), str) and raw["image_status"] in IMAGE_STATES:
        hint["image_status"] = raw["image_status"]
    if detail:
        for key in ("observed_image_count", "image_offset"):
            n = raw.get(key)
            if type(n) is int and 0 <= n <= 10000:
                hint[key] = n
        if raw.get("live_preview") is True:
            hint["live_preview"] = True
    if (
        not title
        and not text
        and (
            hint.get("photo_hint")
            or raw.get("images")
            or raw.get("cover")
            or (detail and hint.get("image_status"))
        )
    ):
        title = "帖子详情" if detail and not raw.get("images") else "图片帖"
    if detail:
        next_offset = raw.get("next_offset")
        if (
            type(next_offset) is int
            and 0 < next_offset <= 10000
            and (platform == "xhs" or not next_offset % 4)
        ):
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
        observed = meta.get("observed_image_count", 0)
        if progress is not None and type(observed) is int and observed:
            progress["_tide_observed"] = observed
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
            if progress is not None and observed > 4:
                progress["_tide_next"] = 4
            return photos, "partial" if len(photos) < min(observed, 4) else "ready"
        issues = [i.get("code") for i in (meta.get("issues") or []) if isinstance(i, dict)]
        if "media_stage_timeout" in issues or "media_timeout" in issues:
            return [], "timeout"
        if observed or issues:
            return [], next((code for code in issues if code in IMAGE_STATES), "image_not_loaded")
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
        remember(reader, site, result["url"], raw["url"])
    return result


async def site_guard(reader, site, page, target=None):
    if site == "x":
        await reader.twitter._raise_if_challenge(page)
        if urlsplit(page.url).netloc not in (
            "x.com",
            "www.x.com",
        ) or not await reader.twitter.check_logged_in(page):
            raise ReadError("login_required")
    else:
        await reader.red.guard(page)
    if target and profile_url(site, page.url) != target:
        raise ReadError("wrong_target")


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
        selector = '.side-bar a[href*="/user/profile/"]:visible, .sidebar a[href*="/user/profile/"]:visible, a[data-testid="my-profile"]:visible, header .user a[href*="/user/profile/"]:visible,.side-bar-container a[href*="/user/profile/"]:visible, .side-bar-component a[href*="/user/profile/"]:visible'
    links = page.locator(selector)
    try:
        async with asyncio.timeout(10):
            await links.first.wait_for(timeout=0)
            entries = await links.evaluate_all(
                """as=>as.filter(a=>!a.closest('.note-item,article,.comment-item,.user-card')).map(a=>a.href)"""
            )
    except TimeoutError as exc:
        raise ReadError("account_unavailable") from exc
    targets = {profile_url(site, href): href for href in entries if profile_url(site, href)}
    if len(targets) != 1:
        raise ReadError("account_unavailable")
    return next(iter(targets.values()))


# Read the rendered directory only. Don't inspect app state, replay network
# requests, click cards, or derive an identity from a nickname.
PEOPLE_SNAPSHOT = r"""({op, own, fallback, advance, turn, retryChannel}) => {
  const users = op === 'users';
  const visible = e => e && e.isConnected && e.getClientRects().length &&
    !e.closest('[hidden],[aria-hidden=true],[inert]') && getComputedStyle(e).visibility === 'visible';
  const text = e => (e?.innerText || '').trim();
  const ignored = '.side-bar,.sidebar,header,aside,.comment-item,.recommend-list,.suggested-users,.related-users,'+
    '[class*="recommend" i],[class*="suggest" i],[data-testid*="recommend"],.fans-list,.follower-list,.followers-list';
  const controls = 'button,form,[role=button],.follow-button,.follow-btn,[aria-pressed],.xhs-follow-action,.xhs-follow-action-btn';
  const all = (root, css) => Array.from(root.querySelectorAll(css)).filter(e => visible(e) && !e.closest(ignored));
  const card = '.user-item,.user-card,.user-list-item,.user-info-item,[data-testid=user-card],'+
    '[class*="user-card"],[class*="user-item"],.follow-item,.following-item,[class*="follow-list-item"],'+
    '.follow-user,.user-row,.user,.item,li,[role=listitem],[data-testid="following-item"],[class*="followItem"],.xhs-relation-item';
  const nickname = '.nickname,.name,.user-name,.username,.nick-name,.user-nickname,[class*="nickname" i],'+
    '[class*="user-name"]:not(.user-name-box),[data-testid="nickname"],[data-testid="user-name"],.xhs-relation-name';
  const link = 'a[href*="/user/profile/"],[data-href*="/user/profile/"],[data-url*="/user/profile/"],'+
    '[data-profile-url],[data-user-id],[data-userid]';
  const search = '.search-user-list,.user-list,.search-user-container,[class*="userList"],'+
    '[class*="users-container"],.user-result,[data-testid="user-list"],[class*="user-result"],'+
    '.user-item,.user-card,.user-list-item,.user-info-item,[data-testid=user-card],[class*="user-card"],'+
    '.search-layout__bottom .user-item-box';
  const list = '.follow-list,.following-list,.user-follow-list,.following-container,.follow-container,'+
    '.follow-modal,[data-testid="following-list"],[class*="following-list"],[class*="follow-list"],'+
    '[class*="followingList"],[class*="followList"],[class*="following-modal"],[class*="follow-dialog"],'+
    '.xhs-following-list,.xhs-following-scroll';
  const dialog = '.reds-dialog,.reds-modal,.modal-content,[role=dialog],.dialog-container,.reds-popup,.reds-drawer';
  const title = /^(?:(?:我的|全部|正在|已)?关注(?:的人|列表|用户)?|Following)(?:[（(]?\d+[)）]?)?$/i;
  const isFollowing = e => title.test(text(e).replace(/\s+/g,''));
  const active = '[role=tab][aria-selected=true],.tab.active,.tab-item.active,.active-tab,.selected-tab,'+
    '.xhs-panel-tab:is(.active,.selected,[aria-selected=true],[data-state=active],[class*="-active"],[class*="-selected"]),'+
    '.xhs-panel-tab .xhs-tab-label:is(.active,.selected,[aria-selected=true])';
  const blocked = e => !!e.closest('.note-item,' + ignored);
  // On a cold load the search tabs can appear before their click handlers.
  // Recheck the live tab strip, not the handle from the first click. Never
  // consume the note grid as people while the dedicated channel is present.
  const channels = users ? all(document,'.search-layout__top .channel-scroll-container .channel')
    .filter(e=>!blocked(e)) : [];
  const peopleTabs = channels.filter(e=>/^(?:用户|Users)$/i.test(text(e)));
  const channel = peopleTabs.length > 0;
  const selected = '.active,.selected,[aria-selected=true],[data-state=active]';
  if (channel && !peopleTabs.some(e=>e.matches(selected)) &&
      (channels.some(e=>e.matches(selected)) ||
       (all(document,'.search-layout__bottom .note-item').length && !all(document,search).some(e=>!blocked(e))))) {
    const tab = peopleTabs[0];
    const unsafe = 'a,button,form,input,[role=button],[aria-disabled=true],[aria-pressed],.follow-button,.follow-btn,'+
      '.user-card,.user-list-item,.user-item-box,.comment-item,.note-item,[contenteditable=true]';
    const retried = !!retryChannel && peopleTabs.length===1 && tab.matches('div.channel') &&
      !tab.closest(unsafe) && !tab.querySelector(unsafe);
    if (retried) tab.click();
    return {rows:[], box:false, channel, pending:true, retried, busy:true, paged:false, clicked:false, end:false};
  }
  const dialogs = users ? [] : all(document,dialog).filter(box =>
    title.test((box.getAttribute('aria-label')||'').replace(/\s+/g,'')) ||
    all(box,'h1,h2,h3,h4,.title,[class*="title" i],.header,[role=heading],'+active).some(isFollowing) ||
    title.test(text(box).split('\n')[0].replace(/\s+/g,'')));
  let roots = users ? all(document,search) : [...all(document,list), ...dialogs];
  if (!users) {
    const privacy = /(?:关注列表|关注信息|关注的人).{0,16}(?:不可见|仅自己|已隐藏|不公开|设为隐私)|(?:无权|无法)查看.{0,12}关注|following list is private/i;
    const notices = all(document,dialog+',.toast,[role=alert],.empty,.empty-container,.privacy-tip');
    if ([...notices,...roots].some(e => privacy.test(text(e)))) return {error:'following_private'};
    if ([...notices,...roots].some(e => /(?:打开|前往|请在|下载|扫码).{0,16}APP.{0,14}(?:查看|关注|浏览)|(?:仅限|仅支持).{0,12}APP/i.test(text(e))))
      return {error:'following_app_required'};
    roots = roots.filter(box => {
      const scope = box.closest(dialog) || box;
      const selected = all(scope,active);
      return !selected.length || selected.every(isFollowing);
    });
  }
  roots = roots.filter(e => !blocked(e));
  const scoped = roots.filter(e => !roots.some(other => other !== e && other.contains(e)));
  const rows = [];
  let last = null;
  const rowFor = e => {
    const item = e.closest(users ? '.user-list-item' : '.xhs-relation-item');
    // Keep an outer link with its card. If one wrapper contains several
    // result boxes, never join a name in one box to a link in another.
    if (users && item && item.querySelectorAll('.user-item-box').length > 1)
      return e.closest('.user-item-box') || item;
    return item || e.closest(card) || e.closest('.user-info,[data-user-id],[data-userid]') || e;
  };
  const actions = 'button,[role=button],.follow-btn,.follow-button,.xhs-follow-action,.xhs-follow-action-btn';
  const notFollowing = row => !users && all(row,actions)
    .some(e => /^(?:\+?关注|回关|关注Ta|Follow|Followback)$/i.test(text(e).replace(/\s+/g,'')));
  function identify(e) {
    if (!visible(e) || e.closest(controls)) return '';
    for (const attr of ['href','data-href','data-url','data-profile-url']) {
      const value = e.getAttribute(attr);
      if (value && /^(?:https:\/\/(?:www\.)?xiaohongshu\.com)?\/user\/profile\/[a-f\d]{24}\/?(?:[?#]|$)/i.test(value))
        return new URL(value, location.origin).href;
    }
    if ((!users && !own) || e.matches(dialog+','+list+',.user-list,.search-user-list')) return '';
    const id = e.dataset.userId || e.dataset.userid || '';
    return /^[a-f\d]{24}$/i.test(id) ? 'https://www.xiaohongshu.com/user/profile/'+id : '';
  }
  function add(row, url, name) {
    const label = text(name) || name?.getAttribute('title') || '';
    if (url) {
      rows.push({url, title:label.slice(0,128), text:text(row).slice(0,350)});
    } else {
      if (!label || label.length>96 || /[\r\n]/.test(label) ||
          /^(?:关注|已关注|互相关注|回关|粉丝|Following|Follow)$/i.test(label)) return;
      rows.push({title:label});
    }
    last = row;
  }
  // A slow channel switch can leave the old notes visible while user cards
  // render. Never mix those authors into a page of directory results.
  if (fallback && !channel && !scoped.length) {
    for (const a of all(document,'section.note-item a.author[href*="/user/profile/"],.note-item .author-wrapper a[href*="/user/profile/"]')) {
      if (identify(a)) add(a,identify(a),a);
    }
  } else for (const root of scoped) {
    // Preserve rendered order even when linked and unlinked cards alternate.
    // Never infer a profile from a displayed label, avatar or red ID.
    const candidates = new Map();
    for (const el of [root,...all(root,link+','+nickname)]) {
      if (blocked(el) || el.closest(controls)) continue;
      const row = rowFor(el);
      if (!root.contains(row)) continue;
      if (!candidates.has(row)) candidates.set(row, {urls:new Map(), names:[]});
      const entry = candidates.get(row);
      if (el.matches(link)) {
        const url = identify(el);
        if (url) {
          const key = new URL(url).pathname.replace(/\/$/,'').toLowerCase();
          if (!entry.urls.has(key) || new URL(url).searchParams.has('xsec_token')) entry.urls.set(key,{url,el});
        }
      }
      if (el.matches(nickname) && text(el)) entry.names.push(el);
    }
    for (const [row,{urls,names}] of candidates) {
      if (notFollowing(row) || urls.size > 1) continue;
      const exact = names.filter(n => n.matches(users ? '.user-name' : '.xhs-relation-name'));
      const labels = exact.length ? exact : names;
      if (urls.size) {
        const {url,el} = urls.values().next().value;
        add(row,url,labels[0] || el);
        continue;
      }
      if (labels.length !== 1 || row===labels[0] || row.matches(link) || all(row,link).length) continue;
      if (users) {
        if (!row.matches('.user-list-item,.user-list-item .user-item-box,.search-layout__bottom .user-item-box') ||
            !exact.length || !all(row,'.user-item-box,.user-info,.avatar-container').length) continue;
      } else {
        if (!own) continue;
        const followed = all(row,actions+',span')
          .some(e => /^(已关注|互相关注|相互关注|Following|Friends)$/i.test(text(e)));
        if (!followed && !(row.closest(list) && all(row,'img,.avatar,[class*="avatar"]').length)) continue;
      }
      add(row,'',labels[0]);
    }
  }
  const scope = last?.closest(users ? '.search-user-list,.user-list,.search-user-container,[data-testid=user-list],.search-result-container,.search-layout__bottom' : list+','+dialog);
  const foot = scope || (users && !fallback && last?.parentElement);
  const end = foot && all(foot,'.end-container,.no-more,.end,.end-text,.list-end,[data-testid="list-end"],[class*="no-more"]')
    .some(e=>/没有更多|到底了|已到尽头|全部加载|no more|end of (?:the )?(?:list|results)/i.test(text(e)));
  const busy = foot && all(foot,'[aria-busy=true],.loading,.loading-container,[role=progressbar]').length>0;
  // A page button is optional. Advance only on an explicit continuation,
  // inside the verified results list, never on cards, links or forms.
  const next = users && !fallback && foot && !end ? all(foot,
    '.pagination button,.pager button,[data-testid=pagination] button,button.load-more,.load-more button')
    .filter(e => !e.closest(card+',a,form,.note-item,.follow-button,.follow-btn') &&
      !e.matches(':disabled,[aria-disabled=true],[aria-pressed]') &&
      /^(?:下一页|点击加载更多|加载更多(?:用户)?|Next(?: page)?|Load more)$/i.test(text(e)||e.getAttribute('aria-label')||'')) : [];
  const paged = next.length===1;
  const clicked = paged && turn && !busy;
  if (clicked) next[0].click();
  if (advance && last && !end && !paged && !busy) {
    last.scrollIntoView({block:'end',behavior:'instant'});
    let box = last.parentElement;
    while (box && !(box.scrollHeight>box.clientHeight+2 && /auto|scroll/.test(getComputedStyle(box).overflowY)))
      box = box.parentElement;
    const scroller = box || document.scrollingElement;
    if (scroller && (users || box)) {
      const distance = Math.max(120,scroller.clientHeight*.8);
      const bottom = scroller.scrollTop+scroller.clientHeight >= scroller.scrollHeight-2;
      // Move back into the observer's range after reaching a stalled bottom.
      scroller.scrollBy({top:bottom && advance%3===2 ? -Math.min(120,distance/2) : distance,behavior:'instant'});
    }
  }
  return {rows, box:!!scoped.length, channel, end:!!end, busy:!!busy, paged, clicked};
}"""


async def visible_people(reader, page, op, query, target, page_no, *, saved=None):
    """Read the site's own user tab or visibly matched authors. Never infer follows."""
    import xhs_search
    from playwright.async_api import TimeoutError as PageTimeout

    async def verify():
        if op == "users":
            await xhs_search.assert_result(reader.red, page, query)
        else:
            await site_guard(reader, "xhs", page, target)

    await verify()
    candidates = []
    channels = []
    if op == "users" and not saved:
        # Match the visible tab label across desktop layouts. Never select
        # arbitrary body text or a card action that happens to have that label.
        tabs = page.get_by_text(re.compile(r"^\s*(?:用户|Users)\s*$", re.IGNORECASE)).filter(visible=True)
        with suppress(PageTimeout):
            await tabs.first.wait_for(timeout=5500)
        for el in await tabs.element_handles():
            kind = await el.evaluate("""e=>{
                if (e.closest('a,form,.note-item,.user-item,.user-list-item,.user-item-box,.user-card,.comment-item,aside,.side-bar,.sidebar,.follow-button,.follow-btn,[aria-pressed]')) return '';
                if (e.closest('.channel-scroll-container .channel,.search-layout__top .channel')) return 'channel';
                return e.closest('[role=tab],[role=tablist],.tab-item,.filter-item,.channel,.search-filter,.tabs-list,.channel-list,[class*=tabs],[class*=tab-item]') ? 'tab' : '';
            }""")
            if kind == "channel":
                channels.append(el)
            elif kind:
                candidates.append(el)
        candidates = channels or candidates
        if len(candidates) == 1:
            await verify()
            selected = await candidates[0].evaluate(
                """e=>!!e.closest('[aria-selected=true],.tab-item.active,.tab.active,.active-tab,.selected-tab,.channel.active,.channel.selected')"""
            )
            if not selected:
                await candidates[0].click(timeout=4000)
            await verify()
    elif op == "following" and not saved:
        region = ".user-interactions,.user-stats,.profile-stats,[data-testid=profile-stats],.user-info .data-info,[class*=user-interaction]"
        stats = page.locator(region).filter(visible=True)
        try:
            await stats.first.wait_for(timeout=8500)
        except PageTimeout as exc:
            raise ReadError("following_count_unavailable") from exc
        # Only click an unambiguous, numbered statistics cell. Never click
        # a follow/unfollow control, a card, or an arbitrary text match.
        label = await page.evaluate_handle(
            r"""region=>{
            const boxes=document.querySelectorAll(region);
            const exact=/^(?:[\d,.]+(?:万|亿|[KMB])?\+?(?:关注|Following)|(?:关注|Following)[\d,.]+(?:万|亿|[KMB])?\+?)$/i;
            const blocked='a,button,form,[role=button],.follow-button,.follow-btn,.note-item,.user-card,.comment-item,[aria-pressed]';
            const choices=new Set();
            for(const box of boxes)for(const e of box.querySelectorAll('div,span,li,p')){
              if(!e.getClientRects().length||e.closest(blocked)||e.querySelector(blocked)||getComputedStyle(e).visibility!=='visible') continue;
              const t=e.innerText?.replace(/\s+/g,'')||'';
              if(exact.test(t))choices.add(e);
            }
            const cells=[...choices].filter(x=>![...choices].some(y=>x!==y&&x.contains(y)));
            if(cells.length!==1)return null;
            const cell=cells[0];
            return [...cell.querySelectorAll("span,div")].find(x=>/^\s*(关注|Following)\s*$/i.test(x.innerText)&&x.getClientRects().length)||cell;
        }""",
            region,
        )
        try:
            node = label.as_element()
            if not node:
                raise ReadError("following_count_unavailable")
            await verify()
            await node.click(timeout=4000)
        finally:
            await label.dispose()

    own = op == "following" and not query
    users = op == "users"
    result = dict(saved["rows"]) if saved else {}
    # Page boundaries are positions in the actual stream, not multiples of
    # 12. Keep the surplus from a large/virtual DOM batch for the next call.
    start = saved["cursor"] if saved else (page_no - 1) * 12
    fallback = bool(saved and saved["fallback"])
    started = changed = time.monotonic()
    attempt = 0
    saw_box = turned = False
    saw_channel = bool(channels)
    retried_channel = False
    while True:
        await verify()
        snap = await page.evaluate(
            PEOPLE_SNAPSHOT,
            {
                "op": op,
                "own": own,
                "fallback": fallback,
                "advance": attempt,
                "retryChannel": users
                and not saved
                and not retried_channel
                and not saw_box
                and time.monotonic() - started >= 2,
                "turn": page_no > 1 and attempt > 0 and not turned and len(result) <= start,
            },
        )
        await verify()
        if snap.get("error"):
            raise ReadError(snap["error"])
        if saved and snap.get("pending"):
            raise ReadError("user_page_not_loaded")
        saw_channel |= snap["channel"]
        retried_channel |= snap.get("retried", False)
        if fallback and (snap["box"] or saw_channel):
            if saved:
                # An author cursor has no meaning in the real user channel.
                raise ReadError("user_page_not_loaded")
            result.clear()
            fallback = False
            changed = time.monotonic()
        saw_box |= snap["box"]
        turned |= snap["clicked"]
        before = len(result)
        for raw in snap["rows"]:
            if (own or (users and not fallback)) and "url" not in raw:
                name = prose(raw.get("title"), 96)
                if name:
                    result.setdefault(("name", name), {"kind": "visible_name", "title": name})
                continue
            if fallback and query.casefold().lstrip("@") not in prose(raw.get("title"), 96).casefold():
                continue
            item = save_user(reader, "xhs", raw)
            if item:
                if fallback:
                    item["source"] = "visible_author"
                url = item["url"]
                if url not in result or len(item["text"]) > len(result[url]["text"]):
                    result[url] = item
        now = time.monotonic()
        if len(result) > before:
            changed = now
        if len(result) >= start + 12 or snap["end"] or (snap["paged"] and len(result) > start):
            break
        if (
            not result
            and users
            and not fallback
            and not saw_box
            and not saw_channel
            and now - started >= (8 if candidates else 4)
        ):
            fallback = True
            changed = now
        if now - started >= 17:
            break
        if not snap["busy"]:
            if len(result) > start and now - changed >= 3:
                break
            idle_limit = 5 if fallback else 9
            if saw_channel and not result:
                idle_limit = 16
            if now - changed >= idle_limit:
                break
        attempt += 1
        await asyncio.sleep(0.45)

    batch = [dict(item) for item in list(result.values())[start : start + 12]]
    if not batch:
        if page_no > 1 and not snap["end"]:
            raise ReadError("user_page_not_loaded")
        if users and not result and not saw_box and (saw_channel or not candidates):
            raise ReadError("user_search_unavailable")
        if page_no == 1 and not users:
            raise ReadError("following_links_unavailable" if saw_box else "following_not_visible")
        raise ReadError("no_visible_matches")

    cursor = start + len(batch)
    if users or own:
        more = cursor < len(result) or not snap["end"]
        batch[0]["next_page_possible"] = more
        if more:
            await reader.red.retain_diagnostic(
                page,
                {
                    "kind": "tide_people",
                    "op": op,
                    "query": query,
                    "target": target,
                    "page_no": page_no + 1,
                    "rows": result,
                    "cursor": cursor,
                    "fallback": fallback,
                },
            )
    return batch


async def red_directory(reader, op, raw, page_no):
    import xhs_search

    red = reader.red
    if op == "users" and not public_keyword(raw):
        raise ValueError("query")
    if op == "following" and raw and profile_url("xhs", raw) != raw:
        raise ValueError("profile")
    async with red.lock:
        prev = red.diagnostic
        saved = None
        if (
            (op == "users" or not raw)
            and page_no > 1
            and prev
            and prev["expires"] > time.monotonic()
            and prev["info"].get("kind") == "tide_people"
            and prev["info"].get("op") == op
            and prev["info"].get("page_no") == page_no
            and prev["info"].get("query") == raw
            and not prev["page"].is_closed()
        ):
            page = prev["page"]
            saved = prev["info"]
            red.diagnostic = None
        else:
            await red.close_diagnostic()
            page = await red.new_page()
        try:
            if op == "users":
                if not saved:
                    await load_page(reader, "xhs", page, xhs_search.search_url(raw))
                return await visible_people(reader, page, op, raw, None, page_no, saved=saved)
            if saved:
                return await visible_people(reader, page, op, raw, saved["target"], page_no, saved=saved)
            target = linked(reader, raw) if raw else await account_profile(reader, "xhs", page)
            await load_page(reader, "xhs", page, target)
            return await visible_people(reader, page, op, raw, profile_url("xhs", target), page_no)
        finally:
            if not red.diagnostic or red.diagnostic.get("page") is not page:
                await reader.twitter._close_owned_page(page)


async def directory(reader, site, op, choice):
    """Read only the visible people/results UI. Never infer a hidden list from other sources."""
    raw, num = choice.rsplit("#", 1)
    page_no = int(num)
    if page_no < 1:
        raise ValueError("page")
    if site == "xhs":
        return await red_directory(reader, op, raw, page_no)
    ctx = await reader.twitter.get_context()
    p = await open_page(reader, site, ctx)
    try:
        if op == "users":
            if not public_keyword(raw):
                raise ValueError("query")
            await load_page(
                reader,
                site,
                p,
                "https://x.com/search?" + urlencode({"q": raw, "src": "typed_query", "f": "user"}),
            )
        else:
            if raw and profile_url(site, raw) != raw:
                raise ValueError("profile")
            target = linked(reader, raw) if raw else await account_profile(reader, site, p)
            await load_page(reader, site, p, profile_url(site, target) + "/following")
        selector = 'main [data-testid="primaryColumn"] [data-testid="UserCell"]'

        async def guard():
            await site_guard(reader, site, p)
            u = urlsplit(p.url)
            if op == "users":
                if (
                    u.path != "/search"
                    or parse_qs(u.query).get("q") != [raw]
                    or parse_qs(u.query).get("f") != ["user"]
                ):
                    raise ValueError("query changed")
            elif u.path.rstrip("/").lower() != urlsplit(profile_url(site, target)).path + "/following":
                raise ReadError("wrong_target")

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


def profile_note(owner, post):
    # The desktop profile also links to /user/profile/<owner>/<note>.
    # Only the verified profile may supply that route. Preserve its signed
    # query in the worker and never expose it as a public link.
    if not isinstance(post, dict) or not isinstance(post.get("url"), str):
        return None
    actual = post["url"]
    if public_url("xhs", actual):
        return post
    if not owner or profile_url("xhs", owner) != owner or not actual.startswith(owner + "/"):
        return None
    rest = actual[len(owner) + 1 :]
    match = re.fullmatch(r"([0-9a-f]{24})/?(\?[^#\s\\]*)?(?:#[^\s]*)?", rest)
    if not match or (post.get("id") and post.get("id") != match[1]):
        return None
    return {**post, "url": "https://www.xiaohongshu.com/explore/" + match[1] + (match[2] or "")}


async def profile(reader, site, url):
    if site == "xhs" and short_profile(url) and short_profile(url) == url:
        async with reader.red.lock:
            resolved = await reader.red.resolve_url(url)
        url = profile_url("xhs", resolved)
        if not url:
            raise ReadError("profile_link_required")
        remember(reader, site, url, resolved)
    if not url or profile_url(site, url) != url:
        raise ValueError("invalid profile")
    if site == "x":
        ctx = await reader.twitter.get_context()
        page = await reader.twitter.new_page(ctx)
        try:
            await load_page(reader, site, page, url)
            handle = url.rsplit("/", 1)[1]
            # X sometimes renders the timeline without a UserName header.
            # Accept a verified account's own posts, never a recommendation.
            start = time.monotonic()
            name = about = ""
            while True:
                await site_guard(reader, site, page, url)
                header = await page.evaluate("""()=>{
                  const info=q=>[...document.querySelectorAll(q)].find(e=>e.getClientRects().length && !e.closest('article,aside,[data-testid=UserCell]'))?.innerText||'';
                  return [info('[data-testid=UserName],[data-testid=User-Name]'),info('[data-testid=UserDescription]')]
                }""")
                posts = await page.evaluate(reader.twitter.EXTRACT_JS)
                owned = any(
                    profile_url(site, (p.get("url") or "").split("/status/")[0]) == url for p in posts
                )
                if (
                    header[0]
                    and re.search(r"@[a-zA-Z0-9_]+", header[0])
                    and not re.search("@" + re.escape(handle) + r"(?![a-zA-Z0-9_])", header[0], re.IGNORECASE)
                ):
                    raise ReadError("wrong_target")
                if owned or header[0]:
                    name, about = header[0] or "@" + handle, header[1]
                    if posts or time.monotonic() - start >= 5:
                        break
                if time.monotonic() - start > 16:
                    raise ReadError("profile_unavailable")
                await asyncio.sleep(0.3)
            await site_guard(reader, site, page, url)
        finally:
            await reader.twitter._close_owned_page(page)
    else:
        async with reader.red.lock:
            raw = await reader.red.read("profile", {"url": linked(reader, url), "n": 10})
        info = raw.get("profile") or {}
        if not raw.get("ok") or profile_url(site, info.get("url")) != url:
            raise ReadError("profile_unavailable")
        name, about, posts = info.get("nickname"), info.get("description"), raw.get("items", [])
    rows = [person(site, {"url": url, "title": name, "text": about})]
    for post in posts[:10]:
        if site == "xhs":
            normalized = profile_note(url, post)
            if not normalized:
                continue
            if normalized is not post:
                # A profile card click remains on the unsupported nested
                # path. Open its signed, canonical detail URL instead.
                getattr(reader.red, "list_ids", set()).discard(post.get("id"))
            post = normalized
        item = project(site, post)
        if item:
            remember(reader, site, item["url"], post["url"])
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
                    raise ReadError("wrong_target")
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
        # The pinned adapter owns only two background tabs. Do not let
        # unrelated idle lists starve a directory lookup or a media retry.
        if platform == "xhs" and getattr(self.twitter, "_browse_session", None):
            async with self.twitter._browse_lock:
                await self.twitter._drop_browse_session_locked("guiting_change_site")
        if self.red and hasattr(self.red, "close_diagnostic"):
            async with self.red.lock:
                if platform != "xhs" or op in ("users", "following", "profile"):
                    await self.red.close_list()
                if platform != "xhs" or op not in ("more", "users", "following"):
                    await self.red.close_diagnostic()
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
                if offset <= 0 or offset > 10000 or (platform == "x" and offset % 4):
                    raise ValueError("offset")
                op = "read"
            if not public_url(platform, url) or url not in self.links:
                raise ReadError("expired_reference")
            body = {"url": self.links[url][1], "n": 1}
        if platform == "x":
            ctx = await self.twitter.get_context()
            if offset:
                return await self.twitter._tide_more(ctx, url, offset)
            data = await self.twitter.READ_ACTIONS["read" if op == "read" else "feed"](ctx, body)
        else:
            async with self.red.lock:
                self.red._tide_offset = offset
                self.red._tide_deadline = now + 48
                card = getattr(self.red, "list_page", None) if op == "read" else None
                self.red._tide_card = (card, card.url) if card is not None and not card.is_closed() else None
                try:
                    data = None
                    if offset and hasattr(self.red, "_tide_continue"):
                        data = await self.red._tide_continue(url, offset)
                    if data is None:
                        if offset and hasattr(self.red, "close_diagnostic"):
                            await self.red.close_diagnostic()
                        data = await self.red.read(op, body)
                finally:
                    self.red._tide_offset = 0
                    self.red._tide_card = None
        if not data.get("ok"):
            if data.get("navigation") == "card_click_failed":
                raise ReadError("card_not_found")
            if data.get("code") in READ_ERRORS:
                raise ReadError(data["code"])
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
            image_status = obj.get("_tide_status")
            if (
                platform == "x"
                and not photos
                and not obj.get("_stop_media")
                and public_url("x", obj.get("url")) == canonical
            ):
                # X can reuse an article whose images were blocked in the feed.
                # Use a fresh media page only after the original card was opened.
                left = 48 - (time.monotonic() - now)
                if left >= 1:
                    photos, image_status = await x_static(self.twitter, ctx, url, min(31, left), progress=obj)
                    # A valid image element may be visible even when the media response
                    # is missing or too large to forward. Retry only that same post.
                    remaining = 48 - (time.monotonic() - now)
                    if (
                        not photos
                        and image_status in ("image_not_loaded", "image_size_limit", "timeout")
                        and remaining > 3
                        and hasattr(self.twitter, "_tide_more")
                    ):
                        with suppress(Exception):
                            async with asyncio.timeout(min(14, remaining)):
                                fallback = await self.twitter._tide_more(ctx, url, 0)
                                if fallback and fallback[0].get("url") == url and fallback[0].get("images"):
                                    item = fallback[0]
                                    photos = item["images"]
                                    image_status = item.get("image_status")
                                    obj["_tide_observed"] = item.get("observed_image_count")
                                    obj["_tide_next"] = item.get("next_offset")
                else:
                    image_status = "timeout"
            if not photos and not image_status:
                image_status = "challenge" if obj.get("_stop_media") else "unreported"
            item = project(
                platform,
                {
                    "url": url,
                    "title": obj.get("title"),
                    "text": obj.get("text") or obj.get("description"),
                    "images": photos,
                    "image_status": image_status,
                    "next_offset": obj.get("_tide_next"),
                    "observed_image_count": obj.get("_tide_observed"),
                    "image_offset": offset or None,
                    "live_preview": obj.get("_tide_live"),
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
                remember(self, platform, item["url"], raw["url"])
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
            return await asyncio.wait_for(source.read(info), timeout=2.4)
        except (TimeoutError, tw.MediaStop) as err:
            if isinstance(err, tw.MediaStop) and err.code not in (
                "image_not_loaded",
                "image_size_limit",
                "image_response_invalid",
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

    async def x_photos(page, sid, images, offset=0, *, progress):
        root = await tw.find_article(page, sid, timeout=3.0)

        async def check():
            await x._raise_if_challenge(page)
            return x._status_id(public_url("x", page.url)) == sid and await root.evaluate(tw.IDENTITY_JS, sid)

        if not await check():
            raise ReadError("unverified")
        await root.scroll_into_view_if_needed(timeout=3000)
        started = time.monotonic()
        signature = None
        while True:
            if not await check():
                raise ReadError("unverified")
            rows = await tw.collect_elements(root, sid, "img")
            current = tuple(info.get("source_url") for _, info in rows)
            if (len(rows) > offset and signature == current) or time.monotonic() - started >= (
                5 if offset else 2.6
            ):
                break
            for el, _ in rows:
                await el.dispose()
            signature = current
            await asyncio.sleep(0.32)
        progress["_tide_observed"] = len(rows)
        if not rows:
            progress["_tide_status"] = "no_static_found"
        for el, info in rows[offset : offset + 4]:
            src = tw.image_url(info.get("source_url"))
            if not src or not await check():
                continue
            try:
                blob = await photo(page, el, src, page._tide_images[0], info)
                current = await el.evaluate(tw.MEDIA_JS, sid)
                if current and current.get("source_url") == src and await check():
                    append(images, blob)
            except tw.MediaStop as exc:
                progress["_tide_status"] = reason(exc, media=True)
                continue
        if images and len(images) < min(4, len(rows) - offset):
            progress["_tide_status"] = "partial"
        if images and len(rows) > offset + 4:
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
            progress = {}
            next_offset = await x_photos(page, sid, photos, offset, progress=progress)
            row = {
                "url": url,
                "title": "续看配图",
                "images": photos,
                "image_offset": offset,
                "observed_image_count": progress.get("_tide_observed"),
            }
            if not photos or progress.get("_tide_status"):
                row["image_status"] = progress.get("_tide_status") or "image_not_loaded"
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
                async with asyncio.timeout(12):
                    obj["_tide_next"] = await x_photos(page, sid, images, progress=obj)
            except x.ChallengeDetected:
                obj["_stop_media"] = True
                images.clear()
            except Exception as exc:  # noqa: BLE001 - keep verified text, but do not swallow the media result
                obj["_tide_status"] = reason(exc, media=True)
                if obj["_tide_status"] == "unverified":
                    images.clear()
            obj["_tide_images"] = images
        return result

    # Only inspect rendered, verified note media. Never use a feed cover,
    # comment image, avatar, arbitrary resource URL or a full window screenshot.
    red_scan = r"""(leaf, [requested,sid])=>{
      // Some layouts put text in the leaf and media in its sibling. Only
      // widen to a unique enclosing note explicitly labelled with this ID.
      const container=leaf.closest('#noteContainer[data-note-id]');
      if(container && container.dataset.noteId.toLowerCase()!==sid.toLowerCase())return {error:'note_changed'};
      const root=container && container.querySelectorAll('.note-detail').length===1 &&
        container.querySelector('.note-detail')===leaf && !container.querySelector('#noteContainer,[data-note-id]:not(.note-item)')
        ?container:leaf;
      const excluded='.comment-item,.comments-container,.author-wrapper,.author-container,.avatar,.recommend-list,.note-item,.waterfall-container,.related-notes';
      const shown=el=>el && !el.closest(excluded+', [hidden], [inert], [aria-hidden=true]') &&
        el.isConnected && el.getClientRects().length && getComputedStyle(el).visibility==='visible';
      const media='.note-slider,.slider-container,.media-container,.swiper,[class*=carousel],.swiper-slide,.live-photo,.live-photo-container,[class*=live-photo],[class*=livePhoto]';
      const sliders=[...root.querySelectorAll('.swiper-wrapper')].filter(el=>shown(el)&&el.closest(media)&&
          el.querySelector(':scope > .swiper-slide'));
      if(sliders.length>1)return {error:'carousel_ambiguous'};
      const slider=sliders[0]?.parentElement;
      const items=slider?[...sliders[0].children].filter(el=>el.classList.contains('swiper-slide')&&
          !el.classList.contains('swiper-slide-duplicate')):[];
      const explicit=items.some(e=>e.hasAttribute('data-swiper-slide-index'));
      if(explicit&&items.some((e,i)=>e.getAttribute('data-swiper-slide-index')!==String(i)))
         return {error:'carousel_changed'};
      let active=null,index=-1;
      if(items.length){
        const current=items.filter(e=>e.classList.contains('swiper-slide-active') && shown(e));
        active=current.length===1?current[0]:items.length===1?items[0]:null;
        if(!active)return {pending:true};
        index=items.indexOf(active);
        const r=active.getBoundingClientRect(),p=slider.getBoundingClientRect();
        if(!r.width||!p.width||Math.abs(r.left+r.width/2-p.left-p.width/2)>4)return {pending:true};
      }
      const scope=active||root;
      const nodes=[...scope.querySelectorAll('img,video,[style*="background-image"]')];
      if(active && active.style.backgroundImage)nodes.push(active);
      const list=nodes.filter(el=>
        shown(el)&&el.closest(media)&&!el.closest('.icon,.badge,.live-icon,.avatar,.arrow-controller') &&
        !/(?:avatar|emoji|icon|watermark|badge|loading)/i.test(el.className||''));
      const frames=[];
      for(const el of list){
         const live=!!el.closest('.live-photo,.live-photo-container,[class*=live-photo],[class*=livePhoto],[data-live-photo]')||
            !!(active&&active.querySelector('[class*=live-photo],[class*=livePhoto],.live-icon,[data-live-photo]'))||
            !!(active && items.length>1 && active.querySelector('video'));
         let kind='image',src='',loaded=false;
         if(el.tagName==='IMG'){
           src=el.currentSrc||el.src;loaded=el.complete&&el.naturalWidth>=8&&el.naturalHeight>=8;
           if(loaded&&Math.max(el.naturalWidth,el.naturalHeight)<64)continue;
         }else if(el.tagName==='VIDEO'){
           if(!live)continue;
           if(el.poster){kind='poster';src=el.poster;loaded=true;}
           else if(!el.mediaKeys&&el.readyState>=2&&el.videoWidth>0){
             kind='still';src=el.currentSrc;loaded=!!src;
           }else continue;
         }else{
           if(!live)continue;
           const match=getComputedStyle(el).backgroundImage.match(/^url\(["']?(https:[^"')]+)["']?\)$/);
           if(!match)continue;
           kind='background';src=match[1];loaded=true;
         }
         if(src&&loaded&&(!frames.some(f=>f.src===src)))frames.push({el,kind,src,live});
      }
      if(active){
        const rank={image:0,poster:1,background:2,still:3};
        frames.sort((a,b)=>rank[a.kind]-rank[b.kind]);
      }
      const item=frames[active?0:requested];
      const count=items.length||frames.length;
      return {root,count,index:active?index:requested,slider,active,el:item?.el,kind:item?.kind,source:item?.src||'',
        live:!!item?.live,video:!!list.find(e=>e.tagName==='VIDEO'),candidates:list.length};
    }"""

    async def red_photos(page, sid, images, meta, *, resume=False):
        offset = getattr(red, "_tide_offset", 0)
        observer = page._tide_images[1]
        root = None

        async def inspect(index):
            nonlocal root
            # Hydration may replace the detail element before the first
            # sample. Once sampled, stay pinned to exactly that note root.
            await red.assert_note_page(page, sid)
            if root is None:
                root = await red.find_root(page, sid)
            await xm.assert_media_root(red, page, root, sid)
            snap = await root.evaluate_handle(red_scan, [index, sid])
            data = await snap.evaluate("({el,slider,active,root,...state})=>({...state,slider:!!slider})")
            return snap, data

        async def ready(index, seconds, skip=False):
            nonlocal root
            until = time.monotonic() + seconds
            last = None
            stable = 0
            while True:
                try:
                    snap, state = await inspect(index)
                except Exception as exc:
                    if (
                        not images
                        and time.monotonic() < until
                        and getattr(exc, "code", None) == "note_changed"
                    ):
                        await red.assert_note_page(page, sid)
                        if root is not None:
                            await root.dispose()
                        root = None
                        await asyncio.sleep(0.15)
                        continue
                    raise
                stamp = (state.get("index"), state.get("count"), state.get("source"))
                if last != stamp:
                    last = stamp
                    stable = time.monotonic()
                if state.get("error") == "note_changed":
                    await snap.dispose()
                    raise ReadError("note_changed")
                if state.get("count") and not state.get("error"):
                    total = (
                        meta.setdefault("observed_image_count", state["count"])
                        if state.get("slider")
                        else state["count"]
                    )
                    if state["count"] != total:
                        await snap.dispose()
                        raise ReadError("carousel_changed")
                    if (
                        state.get("index") == index
                        and (skip or state.get("source"))
                        and (skip or time.monotonic() - stable >= 0.22)
                    ):
                        meta["observed_image_count"] = state["count"]
                        return snap, state
                await snap.dispose()
                if time.monotonic() >= until:
                    if state.get("error"):
                        raise ReadError(state["error"])
                    if state.get("pending") or (state.get("slider") and state.get("index") != index):
                        raise ReadError("carousel_not_advanced")
                    if state.get("video") and not state.get("slider"):
                        raise ReadError("video_only")
                    if state.get("video"):
                        raise ReadError("live_preview_unavailable")
                    raise ReadError(
                        "image_not_loaded"
                        if state.get("candidates") or state.get("slider")
                        else "no_static_found"
                    )
                await asyncio.sleep(0.12)

        async def advance(snap, index):
            await xm.assert_media_root(red, page, root, sid)
            box = (await snap.get_property("root")).as_element()
            slider = (await snap.get_property("slider")).as_element()
            try:
                button = await box.evaluate_handle(xm.NEXT_ARROW_JS, slider)
                try:
                    node = button.as_element()
                    if node is None:
                        raise ReadError("carousel_next_unavailable")
                    if not await box.evaluate(
                        """(root,[slider,index,btn,leaf,id])=>{
                        const a=slider.querySelector('.swiper-slide-active');
                        const items=[...slider.querySelectorAll(':scope > .swiper-wrapper > .swiper-slide:not(.swiper-slide-duplicate)')];
                        return (root===leaf||(root.contains(leaf)&&root.dataset.noteId?.toLowerCase()===id.toLowerCase()))&&
                        root.contains(slider)&&root.contains(btn)&&items[index]===a&&
                        !btn.closest('a,form,.comment-item,.follow-button,.interact-container,[data-testid=like]');
                    }""",
                        [slider, index, node, root, sid],
                    ):
                        raise ReadError("carousel_changed")
                    try:
                        await node.click(timeout=3000)
                    except Exception as exc:
                        if reason(exc, media=True) == "timeout":
                            raise ReadError("carousel_not_advanced") from exc
                        raise
                finally:
                    await button.dispose()
            finally:
                await slider.dispose()
                await box.dispose()

        async def take(snap, state, index):
            item = (await snap.get_property("el")).as_element()
            try:
                src = state["source"]
                if state["kind"] != "still" and not xm.asset_url(src):
                    raise ReadError("image_host_unverified")
                if state["kind"] == "image":
                    blob = await photo(page, item, src, observer, src)
                else:
                    blob = None
                    if state["kind"] != "still":
                        try:
                            blob, _ = await read_loaded(observer, src)
                        except tw.MediaStop as err:
                            if err.code != "image_not_loaded":
                                raise
                    if not blob:
                        # A Live Photo can expose a rendered video still
                        # with no img. Never seek, unmute or request video.
                        if not await item.evaluate("""el=>{
                            const r=el.getBoundingClientRect(),h=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);
                            return !el.mediaKeys && r.width>50&&r.height>50&&r.width*r.height<=2000000&&
                              r.left>=0&&r.top>=0&&r.right<=innerWidth&&r.bottom<=innerHeight&&
                              h===el&&!el.querySelector('a,button,.comment-item,iframe');
                        }"""):
                            raise ReadError("live_preview_unavailable")
                        blob = await item.screenshot(type="jpeg", quality=78, timeout=3500)
                after, again = await inspect(index)
                try:
                    if not await after.evaluate("(s,el)=>s.el===el&&el.isConnected", item) or any(
                        again.get(k) != state[k] for k in ("index", "count", "source", "kind")
                    ):
                        raise ReadError("carousel_image_changed")
                finally:
                    await after.dispose()
                if len(blob) > 600000:
                    raise ReadError("image_size_limit")
                append(images, blob)
                if state["live"]:
                    meta["live_preview"] = True
            finally:
                await item.dispose()

        try:
            index = 0
            if resume:
                # A timeout can occur before or after advancing the arrow.
                # Read the actual slide, not an assumed last click position.
                until = time.monotonic() + 4
                while True:
                    first, state = await inspect(offset)
                    await first.dispose()
                    if state.get("error"):
                        raise ReadError(state["error"])
                    if state.get("count"):
                        if state["count"] != meta["observed_image_count"]:
                            raise ReadError("carousel_changed")
                        index = state["index"] if state.get("slider") else offset
                        if index < 0 or index > offset:
                            raise ReadError("carousel_position_changed")
                        break
                    if time.monotonic() >= until:
                        raise ReadError("carousel_not_advanced")
                    await asyncio.sleep(0.14)
            while index < offset + 4:
                snap, state = await ready(index, 9 if index == 0 else 6, skip=index < offset)
                try:
                    count = state["count"]
                    if index >= offset:
                        await take(snap, state, index)
                    if index + 1 >= min(count, offset + 4):
                        break
                    if state.get("slider"):
                        await advance(snap, index)
                    index += 1
                finally:
                    await snap.dispose()
        finally:
            if root is not None:
                await root.dispose()

    def note_error(page, exc, *, media=False):
        code = reason(exc, media=media)
        if code == "note_changed" and urlsplit(page.url).path.rstrip("/") == "/404":
            return "note_404"
        return code

    async def read_note(page, root, sid, n, **kwargs):
        # A SPA may leave the address bar on the source list for a short
        # time after clicking a card. Wait only on that precise list tab.
        card = getattr(red, "_tide_card", None)
        if card and page is card[0] and not public_url("xhs", card[1]):
            until = time.monotonic() + 5
            while page.url == card[1]:
                await red.guard(page)
                if time.monotonic() >= until:
                    raise ReadError("detail_not_ready")
                await asyncio.sleep(0.1)
        try:
            await red.assert_note_page(page, sid)
            detail, comments = await red_detail(page, root, sid, n, **kwargs)
        except Exception as exc:
            if note_error(page, exc) == "note_404":
                raise ReadError("note_404") from exc
            raise
        if detail.get("found") and detail.get("note"):
            await fill_photos(page, sid, detail["note"])
        return detail, comments

    async def fill_photos(page, sid, note, previous_count=0):
        images = []
        meta = {"observed_image_count": previous_count} if previous_count else {}
        offset = getattr(red, "_tide_offset", 0)
        try:
            async with asyncio.timeout(
                min(36, max(0.1, getattr(red, "_tide_deadline", time.monotonic() + 36) - time.monotonic()))
            ):
                await red_photos(page, sid, images, meta, resume=bool(previous_count))
        except Exception as exc:  # noqa: BLE001 - only report bounded status codes
            note["_tide_status"] = note_error(page, exc, media=True)
            if note["_tide_status"] in (
                "note_changed",
                "note_404",
                "ambiguous_note",
                "challenge",
                "login_required",
                "carousel_changed",
                "carousel_image_changed",
            ):
                images.clear()
                meta.clear()
        count = meta.get("observed_image_count", 0)
        cursor = offset + len(images)
        status = note.get("_tide_status")
        if cursor < count and (not status or status in RETRY_IMAGES):
            if cursor:
                note["_tide_next"] = cursor
            # Retain at most one owned, verified page. The adapter sweeps
            # this slot after 150 seconds and closes it on a new list or stop.
            if (
                cursor
                and not page.is_closed()
                and status not in ("carousel_position_changed", "carousel_not_advanced")
            ):
                with suppress(Exception):
                    await red.retain_diagnostic(
                        page, {"kind": "tide_images", "id": sid, "offset": cursor, "count": count}
                    )
        note["_tide_observed"] = count
        note["_tide_live"] = meta.get("live_preview", False)
        note["_tide_images"] = images

    async def continue_photos(url, offset):
        saved = red.diagnostic
        sid = url.rsplit("/", 1)[-1]
        if not saved or saved["expires"] <= time.monotonic():
            return None
        info = saved.get("info") or {}
        page = saved["page"]
        if (
            info.get("kind") != "tide_images"
            or info.get("id") != sid
            or info.get("offset") != offset
            or page.is_closed()
            or public_url("xhs", page.url) != url
        ):
            return None
        red.diagnostic = None
        try:
            await red.assert_note_page(page, sid)
            note = {"title": "续看配图"}
            await fill_photos(page, sid, note, info["count"])
            return {"ok": True, "url": url, "note": note}
        finally:
            if not red.diagnostic or red.diagnostic.get("page") is not page:
                await red.owner._close_owned_page(page)

    red._tide_continue = continue_photos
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
                until = time.monotonic() + 6
                while True:
                    await x._raise_if_challenge(page)
                    items = await page.evaluate(x.EXTRACT_JS)
                    selected = [t for t in items if x._status_id(t.get("url")) == sid]
                    if selected:
                        return selected[:1]
                    if time.monotonic() >= until:
                        return []
                    await asyncio.sleep(0.22)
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


async def check_xhs(url=None):
    """Owner-invoked installation check. Never forward profile URLs, names or lists."""
    if url is not None and (not url or short_profile(url) != url):
        sys.exit("请使用小红书主页分享短链。")
    with tempfile.TemporaryDirectory() as folder:
        reader = browser(Path(folder))
        try:
            await reader.red.start()
            await verify_xhs(reader, url, KEY.read_text().strip())
        finally:
            await reader.red.stop()
            await reader.twitter._shutdown()


async def check_directory(reader, report):
    """Use one public search and the paired account itself. Report counts only."""

    async def read(step, action, choice, previous=None):
        try:
            batch = await asyncio.wait_for(reader.execute({"action": action, "choice": choice}), 56)
        except Exception as exc:  # noqa: BLE001 - never forward browser or account details
            await report(step, reason(exc))
            return []
        # Compare only within this check. Report neither names nor links.
        names = [
            ("name", row["title"]) for row in batch if row.get("kind") == "visible_name" and row.get("title")
        ]
        urls = [("url", row["url"]) for row in batch if row.get("kind") == "user" and row.get("url")]
        keys = names + urls
        if not batch:
            state = "no_visible_matches"
        elif any(row.get("source") == "visible_author" for row in batch):
            state = "author_only"
        elif len(keys) != len(batch):
            state = "unavailable"
        elif len(set(keys)) != len(keys) or set(keys).intersection(previous or ()):
            state = "duplicate"
        elif names:
            state = "mixed" if urls else "names_only"
        else:
            state = "ready"
        await report(step, state, total=len(batch), offset=len(previous or ()))
        return (
            keys
            if state in ("ready", "mixed", "names_only") and batch[0].get("next_page_possible") is not False
            else []
        )

    first = await read("users", "xhs_users", "小红书#1")
    if first:
        await read("users_next", "xhs_users", "小红书#2", first)
    else:
        await report("users_next", "skipped")
    await read("own_list", "xhs_following", "#1")


async def verify_xhs(reader, url, device):
    # Keep this outside chat, history and engagement queues. The same worker
    # methods, private transport and temporary image decoder are exercised.
    async def report(step, status, *, images=None, offset=0, total=0):
        receipt = await asyncio.to_thread(
            send,
            device,
            "check_xhs",
            step=step,
            state=status,
            images=images or [],
            offset=offset,
            total=total,
        )
        if step == "images":
            print(
                f"小红书图片 · 从第 {offset + 1} 张开始，本批收到 {len(images or [])} 张，归汀解码 {receipt['count']} 张，已识别 {total} 张 · {status}",
                flush=True,
            )
        else:
            print(f"小红书 · {step} · {status} · {total} 条", flush=True)
        return receipt["count"]

    async def lookup(step, action, choice):
        try:
            rows = await asyncio.wait_for(reader.execute({"action": action, "choice": choice}), 56)
        except Exception as exc:  # noqa: BLE001 - never log raw site errors
            await report(step, reason(exc))
            return []
        if step == "profile":
            valid = any(row.get("kind") != "user" for row in rows)
        else:
            valid = bool(rows)
        await report(step, "ready" if valid else "no_visible_matches")
        return rows

    if url is None:
        await check_directory(reader, report)
        return
    profile_rows = await lookup("profile", "xhs_profile", url)
    post = next((r["url"] for r in profile_rows if r.get("kind") != "user"), None)
    target = next((r["url"] for r in profile_rows if r.get("kind") == "user"), None)
    cursor = 0
    seen = set()
    retried = False
    # A single diagnostic sample, not a browsing limit.
    while post and cursor < 20:
        job = {
            "action": "xhs_more" if cursor else "xhs_read",
            "choice": post + ("#" + str(cursor) if cursor else ""),
        }
        try:
            rows = await asyncio.wait_for(reader.execute(job), 56)
        except Exception as exc:  # noqa: BLE001
            await report("images", reason(exc), offset=cursor)
            break
        item = rows[0] if rows else {}
        images = item.get("images") or []
        state = item.get("image_status") or ("ready" if images else "unreported")
        total = item.get("observed_image_count", 0)
        if any(hash(image) in seen for image in images) or len(set(images)) != len(images):
            await report("images", "duplicate", offset=cursor, total=total)
            break
        count = await report("images", state, images=images, offset=cursor, total=total)
        seen.update(hash(image) for image in images)
        if count != len(images) or item.get("next_offset") != cursor + len(images):
            break
        if not images and (retried or state not in RETRY_IMAGES):
            break
        retried = not images
        cursor += len(images)
    await check_directory(reader, report)
    if target:
        await lookup("profile_list", "xhs_following", target + "#1")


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
            response = await asyncio.to_thread(send, device, "wait", visual=READER_VERSION)
            job = response.get("job")
            if job and job.get("action") == "interaction":
                await interact(reader, device, job["id"])
            elif job:
                try:
                    rows = await asyncio.wait_for(
                        reader.execute(job),
                        55 if job["action"] in DETAILS + DIRECTORY else 31,
                    )
                    if not rows and job["action"] in DETAILS:
                        rows = [{"read_status": "page_unavailable"}]
                except Exception as exc:  # noqa: BLE001 - never forward browser text or page URLs
                    rows = [{"read_status": reason(exc)}]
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
        print(
            "已更新潮间带用户搜索翻页和自己的关注列表，保留原配对。稍后刷新「订阅」页。互动只在归汀逐条确认后执行。"
        )
        if verify_url:
            directory_only = verify_url == "check-directory"
            xhs = bool(short_profile(verify_url))
            args = ["check-directory"] if directory_only else ["check-xhs" if xhs else "check-x", verify_url]
            try:
                subprocess.run(
                    [str(python), "-I", str(target), *args],
                    check=True,
                    timeout=215 if directory_only else 320 if xhs else 85,
                    stderr=subprocess.DEVNULL,
                )
            except subprocess.SubprocessError:
                print("读取器已升级。这次验证未完成。")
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
    elif sys.argv[1:] == ["check-directory"]:
        asyncio.run(check_xhs())
    elif sys.argv[1:] == ["upgrade", "check-directory"]:
        install(upgrade=True, verify_url="check-directory")
    elif sys.argv[1:] == ["upgrade"]:
        install(upgrade=True)
    elif (
        len(sys.argv) == 3
        and sys.argv[1] == "upgrade"
        and sys.argv[2]
        and sys.argv[2] in (public_url("x", sys.argv[2]), short_profile(sys.argv[2]))
    ):
        install(upgrade=True, verify_url=sys.argv[2])
    elif len(sys.argv) == 3 and sys.argv[1] == "check-xhs":
        asyncio.run(check_xhs(sys.argv[2]))
    elif len(sys.argv) == 3 and sys.argv[1] == "check-x":
        asyncio.run(check_x(sys.argv[2]))
    else:
        sys.exit(
            "Usage: tide_reader.py install|upgrade [check-directory or public X post or XHS profile share URL]|check-directory|check-x URL|check-xhs URL"
        )
