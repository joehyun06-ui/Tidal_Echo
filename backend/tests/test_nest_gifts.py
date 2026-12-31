"""V126. Local scripted generations and SQLite, no real provider or push delivery."""
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from backend import private_inline, trace_preferences, web_nest as nest, web_nest_gifts as gifts
from backend import web_private_room as room
from backend.tests import test_private_inline as f
from backend.tests.test_web_nest import new, act
from backend.web_worlds import Error

NOTE = dict(tag="音乐", title="下雨时听", text="A-QUIET-GIFT", url="https://example.org/sound")


def frame(prompt, note=NOTE, body="正文"):
    nonce, = re.findall(r'"gt_note":"([0-9a-f]{16})"', prompt)
    return body+'\n<gt-note>'+json.dumps(dict(gt_note=nonce, **note))+'</gt-note>'


PROSE = "窗台上留了一滴雨。**我记住了它。**\n\n它等到了太阳。"


def journal(prompt, text=PROSE, body="正文", **extra):
    nonce, = re.findall(r'"gt_diary":"([0-9a-f]{16})"', prompt)
    return body + '\n<gt-diary>' + json.dumps(dict(gt_diary=nonce, text=text, **extra)) + '</gt-diary>'


def diary(path):
    return nest.read(path, "diary", "")


def toggle_diary(path, rev, value):
    return nest.save(path, dict(op="diary", rev=rev, value=value))["diary"]


def switch(path, value=True, rev=0):
    return nest.save(path, dict(op="giving", value=value, rev=rev))["giving"]


def inbox(path):
    return nest.read(path, "note", "")


def view(path, r):
    return nest.save(path, dict(op="view", id=r["id"], rev=r["rev"]))["item"]


class Protocol(unittest.TestCase):
    def test_all_kinds_and_strict_payloads(self):
        for tag in gifts.TAGS:
            self.assertEqual(gifts.fields(dict(NOTE, tag=tag))["tag"], tag)
        for invalid in (dict(creator="ai"), dict(tag="通知"), dict(text=" "),
                        dict(tag="图片",url=""),dict(tag="帖子",url="http://example.org"),
                        dict(url="javascript:alert(1)"),dict(url="https://example.org/?token=123"),
                        dict(text="x"*501),dict(title="<gt-private>"),dict(url="https://u:p@example.org")):
            with self.assertRaises(ValueError):
                gifts.fields(dict(NOTE, **invalid))
        self.assertEqual(len(gifts.fields(dict(tag="短信", text="字"*3000))["text"]), 3000)

    def test_diary_protocol_and_partial_streams(self):
        raw = journal('{"gt_diary":"1234567890abcdef"}')
        for i in range(2,len(raw)+1):
            self.assertEqual(private_inline.project(raw[:i], live=True)[0], "正文")
        for malformed in (raw[:-1], raw+raw, raw+"extra", raw.replace('gt-diary','GT-DIARY'),
                          raw.replace('<gt-diary>',''), raw+'\n<gt-private>broken'):
            entries = []
            self.assertEqual(private_inline.project(malformed, diaries=entries), ("正文",None))
            self.assertFalse(entries)
        self.assertTrue(private_inline.private_arguments(dict(call=raw), "different"))
        for invalid in (dict(text=" "), dict(text="日记正文"), dict(text="x"*4001),
                        dict(text="a",creator="human"), dict(text="a",day="2000-01-01"),
                        dict(text="a",url="x"), dict(text="<gt-private>SECRET")):
            with self.assertRaises(ValueError):
                gifts.diary_fields(invalid)
        self.assertEqual(gifts.diary_fields(dict(text="绒绒：\n\n"+PROSE+"\n\n——哥哥")), {"text":PROSE})

    def test_stream_boundaries_and_invalid_suffixes(self):
        raw=frame('{"gt_note":"1234567890abcdef"}')
        for n in range(2,len(raw)+1):
            self.assertEqual(private_inline.project(raw[:n],live=True)[0],"正文")
        for malformed in (raw[:-1],raw+raw,raw+'excess',raw.replace('gt-note','GT-NOTE'),
                          raw.replace('<gt-note>',''),raw+'\n<gt-private>broken'):
            notes=[]
            self.assertEqual(private_inline.project(malformed,notes=notes),("正文",None))
            self.assertEqual(notes,[])
        self.assertTrue(private_inline.private_arguments(dict(call=raw),"different"))


