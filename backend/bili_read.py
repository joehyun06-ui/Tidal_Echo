"""Read-only adapter for the private co-watching page.

All platform traffic uses fixed GET routes. Playback state, the queue and
annotations have no corresponding upstream operations. No platform cookies
are passed to image hosts, media sources, model tools or the browser.
"""

import asyncio
import html
import io
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from .web_mcp_credentials import cipher
from .web_worlds import Error, check, ident, keys, number

API = "https://api.bilibili.com"
PASSPORT = "https://passport.bilibili.com"
QR = "/x/passport-login/web/qrcode/"
# The API stays on passport. Only the scan destination in its response varies.
SCAN_PAGES = frozenset(
    {
        ("account.bilibili.com", "/h5/account-h5/auth/scan-web"),
        ("passport.bilibili.com", "/h5-app/passport/login/scan"),
    }
)
BV = re.compile(r"BV[0-9A-Za-z]{10}")
WORD = re.compile(r"[a-zA-Z0-9_~-]{5,140}")
READ = frozenset(
    (
        "/x/web-interface/view",
        "/x/web-interface/popular",
        "/x/web-interface/search/type",
        "/x/player/playurl",
        "/x/player/v2",
        "/x/web-interface/history/cursor",
        "/x/v3/fav/folder/created/list-all",
        "/x/v3/fav/resource/list",
        "/x/polymer/web-dynamic/v1/feed/all",
        "/x/relation/followings",
        "/x/v2/reply",
        "/x/web-interface/nav",
    )
)
ASSETS = ("bilivideo.com", "bilivideo.cn")
UA = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Version/18.0 Safari/537.36",
    "Referer": "https://www.bilibili.com/",
}


def safe_asset(url, hosts=ASSETS):
    if not isinstance(url, str) or not 1 <= len(url) < 8192 or re.search(r"[\x00-\x20\\]", url):
        return ""
    if url.startswith("//"):
        url = "https:" + url
    if url.startswith("http://"):
        url = "https://" + url[7:]
    u = urlsplit(url)
    if (
        u.scheme == "https"
        and u.hostname
        and u.netloc == u.hostname
        and not u.fragment
        and re.fullmatch("[a-zA-Z0-9.-]+", u.hostname)
        and any(u.hostname.endswith("." + host) for host in hosts)
    ):
        return url
    return ""


def plain(value, size=100):
    text = html.unescape(re.sub("<[^>]*>", "", str(value or "")))
    return " ".join(text.split())[:size]


def pos(value):
    return min(int(value), 10**16) if re.fullmatch(r"[0-9]{1,16}", str(value)) else 0


def video_id(value):
    check(isinstance(value, str) and BV.fullmatch(value))
    return value


def entry(d):
    if not isinstance(d, dict):
        return None
    h = d.get("history") or {}
    bv = d.get("bvid") or h.get("bvid") or d.get("bv_id") or ""
    if not BV.fullmatch(str(bv)):
        return None
    owner = d.get("owner") or d.get("upper") or {}
    duration = d.get("duration") or d.get("duration_text") or ""
    if isinstance(duration, int):
        duration = f"{duration // 60}:{duration % 60:02d}"
    return {
        "bv": bv,
        "part": max(1, min(1000, pos(h.get("page")))),
        "title": plain(d.get("title")) or bv,
        "seconds": pos(d.get("progress")),
        "cover": safe_asset(d.get("pic") or d.get("cover"), ("hdslb.com",)),
        "duration": plain(duration, 12),
        "up": plain(d.get("author") or d.get("author_name") or owner.get("name"), 40),
    }


def rows(items):
    return [v for row in (items or [])[:32] if (v := entry(row))][:20]


def secret_file(path):
    return Path(str(path) + ".bili.sqlite3")


