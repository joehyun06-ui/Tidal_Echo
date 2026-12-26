"""Synthetic, local-only two-reader and fake-provider exercises."""
import io
import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException
from PIL import Image

from backend import private_inline, web_bubbles as b, web_private_room as room
from backend.tests import test_web_blackbox as base

BID = "a" * 32
AUTO = dict(action="珍藏", title="折纸的下午", category="纪念", text="第一次把纸折得这么齐", include_reply=True, before=0)


def frame(prompt, **cmd):
    ticket = re.search(r'"gt_bubble":"([a-f0-9]+)"', prompt)[1]
    return "正文。\n<gt-bubble>" + json.dumps(dict(gt_bubble=ticket, **(cmd or AUTO)),
                                              ensure_ascii=False) + "</gt-bubble>"


def pick(line, span=None):
    return dict(id=line["id"], hash=line["hash"], range=span)


def create(lines, **kw):
    return dict(op="create", sid="s", id=BID, title="书签甲", picks=lines, mine="私有扉页", ask=False) | kw


def enabled(path, sid="s"):
    return b.owner(path, dict(op="toggle", sid=sid, rev=0, enabled=True))


class API(unittest.IsolatedAsyncioTestCase):
    setUp = base.API.setUp
    asyncSetUp = base.API.asyncSetUp
    say = base.API.say
    start = base.API.start

    def q(self, op, **kw):
        return b.owner(self.path, dict(op=op, **kw))

    def choose(self):
        return self.q("choose", sid="s", anchor=0)["lines"]

    async def test_drawer_private_fields_and_older_clients(self):
        self.reply = lambda _: "明天再来"
        await self.say("山边的小房子")
        data = create([pick(self.choose()[0])], category="旧时光", my_reason="沿路的丁香", ask=True)
        for extra in ({"ai_reason":"不能代写"}, {"category":"x"*21}, {"category":"无\n效"}, {"my_reason":"x"*601}):
            with self.assertRaises(b.Error):
                b.owner(self.path, data | extra)
        item = b.owner(self.path, data)["item"]
        edited = self.q("edit", id=BID, title="新题", mine="我的经过", rev=item["rev"])["item"]
        self.assertEqual((edited["category"], edited["my_reason"]), ("旧时光", "沿路的丁香"))
        row, = self.q("list", cursor="")["items"]
        self.assertEqual(row["category"], "旧时光")
        self.assertNotIn("沿路的丁香", str(row))
        self.assertNotIn("旧时光".encode(), self.path.read_bytes())
        self.reply = lambda p: frame(p, action="前情", text="当时正在等车")
        await self.say("风停了")
        for private in ("旧时光", "沿路的丁香", "我的经过"):
            self.assertNotIn(private, str(self.calls))
        saved = self.q("open", id=BID)["item"]
        self.assertEqual((saved["ai_preface"], saved["my_reason"]), ("当时正在等车", "沿路的丁香"))
        with self.assertRaises(b.Error):
            self.q("edit", id=BID, rev=1, title="覆盖", mine="", category="", my_reason="")
        updated = self.q("edit", id=BID, rev=saved["rev"], title="新题", mine="", category="", my_reason="")["item"]
        self.assertEqual((updated["category"], updated["my_reason"], updated["ai_preface"]), ("", "", "当时正在等车"))

    async def test_old_automatic_reason_survives_reclassification_and_preface(self):
        self.reply = lambda _: "留下来"
        await self.say("老照片")
        lines = self.choose()
        with room.transaction(self.path) as db:
            key = b.secret(self.path, db)
            old = b.make("s", b.rel.freeze(db)["relationship_id"], BID, "ai", "原题", lines)
            for name in ("category", "my_reason", "ai_reason"):
                del old[name]
            old["theirs"] = "院子的第一场雪"
            b.save(db, key, old)
        before = self.q("open", id=BID)["item"]
        self.assertEqual((before["category"], before["ai_preface"], before["ai_reason"]), ("", "", "院子的第一场雪"))
        self.q("edit", id=BID, rev=1, title="原题", mine="", category="冬日", my_reason="窗外")
        self.q("ask", id=BID, rev=2, value=True)
        self.reply = lambda p: frame(p, action="前情", text="那次我们在花园")
        await self.say("早晨好")
        result = self.q("open", id=BID)["item"]
        self.assertEqual([result[k] for k in ("category","my_reason","ai_reason","ai_preface")],
                         ["冬日","窗外","院子的第一场雪","那次我们在花园"])
        self.assertNotIn("院子的第一场雪", str(self.calls))

    async def test_automatic_category_only_accepts_the_fixed_choices(self):
        enabled(self.path)
        self.reply = lambda p: frame(p, **(AUTO | {"category":"不应写入的模型文本"}))
        await self.say("第一句")
        self.assertFalse(self.q("list", cursor="")["items"])
        self.reply = lambda p: frame(p, **{k:v for k,v in AUTO.items() if k!="category"})
        await self.say("第二句")
        self.assertEqual(self.q("list", cursor="")["items"][0]["category"], "")

    async def test_oldest_across_pages_and_only_opening_clears_fog(self):
        self.reply = lambda p: "第二句"
        await self.say("一行文字")
        lines = self.choose()
        with room.transaction(self.path) as db:
            scope = b.rel.freeze(db)["relationship_id"]
            key = b.secret(self.path, db)
            for index in range(65):
                entry = b.make("s", scope, f"{index:032x}", "user", str(index), lines)
                entry["touched"] = 1000 + index
                b.save(db, key, entry)
        first = self.q("list", cursor="")
        self.assertEqual([x["title"] for x in first["oldest"]], ["0", "1", "2"])
        rest = self.q("list", cursor=first["cursor"])
        self.assertEqual([int(x["title"]) for x in first["items"]+rest["items"]], list(range(64,-1,-1)))
        self.assertEqual(rest["cursor"], "")
        with patch.object(b, "now", return_value=9999):
            self.q("open", id="0"*32)
        next_page = self.q("list", cursor="")
        self.assertEqual(next_page["items"][0]["touched"], 9999)
        self.assertEqual([x["touched"] for x in next_page["oldest"]], [1001, 1002, 1003])

    async def test_invited_excerpt_does_not_cross_into_other_outputs(self):
        self.reply = lambda p: "第二句"
        await self.say("浅蓝色的远山")
        b.owner(self.path, create([pick(self.choose()[0])]))
        self.q("comment", id=BID, rev=1, text="请记得山间的雪", share=True, parent="")
        base.manage(self.path, "enable", 0)
        def respond(prompt):
            answer = base.frame(prompt, body="收到了。浅蓝色的远山",
                                **dict(base.NEW, reason="请记得山间的雪"))
            return answer + "\n" + frame(prompt, action="回复", text="等冬天一起去看。").split("\n")[1]
        self.reply = respond
        result = await self.say("早上好")
        self.assertNotIn("浅蓝色的远山", result["text"])
        self.assertEqual(base.items(self.path), [])
        self.assertEqual(self.q("open", id=BID)["item"]["comments"][-1]["text"], "等冬天一起去看。")

    def test_hidden_frame_across_stream_boundaries(self):
        raw = frame('{"gt_bubble":"abcd"}')
        for n in range(3, len(raw)+1):
            self.assertEqual(private_inline.project(raw[:n], live=True)[0], "正文。")
        for bad in (raw[:-1], raw+raw, raw.replace("<gt-bubble>", ""), raw.replace("<","&lt;")):
            keeps = []
            self.assertEqual(private_inline.project(bad, keeps=keeps), ("正文。", None))
            self.assertFalse(keeps)
        self.assertTrue(private_inline.private_arguments({"text": raw}, "xyz"))

    async def test_snapshots_are_exact_immutable_and_fail_closed(self):
        self.reply = lambda p: "看见了"
        await self.say("a🌙睡前")
        await self.say("另一扇窗", "s2")
        await self.say("不要纳入的窗口", pending_eligible=False)
        self.assertEqual([x["text"] for x in self.choose()], ["a🌙睡前", "看见了"])
        first, last = self.choose()
        for invalid in (pick(first) | dict(hash="bad"), pick(first, dict(start=1, end=2)),
                        pick(self.q("choose", sid="s2", anchor=0)["lines"][0])):
            with self.assertRaises(ValueError):
                b.owner(self.path, create([invalid]))
        item = b.owner(self.path, create([pick(first, dict(start=1, end=3))], ask=True))["item"]
        self.assertEqual(item["lines"][0]["text"], "🌙")
        with room.transaction(self.path) as db:
            db.execute("UPDATE messages SET text='改过' WHERE id=?", (first["id"],))
        item = self.q("extend", id=BID, rev=1, picks=[pick(last)])["item"]
        self.assertFalse(item["ask"])
        self.assertEqual([x["text"] for x in item["lines"]], ["🌙", "看见了"])
        with self.assertRaises(b.Error):
            self.q("delete", id=BID, rev=1)
        with room.transaction(self.path) as db:
            db.execute("DELETE FROM messages")
        self.assertEqual(self.q("open", id=BID)["item"]["lines"], item["lines"])
        self.assertNotIn("私有扉页".encode(), self.path.read_bytes())

    async def test_auth_only_photo_binding_no_store_erasure(self):
        self.reply = lambda p: "蓝色"
        await self.say("色卡")
        def auth(req):
            if req.headers.get("authorization") != "Bearer local":
                raise HTTPException(401)
        app = FastAPI()
        b.install(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth))
        buf = io.BytesIO()
        Image.new("RGB", (41, 20), "blue").save(buf, "PNG")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            uri = "/app/bubbles"
            for op in ("list", "photo", "delete"):
                res = await client.post(uri, json=dict(op=op))
                self.assertEqual(res.status_code, 401)
                self.assertIn("no-store", res.headers["cache-control"])
            client.headers["authorization"] = "Bearer local"
            data = create([pick(x) for x in self.choose()])
            self.assertEqual((await client.post(uri, json=dict(**data, author="ai"))).status_code, 400)
            res = await client.post(uri, data={"data":json.dumps(data)}, files={"photo":("x", buf.getvalue())})
            self.assertEqual(res.status_code, 200, res.text)
            pid, = res.json()["item"]["photos"]
            photo = dict(op="photo", id=BID, photo=pid, thumb=False)
            pic = await client.post(uri, json=photo)
            self.assertEqual(pic.headers["content-type"], "image/jpeg")
            self.assertIn("no-store", pic.headers["cache-control"])
            self.assertNotIn(pic.content, self.path.read_bytes())
            self.assertEqual((await client.post(uri, json=photo | dict(id="b"*32))).status_code, 404)
            self.q("delete", id=BID, rev=1)
            self.assertEqual((await client.post(uri, json=photo)).status_code, 404)
            with room.transaction(self.path) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM gt_bubble_images").fetchone()[0], 0)

    async def test_addressed_only_and_only_in_original_conversation(self):
        self.reply = lambda p: "好呀"
        await self.say("蓝色的纸船")
        b.owner(self.path, create([pick(self.choose()[0])], ask=True))
        parent = self.q("comment", id=BID, rev=1, text="仅给自己读", share=False, parent="")["item"]["comments"][0]
        self.q("comment", id=BID, rev=2, text="特意分享的一句", share=True, parent=parent["id"])
        await self.say("随便聊聊", "s2")
        self.assertNotIn("gt_bubble", str(self.calls[-1]))
        self.reply = lambda p: frame(p, action="前情", text="那天折了一艘船")
        await self.say("下午好")
        self.assertNotIn("特意分享的一句", str(self.calls[-1]))
        self.assertEqual(self.q("open", id=BID)["item"]["theirs"], "那天折了一艘船")
        self.reply = lambda p: frame(p, action="回复", text="我也很喜欢")
        await self.say("下午的雨停了")
        self.assertIn("特意分享的一句", str(self.calls[-1]))
        for private in ("仅给自己读", "私有扉页", "书签甲", "那天折了一艘船"):
            self.assertNotIn(private, str(self.calls))
        items = self.q("open", id=BID)["item"]["comments"]
        self.assertEqual(items[2]["parent"], items[1]["id"])
        self.assertFalse(items[1]["pending"])
        self.assertNotIn("gt_bubble", str(self.events))
        self.assertNotIn("我也很喜欢", str(self.events))
        self.reply = lambda p: "继续"
        await self.say("晚上好")
        self.assertNotIn("gt_bubble", str(self.calls[-1]))

    async def test_blackbox_and_bubble_frames_do_not_copy_one_another(self):
        enabled(self.path)
        base.manage(self.path, "enable", 0)
        def copied(prompt):
            copied = dict(AUTO, text=base.WHY)
            return base.frame(prompt) + "\n" + frame(prompt, **copied).split("\n")[1]
        self.reply = copied
        self.assertEqual((await self.say("放在窗边吧"))["text"], "好呀。")
        self.assertEqual(len(base.items(self.path)), 1)
        self.assertEqual(self.q("list", cursor="")["items"], [])
        self.reply = lambda p: frame(p, **dict(AUTO, title=base.WHY))
        await self.say("再折一个吧")
        self.assertEqual(self.q("list", cursor="")["items"], [])
        self.reply = frame
        await self.say("再试一次")
        self.assertEqual(len(self.q("list", cursor="")["items"]), 1)
        self.assertNotIn(base.WHY, str(self.events))

    async def test_no_replays_after_silence_or_withdrawal(self):
        self.reply = lambda p: "今天是晴天"
        await self.say("早安")
        b.owner(self.path, create([pick(self.choose()[0])]))
        c = self.q("comment", id=BID, rev=1, text="撤回这句", share=True, parent="")["item"]["comments"][0]
        self.q("withdraw", id=BID, rev=2, comment=c["id"])
        self.q("comment", id=BID, rev=3, text="只送达一次", share=True, parent="")
        await self.say("早饭")
        self.assertIn("只送达一次", str(self.calls[-1]))
        self.assertNotIn("撤回这句", str(self.calls[-1]))
        await self.say("午饭")
        self.assertNotIn("只送达一次", str(self.calls[-1]))
        self.assertFalse(self.q("open", id=BID)["item"]["comments"][0]["shared"])

    async def test_auto_is_optional_once_and_rechecked_before_commit(self):
        self.reply = lambda p: "好"
        await self.say("一张纸")
        self.assertNotIn("gt_bubble", str(self.calls))
        enabled(self.path)
        await self.say("这句话不要保存")
        self.assertNotIn("gt_bubble", str(self.calls[-1]))
        self.reply = frame
        self.assertEqual((await self.say("折纸"))["text"], "正文。")
        self.assertIn("带最近 0 条", str(self.calls[-1]))
        listing = self.q("list", cursor="")["items"]
        one, = listing
        item = self.q("open", id=one["id"])["item"]
        self.assertEqual([x["text"] for x in item["lines"]], ["折纸", "正文。"])
        self.assertEqual(item["theirs"], AUTO["text"])
        self.assertEqual((item["category"], item["ai_reason"], item["ai_preface"]), ("纪念", AUTO["text"], ""))
        self.assertEqual(item["author"], "ai")
        self.assertNotIn(AUTO["text"], str(self.events))
        def revoke(p):
            self.q("toggle", sid="s", rev=1, enabled=False)
            return frame(p)
        self.reply = revoke
        await self.say("窗台上的花")
        self.assertEqual(len(self.q("list", cursor="")["items"]), 1)


class Codex(unittest.IsolatedAsyncioTestCase):
    setUp = base.Codex.setUp
    native_fixture = base.Codex.native_fixture
    start_web_chat = base.Codex.start_web_chat
    start_companion = base.Codex.start_companion

    async def test_one_real_turn_one_optional_entry(self):
        def respond(request, n, reply):
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = frame(str(request["input"]))
            return reply
        sid = "bubble-native"
        enabled(self.relay, sid)
        foundation, _, send = await self.start_companion(sid, respond)
        try:
            await send("一起折纸")
            self.assertNotIn("gt_bubble", str(self.runtime.progress.turns))
            row, = b.owner(self.relay, dict(op="list", cursor=""))["items"]
            self.assertEqual((row["title"], row["lines"]), (AUTO["title"], 2))
            self.assertEqual(row["category"], "纪念")
            item = b.owner(self.relay, dict(op="open", id=row["id"]))["item"]
            self.assertEqual(item["ai_reason"], AUTO["text"])
        finally:
            await foundation.close()
