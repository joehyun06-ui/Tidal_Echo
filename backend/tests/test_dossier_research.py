"""Synthetic HTTP, isolated providers, no access to accounts or production."""
import asyncio
import json
import secrets
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend import dossier_research as r, web_dossier as d, web_elevenlabs as voice
from backend.tests import test_web_journal as jt

A, B = "https://www.theguardian.com/northbridge", "https://www.fbi.gov/story"
FRAGMENTS = ["The Northbridge gallery was closed", "The theft at Northbridge took place"]
DOCS = [dict(url=url, domain=r.publisher(url), text=(text+" on Monday afternoon. ")*20)
        for url, text in zip((A, B), FRAGMENTS)]


def answer():
    return {"title":"雾里的钟声", "place":"北桥 · 1910", "evidence":FRAGMENTS.copy(),
            "pages":[dict(title="第"+str(i)+"段", text=("天色还早，画廊外面的人已经在等着开门了。"*4)+str(i),
                          person="馆员与访客", clue="确定 · 画廊关门" if i<4 else "隐藏信息") for i in range(1,5)]}


class Research(unittest.IsolatedAsyncioTestCase):
    turn = jt.Journal.turn

    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))/"relay.db"
        self.provider = "api"
        self.authority = SimpleNamespace(row_for_session=lambda sid: dict(provider=self.provider),
                                         provider_for_session=lambda sid:self.provider)
        self.model = AsyncMock(return_value={"outcome":"success","text":json.dumps(answer())})
        self.worker = r.Worker(SimpleNamespace(RELAY_DB=self.path,run_model=self.model),
            SimpleNamespace(_session_lock=threading.RLock(),session_authority=self.authority),
            SimpleNamespace(generation_enabled=True), None)
        self.research = self.enterContext(patch.object(r,"discover",new_callable=AsyncMock))
        self.research.return_value = ("unique","Northbridge",DOCS)
        self.native = self.enterContext(patch("backend.web_codex_rewrite.generate",new_callable=AsyncMock))
        self.native.return_value = self.model.return_value
        self.read()

    def read(self):
        return d.owner(self.path, {"op":"read"})

    def write(self, op, **extra):
        s = self.read()
        return d.owner(self.path, dict({"op":op,"rev":s["rev"],"id":s["active"]},**extra))

    def start(self, **kw):
        self.ticket = secrets.token_hex(16)
        data = dict(op="research",sid="a",provider=self.provider,ticket=self.ticket,rev=self.read()["rev"])
        return d.owner(self.path,{**data,**kw})

    async def test_api_encrypted_archive_visibility_and_voice(self):
        self.write("open", id="folio01")
        self.write("note",note="私人推理不可上传")
        self.assertEqual(self.start()["research"]["stage"],"queued")
        await self.worker.tick()
        self.model.assert_awaited_once()
        self.native.assert_not_called()
        self.assertNotIn("私人推理",str(self.model.await_args))
        self.assertFalse(self.model.await_args.kwargs["allow_fallback"])
        s = self.read()
        ref = s["research"]["ref"]
        self.assertEqual(s["active"],"folio01")
        self.assertEqual(len(s["cases"]),3)
        self.assertEqual(s["cases"][-1]["read"],0)
        self.assertNotIn("隐藏信息",str(s))
        self.assertNotIn(A,str(s))
        self.assertNotIn(A.encode(),self.path.read_bytes())
        s = self.write("open",id=ref)
        self.assertEqual(s["pages"][0]["title"],"第1段")
        self.turn("讨论卷宗线索")
        from backend import web_mcp_chat as mcp
        reply = await mcp.prepare(self.path,"a",1).invoke(d.NAME,{"action":"inspect"})
        self.assertIn("第1段",reply)
        self.assertNotIn("隐藏信息",reply)
        self.write("next")
        self.assertNotIn("sources",self.write("next"))
        vault=voice.cipher(voice.key_file(self.path),create=True)
        voice.save(self.path,voice.current(self.path),token=vault.encrypt(b"only-test-key-000"),verified=1,
                   config=json.dumps(dict(voice.DEFAULT,voice_id="fixture-voice")))
        self.write("auto",enabled=True)
        with patch.object(voice,"synthesize",new_callable=AsyncMock,return_value=b"audio") as synth:
            with self.assertRaisesRegex(r.Error,"sealed"):
                await d.narrate(self.path,dict(op="audio",rev=self.read()["rev"],id=ref,page=4,retry=False))
            await d.narrate(self.path,dict(op="audio",rev=self.read()["rev"],id=ref,page=2,retry=False))
            self.assertEqual(synth.await_args.args[2],answer()["pages"][1]["text"])
        s = self.write("reveal")
        self.assertIn("隐藏信息",str(s))
        self.assertEqual(s["sources"],[["theguardian.com",A],["fbi.gov",B]])

    async def test_codex_one_ephemeral_request_and_seen(self):
        self.provider = "codex"
        self.start()
        await asyncio.gather(self.worker.tick(),self.worker.tick())
        self.model.assert_not_called()
        self.native.assert_awaited_once()
        self.assertEqual(self.native.await_args.args[1:3],("a","mist-"+self.ticket))
        self.assertEqual(self.read()["research"]["stage"],"ready")
        self.research.side_effect = r.Error("sources")
        self.start()
        await self.worker.tick()
        self.assertEqual(self.research.await_args.args[0],{"unique"})
        self.assertEqual(self.read()["research"]["stage"],"sources")
        self.native.assert_awaited_once()

    async def test_dedup_stale_and_cancel(self):
        s = self.start()
        ticket = self.ticket
        with self.assertRaisesRegex(r.Error,"research_busy"):
            self.start()
        with self.assertRaisesRegex(r.Error,"changed"):
            self.start(rev=0)
        d.owner(self.path,dict(op="cancel",rev=s["rev"],ticket=ticket))
        await self.worker.tick()
        self.research.assert_not_called()
        with self.assertRaisesRegex(r.Error,"changed"):
            self.start(ticket=ticket)
        self.assertEqual(self.read()["research"]["stage"],"cancelled")

    async def test_cancel_during_generation_discards_result(self):
        s = self.start()
        async def cancel(*args,**kwargs):
            d.owner(self.path,dict(op="cancel",rev=s["rev"],ticket=self.ticket))
            return self.native.return_value
        self.model.side_effect=cancel
        await self.worker.tick()
        self.assertEqual(len(self.read()["cases"]),2)
        self.assertEqual(self.read()["research"]["stage"],"cancelled")

    async def test_search_setting_rechecked_before_spend(self):
        self.start()
        with d.transaction(self.path) as (db,_):
            r.public_web.change(db,"a",dict(sid="a",op="web_search",value="off",rev=0))
        await self.worker.tick()
        self.research.assert_not_called()
        with self.assertRaisesRegex(r.Error,"search_off"):
            self.start()
        self.model.assert_not_called()

    async def test_changed_session_and_duplicate_inputs(self):
        self.start()
        self.provider="codex"
        await self.worker.tick()
        self.research.assert_not_called()
        self.assertEqual(self.read()["research"]["stage"],"session")
        with self.assertRaises(r.Error):
            self.start(url="https://bad.invalid")
        self.start()
        with patch.object(r,"time",SimpleNamespace(time=lambda:9999999999)):
            self.assertEqual(self.read()["research"]["stage"],"timeout")
            await self.worker.tick()
        self.native.assert_not_called()

    async def test_model_rejected_no_retries(self):
        self.start()
        self.model.return_value["text"]='{"reject":true}'
        await self.worker.tick()
        await self.worker.tick()
        self.assertEqual(self.read()["research"]["stage"],"evidence")
        self.assertEqual(len(self.read()["cases"]),2)
        self.model.assert_awaited_once()

    def test_untrusted_models(self):
        for key,value in [("evidence",["fabricated","fabricated"]),("title","图书馆 https://bad.invalid"),
                          ("pages",answer()["pages"][:2]),("urls",[A]),("place","<script>地点")]:
            with self.assertRaisesRegex(r.Error,"evidence"):
                r.parse(json.dumps({**answer(),key:value}),DOCS)
        with self.assertRaisesRegex(r.Error,"evidence"):
            r.parse(json.dumps(answer()),[DOCS[0],dict(DOCS[1],url=A)])

    async def test_discovery_only_publisher_reports_and_distinct_case(self):
        async def fake(url,permit):
            self.assertTrue(permit(url))
            if url in (A,B):
                return url,"<html><article><p>"+DOCS[int(url==B)]["text"]+"</p></article></html>"
            if url.endswith("Northbridge_heist"):
                return url,"".join('<cite><a class="external" href="'+u+'">report</a></cite>'
                                   for u in (A,B,"http://localhost", "https://www.fbi.gov.evil.com"))
            if url.startswith(r.WIKI+"List_") or url==r.WIKI+"Art_theft":
                return url,'<a href="/wiki/Northbridge_heist">lead</a>'
            return None
        with patch.object(r,"get",side_effect=fake), patch.object(r,"discover",ORIGINAL):
            key,name,docs=await r.discover(set(),AsyncMock())
            self.assertEqual(name,"Northbridge heist")
            self.assertEqual({doc["url"] for doc in docs},{A,B})
            with self.assertRaisesRegex(r.Error,"sources"):
                await r.discover({key},AsyncMock())

    def test_url_policy_and_duplicate_publishers(self):
        for u in ["https://127.0.0.1","https://bbc.com.attacker.org","https://x.com",
                  "https://www.bbc.com/?token=1","https://user@bbc.co.uk/","http://bbc.com"]:
            self.assertFalse(r.publisher(u))
        self.assertEqual(r.publisher("https://www.bbc.co.uk/a"),r.publisher("https://bbc.com/b"))
        self.assertFalse(r.wiki("https://en.wikipedia.org.evil.com/wiki/Heist"))


ORIGINAL = r.discover