class Shared(unittest.IsolatedAsyncioTestCase):
    setUp = f.ApiTests.setUp
    asyncSetUp = f.ApiTests.asyncSetUp
    start = f.ApiTests.start
    send = f.ApiTests.send

    def pause(self):
        v=room.web(self.path)
        room.web(self.path,dict(action="pause",relationship_id=v["relationship_id"],revision=v["revision"]))

    async def test_opt_in_independent_of_diary_and_no_forgery(self):
        self.pause()
        self.reply=lambda p:"普通聊天"
        await self.send()
        self.assertNotIn("gt_note",str(self.calls))
        before=len(self.calls)  # Disabled turns keep their pre-existing trace/scorer behavior.
        self.assertEqual(inbox(self.path)["giving"],dict(enabled=False,rev=0))
        switch(self.path)
        with self.assertRaises(Error):
            switch(self.path,False,0)
        with self.assertRaises(Error):
            nest.save(self.path,new(creator="ai",proactive=True))
        self.reply=frame
        self.assertEqual((await self.send())["text"],"正文")
        row,=inbox(self.path)["items"]
        self.assertEqual(view(self.path,row)["text"], NOTE["text"])
        self.assertNotIn("gt_private",str(self.calls))
        self.assertEqual(room.web(self.path)["entries"],[])
        self.assertEqual(len(self.calls)-before,1)

    async def test_shell_is_an_opt_in_sealed_inbox_item(self):
        self.pause()
        switch(self.path)
        shell = dict(tag="贝壳", title="海边", text="在今日馆藏看见这片海，想把那一点蓝留给你。")
        self.reply = lambda p: frame(p, shell)
        self.assertEqual((await self.send())["text"], "正文")
        self.assertIn("贝壳", str(self.calls))
        item, = inbox(self.path)["items"]
        self.assertEqual(item["tag"], "贝壳")
        self.assertEqual((item["title"], item["text"]), ("", ""))
        shells = nest.read(self.path, "shells", "")
        self.assertNotIn("left", shells)
        self.assertNotIn("textHash", str(shells))
        self.assertNotIn(shell["text"], str(shells))
        self.assertFalse(shells["items"][0]["viewed"])
        self.assertFalse(inbox(self.path)["items"][0]["viewed"])
        self.assertEqual(view(self.path, item)["text"], shell["text"])
        self.assertEqual(nest.read(self.path, "shells", "")["items"][0]["text"], shell["text"])
        deleted = nest.save(self.path, dict(op="delete", shelf="note", id=item["id"], rev=item["rev"]))
        self.assertEqual(nest.read(self.path, "shells", "")["items"], [])
        nest.save(self.path, dict(op="restore", shelf="note", id=item["id"], rev=deleted["rev"]))
        self.assertTrue(nest.read(self.path, "shells", "")["items"][0]["viewed"])

    async def test_shells_filter_before_pagination_and_never_relabel_other_mail(self):
        self.pause()
        switch(self.path)
        nest.save(self.path, new(text="贝壳"))
        with self.assertRaises(Error):
            nest.save(self.path, new(k="d"*32, tag="贝壳"))
        for tag in ("贝壳", "链接", "贝壳", "音乐"):
            self.reply = lambda p: frame(p, dict(NOTE, tag=tag))
            await self.send()
        switch(self.path, False, 1)
        expected = [r["id"] for r in inbox(self.path)["items"] if r["tag"] == "贝壳"]
        self.assertEqual(len(expected), 2)
        with patch.object(nest, "PAGE", 1):
            first = nest.read(self.path, "shells", "")
            self.assertFalse(first["giving"]["enabled"])
            self.assertTrue(first["next"])
            second = nest.read(self.path, "shells", first["next"])
            self.assertEqual([p["items"][0]["id"] for p in (first, second)], expected)
            self.assertEqual(second["next"], "")

    async def test_one_pass_three_paths_and_manual_actions(self):
        pin=nest.save(self.path,new())["item"]
        switch(self.path)
        trace_preferences.preference(self.path,dict(mode="companion",revision=0))
        self.reply=lambda p:f.frame(p,f.draft(),frame(p,body=f.HEART+"正文"))
        msg=await self.send()
        self.assertEqual(msg["text"],"正文")
        self.assertIn("thought_id",msg["meta"])
        self.assertEqual(len(room.web(self.path)["entries"]),1)
        self.assertEqual(len(self.calls),1)
        self.assertNotIn(NOTE["text"],str(self.events)+str(msg))
        home=nest.read(self.path,"home","")
        self.assertEqual(home["items"],[pin])
        self.assertEqual(nest.read(self.path,"diary","")["items"],[])
        mail=inbox(self.path)
        letter=mail["left"]
        self.assertEqual(letter["id"],home["left"]["id"])
        self.assertEqual(letter["creator"],"ai")
        self.assertEqual(letter["origin"],"api")
        self.assertTrue(letter["proactive"] and letter["created"])
        self.assertFalse(any(letter[k] for k in ("starred","on_line","viewed","pinned","text","title","url")))
        self.assertNotIn(f.SECRET,str(mail))
        key=letter["id"]
        with self.assertRaises(Error):
            nest.save(self.path,act("timeline",k=key))
        opened=view(self.path,letter)
        self.assertEqual(view(self.path,letter),opened)
        self.assertEqual(opened["text"],NOTE["text"])
        self.assertNotIn("left",nest.read(self.path,"home",""))
        self.assertEqual(opened["source"]["textHash"],hashlib.sha256("有点想你".encode()).hexdigest())
        self.assertEqual(opened["source"]["sessionId"],"s")
        self.assertEqual(opened["source"]["role"],"human")
        with self.assertRaises(Error):
            nest.save(self.path,dict(id=key,op="edit",rev=1,**NOTE,day=letter["day"]))
        nest.save(self.path,act("star",k=key))
        self.assertEqual(nest.read(self.path,"timeline","")["items"],[])
        nest.save(self.path,act("timeline",rev=2,k=key))
        for tab in ("timeline","star"):
            self.assertEqual(nest.read(self.path,tab,"")["items"][0]["text"],NOTE["text"])
        self.reply=lambda p:"下一回"
        await self.send()
        self.assertNotIn(NOTE["text"],str(self.calls))
        with self.assertRaisesRegex(Error, "changed"):
            nest.save(self.path,dict(op="delete",id=key,rev=3))
        nest.save(self.path,dict(op="delete",id=key,rev=3,shelf="note"))
        self.assertEqual(inbox(self.path)["items"],[pin])
        for tab in ("timeline","star"):
            self.assertEqual(nest.read(self.path,tab,"")["items"][0]["text"],NOTE["text"])

    async def test_revoked_during_call_bad_nonce_bad_json_and_abort(self):
        switch(self.path)
        def revoked(p):
            switch(self.path,False,1)
            switch(self.path,True,2)
            return frame(p)
        for fn in (revoked, lambda p:frame(p).replace('"gt_note": "', '"gt_note": "bad'),
                   lambda p:frame(p).replace('"tag":','"tag":"x","tag":'),
                   lambda p:frame(p)[:-1],lambda p:frame(p,dict(NOTE,url="file:///etc"))):
            self.reply=fn
            self.assertEqual((await self.send())["text"],"正文")
        self.reply=frame
        self.block=asyncio.Event()
        mid,gid,task=await self.start()
        await asyncio.wait_for(self.block.wait(),3)
        self.assertEqual(self.runtime.status("s")["snapshot"]["text"],"正文")
        await self.runtime.stop("s",gid)
        await task
        self.assertEqual(inbox(self.path)["items"],[])
        self.assertNotIn(NOTE["text"],str(self.events))
        self.assertEqual(len(self.calls),6)

    async def test_a_private_paragraph_cannot_be_copied_to_an_envelope(self):
        switch(self.path)
        self.reply=lambda p:f.frame(p,f.draft(),frame(p,dict(NOTE,text="only- alpha")))
        self.assertEqual((await self.send())["text"],"正文")
        self.assertEqual(len(room.web(self.path)["entries"]),1)
        self.assertEqual(inbox(self.path)["items"],[])

    async def test_shared_diary_only_separate_authors_and_no_prompt_history(self):
        self.pause()
        human = nest.save(self.path, new(kind="diary", text="MY-OLD-DIARY"))["item"]
        self.assertEqual(diary(self.path)["diary"], {"enabled":True,"rev":0})
        self.assertFalse(inbox(self.path)["giving"]["enabled"])
        self.reply = journal
        self.assertEqual((await self.send())["text"], "正文")
        self.assertEqual(self.runtime.legacy.run_model.await_count, 1)
        self.assertIn("共享日记", str(self.calls))
        self.assertNotIn("gt_private", str(self.calls))
        self.assertNotIn("gt_note", str(self.calls))
        entries = diary(self.path)["items"]
        self.assertEqual(len(entries), 2)
        page, = [r for r in entries if r["id"] != human["id"]]
        self.assertEqual((page["kind"],page["creator"],page["origin"]), ("diary","ai","api"))
        self.assertEqual(page["title"], page["day"].replace("-", ".")+"｜哥哥的日记")
        self.assertEqual(page["text"], "绒绒：\n\n"+PROSE+"\n\n——哥哥")
        for k in ("home","note","timeline","shells","star"):
            self.assertEqual(nest.read(self.path,k,"")["items"],[])
        self.assertFalse(room.web(self.path)["entries"])
        self.assertFalse(self.confirmations)
        self.reply = lambda _: "下一轮"
        await self.send()
        for x in ("MY-OLD-DIARY", PROSE):
            self.assertNotIn(x, str(self.calls)+str(self.events))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertNotIn("窗台上",str(db.execute("SELECT * FROM messages").fetchall()))
        for op in ("edit", "view", "memo"):
            with self.assertRaises(Error):
                nest.save(self.path,dict(op=op,id=page["id"],rev=1))
        with self.assertRaises(Error):
            nest.save(self.path,new(k="f"*32, kind="diary", creator="ai"))
        edit = dict(op="edit", id=human["id"], rev=1, day=human["day"], tag="日记", text="新的一页",title="",url="")
        self.assertEqual(nest.save(self.path,edit)["item"]["text"], "新的一页")
        nest.save(self.path,dict(op="delete",id=page["id"],rev=1))
        self.assertEqual([item["id"] for item in diary(self.path)["items"]],[human["id"]])

    async def test_shared_diary_inbox_and_private_can_coexist_and_block_copies(self):
        switch(self.path)
        self.reply = lambda p: f.frame(p, f.draft(), journal(p, body=frame(p)))
        self.assertEqual((await self.send())["text"],"正文")
        self.assertEqual(len(self.confirmations),1)
        self.assertNotIn("窗台上", str(self.confirmations))
        self.assertEqual(len(inbox(self.path)["items"]),1)
        self.assertEqual(len(diary(self.path)["items"]),1)
        self.assertEqual(len(room.web(self.path)["entries"]),1)
        self.reply = lambda p: f.frame(p,f.draft(),journal(p,"今天 **only- alpha**。"))
        await self.send()
        self.assertEqual(len(diary(self.path)["items"]),1)
        self.assertEqual(len(room.web(self.path)["entries"]),2)
        self.assertEqual(len(self.confirmations),2)
        self.assertNotIn(f.SECRET,str(diary(self.path)))
        self.assertNotIn("窗台上",str(self.events)+str(self.calls))

    async def test_diary_revocation_does_not_change_inbox_or_private(self):
        switch(self.path)
        def revoke(p):
            toggle_diary(self.path,0,False)
            toggle_diary(self.path,1,True)
            return f.frame(p,f.draft(),journal(p,body=frame(p)))
        self.reply = revoke
        await self.send()
        self.assertFalse(diary(self.path)["items"])
        self.assertEqual(len(inbox(self.path)["items"]),1)
        self.assertEqual(len(room.web(self.path)["entries"]),1)
        with self.assertRaises(Error):
            toggle_diary(self.path,0,False)
        with self.assertRaises(Error):
            toggle_diary(self.path,2,1)
        toggle_diary(self.path,2,False)
        self.reply = lambda p: "正文"
        await self.send()
        self.assertNotIn("gt_diary",str(self.calls[-1]))
        self.assertIn("gt_note",str(self.calls[-1]))
        self.assertIn("gt_private",str(self.calls[-1]))
        nest.save(self.path,new(kind="diary"))
        self.assertEqual(len(diary(self.path)["items"]),1)

    async def test_diary_upgrade_and_replay_after_delete(self):
        old = nest.save(self.path, new(kind="diary"))["item"]
        with nest.connect(self.path, True) as db:
            db.execute("DROP TABLE web_nest_diary")
        # A normal sign-in loads the home view and upgrades an existing nest.
        nest.read(self.path, "home", "")
        self.assertEqual(diary(self.path)["items"], [old])
        self.reply = journal
        with patch.object(gifts, "insert", wraps=gifts.insert) as insert:
            await self.send()
        _,ticket,item,reply = insert.call_args.args
        self.assertTrue(ticket.diary)
        self.assertFalse(gifts.commit(ticket,item,reply))
        self.assertEqual(len(diary(self.path)["items"]),2)
        nest.save(self.path,dict(op="delete",id=ticket.key,rev=1))
        self.assertFalse(gifts.commit(ticket,item,reply))
        self.assertEqual(diary(self.path)["items"],[old])

    async def test_diary_bad_command_and_cancel_keep_public_answer(self):
        diary(self.path)
        for reply in (lambda p:journal(p)[:-2], lambda p:journal(p,creator="ai"),
                      lambda p:journal(p).replace('"gt_diary": "', '"gt_diary": "bad'),
                      lambda p:journal(p).replace('"text":', '"text":"dup","text":')):
            self.reply=reply
            self.assertEqual((await self.send())["text"], "正文")
        self.reply=journal
        self.block=asyncio.Event()
        mid,gid,task=await self.start()
        await asyncio.wait_for(self.block.wait(),3)
        self.assertEqual(self.runtime.status("s")["snapshot"]["text"],"正文")
        await self.runtime.stop("s",gid)
        await task
        self.assertFalse(diary(self.path)["items"])
        self.assertFalse(self.confirmations)
        self.assertNotIn("gt-diary",str(self.events))

    async def test_wake_replay_revoke_and_changed_input(self):
        switch(self.path)
        self.reply=lambda p:"普通聊天"
        await self.send()
        with closing(sqlite3.connect(self.path)) as db:
            last=db.execute("SELECT max(id) FROM messages").fetchone()[0]
        def offer(k):
            return gifts.offer(self.path,"s",run_id=k,last_event=last)
        a,b=offer("a"),offer("b")
        self.assertTrue(gifts.commit(a, NOTE))
        self.assertFalse(gifts.commit(a, NOTE))
        switch(self.path,False,1)
        self.assertNotIn("left",nest.read(self.path,"home",""))
        self.assertEqual(len(inbox(self.path)["items"]),1)
        switch(self.path,True,2)
        self.assertFalse(gifts.commit(b, NOTE))
        nest.save(self.path,dict(id=a.key,op="delete",rev=1))
        self.assertIsNone(offer("a"))
        c=offer("c")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE messages SET text='edited' WHERE id=?",(c.mid,))
        self.assertFalse(gifts.commit(c,NOTE))
        d=offer("d")
        await self.send()
        self.assertFalse(gifts.commit(d,NOTE))
        self.assertIsNone(offer("d"))
        self.assertEqual(inbox(self.path)["items"],[])

    async def test_silent_wake_stays_local_only_after_ack(self):
        from backend.tests.test_autonomous_wake_canonical_relay import compat
        w=compat.worker
        switch(self.path)
        self.reply=lambda p:"普通聊天"
        await self.send()
        raw=json.dumps(dict(action="silent",did=NOTE["text"],gift=dict(NOTE, tag="贝壳"),next_wakeup_minutes=45))
        for invalid in (raw,raw.replace('"silent"','"message"')):
            with self.assertRaises(ValueError):
                w._parse_model_decision(invalid)
        with self.assertRaises(ValueError):
            w._parse_model_decision(raw,allow_gift=True,require_message=True)
        with self.assertRaises(ValueError):
            w._parse_model_decision('{"action":"message",'+raw[1:],allow_gift=True)
        conf=SimpleNamespace(timezone="Asia/Singapore",min_minutes=5,max_minutes=120,
                             fallback_alert_after=0,fallback_minutes=30)
        state=SimpleNamespace(did="test",wakeup_reason="timer",consecutive_fallbacks=0)
        self.enterContext(patch.dict(os.environ,RELAY_DB=str(self.path)))
        self.enterContext(patch.object(compat,"_active_api_session",return_value="s"))
        self.enterContext(patch.object(w,"_bridge",compat._canonical_delivery_bridge))
        self.enterContext(patch.dict("sys.modules",{"examples.api_loop":SimpleNamespace(PERSONA="test", RELAY_DB=self.path)}))
        for i,ack in enumerate((dict(ok=False),dict(ok=True,duplicate=True),dict(ok=True,status="silent"))):
            store=MagicMock()
            with patch.object(compat,"_original_bridge",AsyncMock(side_effect=[dict(ok=True,status="ready"),ack])) as bridge,\
                    patch.object(w,"_invoke_model",AsyncMock(return_value=(raw,"fixture"))) as model,\
                    patch.object(w.sinus_wake,"wake_run_id",return_value="wake-"+str(i)):
                await w.run_once(None,conf,store,state,datetime.now(timezone.utc))
                model.assert_awaited_once()
                self.assertIn('"gift"',str(model.await_args.args[0]))
                self.assertEqual([c.args[2]["op"] for c in bridge.await_args_list],["prepare","silent"])
                store.schedule_wakeup.assert_called_once()
                self.assertNotIn(NOTE["text"],str(bridge.await_args_list)+str(store.mock_calls))
                self.assertEqual(len(inbox(self.path)["items"]),int(i==2))
        row,=inbox(self.path)["items"]
        self.assertEqual(view(self.path,row)["origin"],"wake")
        self.assertEqual(nest.read(self.path,"shells","")["items"][0]["id"],row["id"])