def account(path, scope, update=False, value=None):
    p = secret_file(path)
    if not update and not p.exists():
        return None
    with closing(sqlite3.connect(p, timeout=3)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS account (scope TEXT PRIMARY KEY, sealed BLOB NOT NULL)")
        if update:
            db.execute("DELETE FROM account")
            if value:
                blob = cipher(p, create=True).encrypt(json.dumps(value).encode())
                db.execute("INSERT INTO account VALUES(?,?)", (scope, blob))
            return
        old = db.execute("SELECT sealed FROM account WHERE scope=?", (scope,)).fetchone()
        if old:
            return json.loads(cipher(p).decrypt(old[0]))


class Source:
    def __init__(self, path, transport=None):
        self.path, self.transport = path, transport
        self.pending = self.scanned = None
        self.guard = asyncio.Lock()
        self.streams, self.choices, self.times = {}, {}, []
        self.pause = 0
        self.parallel = asyncio.Semaphore(3)
        self.media_limit = asyncio.Semaphore(3)
        self.epoch = 0

    def expire_qr(self, flow):
        if self.pending and self.pending[1] == flow:
            self.pending = self.scanned = None

    def revoke(self):
        self.pending = self.scanned = None
        self.choices.clear()
        self.streams.clear()
        self.epoch += 1

    def http(self):
        return httpx.AsyncClient(
            timeout=12, transport=self.transport, trust_env=False, follow_redirects=False, headers=UA
        )

    def throttle(self):
        now = time.monotonic()
        self.times = [t for t in self.times if now - t < 60]
        check(now >= self.pause and len(self.times) < 50, "limited", 429)
        self.times.append(now)

    def gate(self, value):
        if value in (401, 403, 412, 429, -352, -412, -509, -403):
            self.pause = time.monotonic() + 600
            raise Error("limited", 429)

    async def read(self, path, params, cred=None, *, qr=False):
        check(path in ((QR + "generate", QR + "poll") if qr else READ))
        self.throttle()
        headers = {}
        if cred and not qr:
            headers["Cookie"] = "SESSDATA=" + cred["session"] + "; DedeUserID=" + cred["mid"]
        async with (
            self.parallel,
            self.http() as http,
            http.stream("GET", (PASSPORT if qr else API) + path, params=params, headers=headers) as r,
        ):
            self.gate(r.status_code)
            check(r.status_code == 200, "network", 502)
            raw = bytearray()
            async for chunk in r.aiter_bytes(65536):
                raw.extend(chunk)
                check(len(raw) <= 4 * 1024 * 1024, "network", 502)
            result = json.loads(raw)
            check(isinstance(result, dict), "network", 502)
            code = result.get("code")
            self.gate(code)
            check(code != -101, "expired", 409)
            check(code == 0 and isinstance(result.get("data"), dict), "unavailable", 422)
            d = result["data"]
            if d.get("v_voucher") or d.get("v_voucher_info"):
                self.gate(-352)
            if qr and path.endswith("poll") and d.get("code") == 0:
                cookies = {c.name: c.value for c in r.cookies.jar}
                sess, uid = cookies.get("SESSDATA", ""), cookies.get("DedeUserID", "")
                check(re.fullmatch(r"[A-Za-z0-9_.,%+=\-~]{8,1024}", sess) and pos(uid), "login_failed", 409)
                return {"code": 0, "session": sess, "mid": uid}
            return d

    async def login(self, scope, data):
        op = data["op"]
        async with self.guard:
            if op == "unlink":
                keys(data, "op")
                self.revoke()
                await asyncio.to_thread(account, self.path, scope, True, None)
                return {"signed": False}
            if op == "qr":
                keys(data, "op")
                import segno

                self.pending = self.scanned = None
                qr = await self.read(QR + "generate", {}, qr=True)
                url, key = qr.get("url"), qr.get("qrcode_key")
                check(
                    isinstance(url, str)
                    and len(url) <= 1500
                    and not re.search(r"[\x00-\x20\\#]", url)
                    and isinstance(key, str)
                    and WORD.fullmatch(key),
                    "login_failed",
                    409,
                )
                scan = urlsplit(url)
                check(
                    scan.scheme == "https"
                    and (scan.netloc, scan.path) in SCAN_PAGES
                    and parse_qs(scan.query, keep_blank_values=True).get("qrcode_key") == [key],
                    "login_failed",
                    409,
                )
                flow = secrets.token_hex(16)
                self.pending = (scope, flow, key, time.monotonic() + 175)
                asyncio.get_running_loop().call_later(175, self.expire_qr, flow)
                buf = io.BytesIO()
                segno.make_qr(url).save(buf, kind="png", scale=6)
                import base64

                return {"flow": flow, "png": base64.b64encode(buf.getvalue()).decode()}
            keys(data, "op", "flow")
            flow = ident(data["flow"])
            check(
                self.pending and self.pending[:2] == (scope, flow) and self.pending[3] > time.monotonic(),
                "qr_expired",
                409,
            )
            if op == "cancel":
                self.pending = self.scanned = None
                return {}
            if op == "bind":
                check(self.scanned, "qr_expired", 409)
                await asyncio.to_thread(account, self.path, scope, True, self.scanned)
                self.revoke()
                return {"signed": True}
            check(op == "poll")
            if not self.scanned:
                d = await self.read(QR + "poll", {"qrcode_key": self.pending[2]}, qr=True)
                if d["code"] in (86101, 86090):
                    return {"phase": "wait" if d["code"] == 86101 else "confirm"}
                check(d["code"] == 0, "qr_expired", 409)
                self.scanned = {"session": d["session"], "mid": d["mid"]}
            return {"phase": "bind", "suffix": self.scanned["mid"][-4:]}

    async def catalog(self, scope, data, cred):
        keys(data, "op", "tab", "page", "q")
        tab, page, q = data["tab"], number(data["page"]), data["q"]
        check(1 <= page <= 100 and isinstance(q, str) and len(q) <= 100)
        if tab in ("history", "following", "follows", "folders", "favorites"):
            check(cred, "login", 409)
        args = {"pn": page, "ps": 20}

        async def read(path, **kw):
            return await self.read(path, kw, cred)

        if tab == "hot":
            d = await read("/x/web-interface/popular", **args)
            return {"items": rows(d["list"]), "more": not d.get("no_more")}
        if tab == "search":
            check(q.strip())
            d = await read("/x/web-interface/search/type", search_type="video", keyword=q.strip(), page=page)
            return {"items": rows(d.get("result")), "more": pos(d.get("numPages")) > page}
        if tab == "history":
            check(not q or re.fullmatch(r"[0-9]{1,19}:[0-9]{1,14}", q))
            if q:
                args["max"], args["view_at"] = q.split(":")
            d = await read(
                "/x/web-interface/history/cursor",
                type="archive",
                ps=20,
                **{k: v for k, v in args.items() if k not in ("pn", "ps")},
            )
            c = d.get("cursor") or {}
            return {
                "items": rows(d["list"]),
                "next": f"{c['max']}:{c['view_at']}" if c.get("max") and d["list"] else "",
            }
        if tab == "following":
            check(not q or WORD.fullmatch(q))
            d = await read("/x/polymer/web-dynamic/v1/feed/all", type="video", offset=q, page=page)
            items = []
            for item in d.get("items") or []:
                m = item.get("modules", {})
                arc = ((m.get("module_dynamic") or {}).get("major") or {}).get("archive")
                if arc:
                    items.append(dict(arc, author=(m.get("module_author") or {}).get("name")))
            return {"items": rows(items), "next": plain(d.get("offset"), 96) if d.get("has_more") else ""}
        if tab == "follows":
            d = await read("/x/relation/followings", vmid=cred["mid"], **args)
            return {
                "authors": [plain(v.get("uname"), 40) for v in (d.get("list") or [])[:20]],
                "more": pos(d.get("total")) > page * 20,
            }
        if tab == "folders":
            d = await read("/x/v3/fav/folder/created/list-all", up_mid=cred["mid"])
            return {
                "folders": [
                    {"id": str(row["id"]), "title": plain(row["title"], 50)}
                    for row in (d.get("list") or [])[:100]
                    if pos(row.get("id"))
                ]
            }
        if tab == "favorites":
            check(pos(q))
            d = await read("/x/v3/fav/resource/list", media_id=q, **args)
            return {"items": rows(d.get("medias")), "more": bool(d.get("has_more"))}
        raise Error()

    async def fetch(self, scope, data):
        if data.get("op") == "status" and self.pending and self.pending[3] <= time.monotonic():
            self.expire_qr(self.pending[1])
        op = data.get("op")
        if op in ("qr", "poll", "bind", "unlink", "cancel"):
            return await self.login(scope, data)
        epoch = self.epoch
        cred = await asyncio.to_thread(account, self.path, scope)

        def valid():
            check(epoch == self.epoch, "changed", 409)

        if op == "status":
            keys(data, "op")
            return {
                "signed": bool(cred),
                "suffix": cred["mid"][-4:] if cred else "",
                "paused": max(0, int(self.pause - time.monotonic())),
                "pending": self.pending[1] if self.pending and self.pending[0] == scope else "",
            }
        if op == "catalog":
            result = await self.catalog(scope, data, cred)
            valid()
            return result
        if op == "short":
            keys(data, "op", "code")
            check(isinstance(data["code"], str) and re.fullmatch("[a-zA-Z0-9_-]{3,40}", data["code"]))
            self.throttle()
            async with self.http() as http:
                r = await http.head("https://b23.tv/" + data["code"])
            self.gate(r.status_code)
            u = urlsplit(r.headers.get("location", ""))
            m = re.fullmatch(r"/video/(BV[0-9A-Za-z]{10})/?", u.path)
            check(
                u.scheme == "https"
                and u.netloc in ("www.bilibili.com", "m.bilibili.com", "bilibili.com")
                and m,
                "short",
                422,
            )
            return {"bv": m[1], "part": max(1, min(1000, pos(parse_qs(u.query).get("p", ["1"])[0])))}
        now = time.monotonic()
        if op == "info":
            keys(data, "op", "bv")
            bv = video_id(data["bv"])
            d = await self.read("/x/web-interface/view", {"bvid": bv}, cred)
            valid()
            check(d.get("bvid") == bv and not (d.get("rights") or {}).get("pay"), "unavailable", 422)
            pages = [
                {"part": i, "cid": pos(p.get("cid")), "title": plain(p.get("part"), 70)}
                for i, p in enumerate((d.get("pages") or [d])[:1000], 1)
            ]
            self.choices = {k: v for k, v in self.choices.items() if v[0] > now}
            self.choices[(scope, bv)] = (now + 3600, pages, pos(d.get("aid")))
            return {
                "item": entry(d),
                "parts": [p["title"] for p in pages],
                "description": plain(d.get("desc"), 460),
            }
        check(op in ("play", "comments", "subtitles"))
        keys(data, "op", "bv", "part")
        bv, part = video_id(data["bv"]), number(data["part"])
        choice = self.choices.get((scope, bv))
        check(choice and choice[0] > now and 1 <= part <= len(choice[1]), "changed", 409)
        cid = choice[1][part - 1]["cid"]
        check(cid, "unavailable", 422)
        if op == "comments":
            d = await self.read(
                "/x/v2/reply", {"type": 1, "oid": choice[2], "pn": 1, "ps": 12, "sort": 2}, cred
            )
            valid()
            return {
                "comments": [
                    {
                        "by": plain((c.get("member") or {}).get("uname"), 32),
                        "text": plain((c.get("content") or {}).get("message"), 300),
                    }
                    for c in (d.get("replies") or [])[:12]
                ]
            }
        if op == "subtitles":
            d = await self.read("/x/player/v2", {"bvid": bv, "cid": cid}, cred)
            entries = (d.get("subtitle") or {}).get("subtitles") or []
            check(entries, "no_subs", 404)
            item = next((x for x in entries if "zh" in x.get("lan", "")), entries[0])
            url = safe_asset(item.get("subtitle_url"), ("hdslb.com", "bilibili.com"))
            check(url, "no_subs", 404)
            async with self.http() as http, http.stream("GET", url) as r:
                self.gate(r.status_code)
                check(r.status_code == 200, "no_subs", 404)
                raw = bytearray()
                async for chunk in r.aiter_bytes(32768):
                    raw.extend(chunk)
                    check(len(raw) <= 1536000, "no_subs", 404)
            valid()
            return {
                "cues": [
                    [float(c["from"]), float(c["to"]), plain(c["content"], 160)]
                    for c in json.loads(raw)["body"][:5000]
                    if 0 <= float(c["from"]) <= float(c["to"]) < 86400
                ]
            }
        d = await self.read(
            "/x/player/playurl",
            {
                "bvid": bv,
                "cid": cid,
                "qn": 64,
                "platform": "html5",
                "high_quality": 1,
                "fnver": 0,
                "fnval": 0,
            },
            cred,
        )
        valid()
        segments = d.get("durl") or []
        check(len(segments) == 1 and not d.get("is_preview") and not d.get("need_vip"), "player", 422)
        url, size = safe_asset(segments[0].get("url")), pos(segments[0].get("size"))
        check(url and 0 < size < 16 * 1024**3 and "mp4" in str(d.get("format", "mp4")), "player", 422)
        key = secrets.token_hex(16)
        self.streams = {k: v for k, v in list(self.streams.items())[-15:] if v[0] > now}
        self.streams[key] = (now + 5400, scope, url, size)
        return {"media": key, "url": url, "size": size, "quality": pos(d.get("quality"))}

    async def piece(self, scope, data):
        keys(data, "op", "media", "start", "end")
        item = self.streams.get(ident(data["media"]))
        check(item and item[0] > time.monotonic() and item[1] == scope, "changed", 409)
        start, end = number(data["start"]), number(data["end"])
        check(0 <= start <= end < item[3] and end - start < 2 * 1024 * 1024)
        check(time.monotonic() >= self.pause, "limited", 429)
        async with (
            self.media_limit,
            self.http() as http,
            http.stream("GET", item[2], headers={"Range": f"bytes={start}-{end}"}) as r,
        ):
            self.gate(r.status_code)
            check(
                r.status_code == 206 and r.headers.get("content-range") == f"bytes {start}-{end}/{item[3]}",
                "player",
                422,
            )
            buf = bytearray()
            async for chunk in r.aiter_bytes(65536):
                buf.extend(chunk)
                check(len(buf) <= end - start + 1, "player", 422)
            check(len(buf) == end - start + 1 and self.streams.get(data["media"]) == item, "player", 422)
            return bytes(buf)
