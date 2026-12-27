"""Local owner relay, real multipart parsing, WEBP conversion and disk reads."""
import asyncio
import io
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
import httpx
from PIL import Image

from backend import web_sticker_mask as mask

URL = "/app/sticker-mask"


def png(empty=False):
    image = Image.new("RGBA", (1200, 600))
    if not empty:
        image.paste((44, 22, 11, 255), (100, 50, 1100, 550))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def make_relay(path):
    def check(request):
        if request.headers.get("authorization") != "Bearer fixture":
            raise HTTPException(status_code=401)
    relay = SimpleNamespace(app=FastAPI(), check_auth=check, DB_PATH=path)
    mask.install(relay)
    return relay.app


class Mask(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name)/"relay.db"
        self.client = await self.enterAsyncContext(self.connection())

    def connection(self):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=make_relay(self.path)),
            base_url="http://fixture", headers={"authorization":"Bearer fixture"}, trust_env=False)

    async def call(self, op="list", status=200, **args):
        response = await self.client.post(URL, json=dict(op=op, **args))
        self.assertEqual(response.status_code, status, response.text[:250])
        self.assertIn("no-store", response.headers["cache-control"])
        return response.json()

    async def upload(self, data, rev=0, cat=""):
        return await self.client.post(URL, data={"rev":str(rev), "cat":cat},
            files={"file":("../../not-retained.png", data, "image/png")})

    async def test_auth_before_read_decode_or_create(self):
        for headers in [{"authorization":""}, {"authorization":"Bearer wrong"}]:
            r = await self.client.post(URL+"?token=fixture", headers=headers, json={"op":"list"})
            self.assertEqual(r.status_code, 401)
        self.assertEqual((await self.client.post(URL+"?token=fixture",json={"op":"list"})).status_code,400)
        self.assertEqual((await self.client.get(URL)).status_code,405)
        self.assertFalse(self.path.exists())

    async def test_upload_trim_private_thumbnails_and_new_device(self):
        result = (await self.upload(png(),cat="星星")).json()
        self.assertEqual(result["rev"],1)
        src = result["items"][-1]["src"]
        self.assertNotIn("not-retained", str(result))
        async with self.connection() as other:
            r=await other.post(URL, json={"op":"list"})
            self.assertEqual(r.json(), result)
            for thumb, dims in [(True,(144,72)),(False,(800,400))]:
                photo=await other.post(URL,json=dict(op="image",src=src,thumb=thumb))
                self.assertEqual(photo.headers["content-type"],"image/webp")
                self.assertIn("no-store",photo.headers["cache-control"])
                im=Image.open(io.BytesIO(photo.content))
                self.assertEqual(im.size,dims)
                self.assertFalse(im.getexif())
                denied=await other.post(URL,headers={"authorization":""},json=dict(op="image",src=src,thumb=thumb))
                self.assertEqual(denied.status_code,401)
        self.assertEqual(len(result["items"]),5)
        self.assertEqual(set(x["src"] for x in result["items"][:4]),set(mask.BUILTINS))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone())

    async def test_bulk_hide_move_and_delete_category(self):
        ids=["star-pink","tape-blue"]
        await self.call("cats",add="风景",rev=0)
        await self.call("cats",add="风景",rev=1,status=409)
        await self.call("update",ids=ids,rev=1,cat="风景")
        result=await self.call("update",ids=ids,rev=2,hidden=True)
        self.assertEqual({i["src"] for i in result["items"] if i.get("hidden")},set(ids))
        result=await self.call("update",ids=ids,rev=3,hidden=False)
        self.assertEqual({i["src"] for i in result["items"] if i["cat"]=="风景"},set(ids))
        result=await self.call("cats",rev=4,remove="风景")
        self.assertNotIn("风景",result["cats"])
        self.assertTrue(all(not i.get("hidden") and not i.get("cat") for i in result["items"] if i["src"] in ids))
        self.assertEqual(len(result["items"]),4)

    async def test_concurrent_devices_stale_revision_and_atomicity(self):
        replies=await asyncio.gather(*(self.client.post(URL,json=dict(op="cats",rev=0,add=name))
                                      for name in ("一","二")))
        self.assertEqual(sorted(r.status_code for r in replies),[200,409])
        await self.call("delete",ids=["star-pink","bad"],rev=1,status=404)
        self.assertEqual((await self.upload(png(),rev=0)).status_code,409)
        self.assertEqual(len((await self.call())["items"]),4)
        self.assertEqual((await self.call())["rev"],1)

    async def test_deleted_images_are_inaccessible_and_archived(self):
        src=(await self.upload(png())).json()["items"][-1]["src"]
        await self.call("delete",ids=[src],rev=1)
        await self.call("image",src=src,thumb=False,status=404)
        await self.call("image",src=src,thumb=True,status=404)
        with closing(sqlite3.connect(str(self.path)+".masks.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT removed FROM pictures").fetchone()[0],2)
            self.assertIn(src,db.execute("SELECT content FROM archive WHERE rev=1").fetchone()[0])
        again=(await self.upload(png(),rev=2)).json()
        self.assertNotEqual(again["items"][-1]["src"],src)

    async def test_scope_isolation(self):
        src=(await self.upload(png())).json()["items"][-1]["src"]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE web_relationship SET relationship_id=?", ("a"*32,))
        await self.call("image",src=src,thumb=True,status=404)
        self.assertEqual((await self.call())["rev"],0)

    async def test_invalid_inputs_and_no_message_or_screen_fields(self):
        for raw in [b"not a picture", b"<svg/>", png(True)]:
            self.assertEqual((await self.upload(raw)).status_code,422)
        with patch.object(mask,"MAX_FILE",128):
            self.assertEqual((await self.upload(png())).status_code,413)
        await self.call("image",src="../test",thumb=False,status=400)
        await self.call("update",rev=0,ids=["star-pink"],hidden="false",status=400)
        await self.call("cats",rev=0,add="a\nb",status=400)
        await self.call("list",message="private",status=400)
        await self.call("update",rev=0,ids=["star-pink"],hidden=True,x=5,status=400)
        self.assertEqual((await self.call())["rev"],0)