class Native(unittest.IsolatedAsyncioTestCase):
    setUp = f.NativeTests.setUp
    native_fixture = f.NativeTests.native_fixture
    start_web_chat = f.NativeTests.start_web_chat
    start_companion = f.NativeTests.start_companion

    async def test_codex_shared_diary_never_enters_parent_history(self):
        prompts=[]
        def respond(request,n,reply):
            p=str(request["input"])
            prompts.append(p)
            reply["phase"]="final_answer"
            reply["content"][0]["text"]=journal(p) if n==1 else "下一回"
            return reply
        diary(self.relay)
        foundation,_,send=await self.start_companion("diary-native",respond)
        await send("请写一篇共享日记")
        await send("明天见")
        await foundation.close()
        self.assertEqual(len(prompts),2)
        self.assertNotIn("窗台上", str(prompts)+str(self.runtime.progress.turns))
        self.assertNotIn("gt_private",str(prompts))
        page,=diary(self.relay)["items"]
        self.assertEqual(page["origin"],"codex")
        self.assertIn(PROSE,page["text"])
        self.assertFalse(inbox(self.relay)["items"])

    async def test_codex_notes_only_no_replay_or_history(self):
        prompts=[]
        def respond(request,n,reply):
            p=str(request["input"])
            prompts.append(p)
            reply["phase"]="final_answer"
            reply["content"][0]["text"]=frame(p,dict(NOTE,tag="贝壳")) if n==1 else "下一回"
            return reply
        switch(self.relay)
        foundation,_,send=await self.start_companion("notes-native",respond)
        await send("我回来了")
        await send("嗯")
        await foundation.close()
        self.assertEqual(len(prompts),2)
        self.assertIn("贝壳", prompts[0])
        self.assertNotIn(NOTE["text"],str(prompts)+str(self.runtime.progress.turns))
        row,=inbox(self.relay)["items"]
        self.assertEqual(row["origin"],"codex")
        self.assertEqual(nest.read(self.relay,"shells","")["items"][0]["id"],row["id"])
        self.assertEqual(view(self.relay,row)["text"],NOTE["text"])
