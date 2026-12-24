"""Independent copies on two devices, with synthetic chat and sealed letters only."""
from concurrent.futures import ThreadPoolExecutor
import os
import tempfile
import unittest
from unittest.mock import patch

from backend import web_nest as nest
from backend.tests.test_web_nest import A, B, C, REF, act, new
from backend.web_worlds import Error, dump


class Shelves(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.db = os.path.join(root.name, "multi.db")
        with nest.connect(self.db, True) as c:
            c.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, text TEXT, meta TEXT)")
            c.execute("INSERT INTO messages VALUES(3,'聊天原文','original metadata')")

    def save(self, payload):
        return nest.save(self.db, payload)

    def read(self, tab):
        return nest.read(self.db, tab, "")

    def item(self, tab, key=A):
        return next(i for i in self.read(tab)["items"] if i["id"] == key)

    def op(self, op, tab, key=A, **fields):
        return self.save(dict(op=op, shelf=tab, id=key, rev=self.item(tab, key)["rev"], **fields))

    def edit(self, tab, text, key=A, **fields):
        item = self.item(tab, key)
        data = {k: item[k] for k in ("tag", "title", "day", "url")}
        return self.op("edit", tab, key, text=text, **{**data, **fields})

    def restore(self, deleted):
        return self.save(dict(op="restore", id=deleted["deleted"], shelf=deleted["shelf"], rev=deleted["rev"]))

    def snapshot(self):
        with nest.connect(self.db) as c:
            return (tuple(c.execute("SELECT detail,day,initial FROM web_nest WHERE id=?", (A,)).fetchone()),
                    tuple(c.execute("SELECT * FROM messages").fetchone()))

    def letter(self):
        self.save(dict(op="giving", rev=0, value=True))
        with nest.connect(self.db, True) as c:
            detail = dict(creator="ai", proactive=True, viewed=False, origin="wake", source=REF, title="留信",
                          text="只读原信", url="https://example.org/letter", tag="纸条")
            c.execute("""INSERT INTO web_nest(id,kind,day,detail,rev,pinned,starred,on_line,created,filename,initial)
                VALUES(?,'note','2026-12-24',?,1,0,0,0,'2026-12-24T00:00:00Z','','ai')""", (A, dump(detail)))

    def test_existing_shared_note_keeps_pin_favorite_and_chat_after_edit_and_delete(self):
        self.save(new(source=REF))
        self.save(act("star"))
        self.save(act("timeline", rev=2))
        with nest.connect(self.db, True) as c:
            c.execute("DROP TABLE web_nest_shelves")  # A pre-upgrade database.
        before = self.snapshot()
        self.edit("note", "信箱版", day="2026-12-05")
        self.edit("timeline", "时间线版")
        self.edit("star", "收藏版")
        for tab, value in (("home", "周末去书店"), ("note", "信箱版"), ("timeline", "时间线版"), ("star", "收藏版")):
            self.assertEqual(self.item(tab)["text"], value)
            self.assertEqual(self.item(tab)["source"], REF)
        removed = self.op("delete", "note")
        self.assertEqual(self.read("note")["items"], [])
        self.assertIsNone(self.read("note")["pinned_note"])
        self.assertEqual(self.item("home")["text"], "周末去书店")
        self.edit("timeline", "换设备后改过")
        self.restore(removed)
        self.assertEqual(self.item("note")["text"], "信箱版")
        self.assertEqual(self.item("timeline")["text"], "换设备后改过")
        self.op("delete", "timeline")
        self.assertEqual(self.read("timeline")["items"], [])
        self.assertEqual(self.item("note")["text"], "信箱版")
        self.assertEqual(self.item("star")["text"], "收藏版")
        self.assertEqual(self.snapshot(), before)

    def test_unread_envelope_never_discloses_body_and_memos_are_per_place(self):
        self.letter()
        before = self.snapshot()
        for tab in ("home", "note"):
            self.assertNotIn("只读原信", str(self.read(tab)))
        with self.assertRaises(Error):
            self.op("memo", "note", memo="尚未拆开")
        removed = self.op("delete", "note")
        self.assertNotIn("left", self.read("home"))
        self.assertNotIn("left", self.read("note"))
        self.assertEqual(self.snapshot(), before)
        self.restore(removed)
        self.assertFalse(self.item("note")["viewed"])
        self.save(dict(op="view", id=A, rev=self.item("note")["rev"]))
        original = self.snapshot()
        self.op("memo", "note", memo="  看完了\n🌙  ")
        self.save(act("star", rev=self.item("note")["rev"]))
        self.save(act("timeline", rev=self.item("note")["rev"]))
        self.assertNotIn("memo", self.item("timeline"))
        self.assertNotIn("memo", self.item("star"))
        self.op("memo", "timeline", memo="另一处")
        self.assertEqual(self.item("note")["memo"], "看完了\n🌙")
        removed = self.op("delete", "note")
        self.assertEqual(self.item("timeline")["memo"], "另一处")
        self.assertEqual(self.item("star")["text"], "只读原信")
        self.assertEqual(self.restore(removed)["item"]["memo"], "看完了\n🌙")
        self.op("memo", "note", memo="")
        self.assertNotIn("memo", self.item("note"))
        for value in (None, [], "1"*601, "🌙"*301, "bad\0"):
            with self.assertRaises(Error):
                self.op("memo", "note", memo=value)
        with self.assertRaises(Error):
            self.edit("timeline", "不能改原信", tag="小记录")
        self.assertEqual(self.snapshot(), original)

    def test_native_timeline_date_paging_and_undo(self):
        for key, day in [(A, "2026-11-01"), (B, "2026-11-06"), (C, "2026-11-08")]:
            self.save(new(key, "timeline", day=day, source=REF))
        self.edit("timeline", "已调整日期", day="2026-12-01", title="今天")
        with patch.object(nest, "PAGE", 1):
            page = self.read("timeline")
            self.assertEqual(page["items"][0]["id"], A)
            self.assertEqual(nest.read(self.db,"timeline",page["next"])["items"][0]["id"], C)
            removed = self.op("delete", "timeline")
            self.assertEqual(self.read("timeline")["items"][0]["id"], C)
            self.restore(removed)
            self.assertEqual(self.item("timeline")["title"], "今天")
        self.assertEqual(self.read("note")["items"], [])

    def test_old_clients_cannot_erase_other_shelves_or_replay_a_stale_undo(self):
        self.save(new(source=REF))
        self.edit("note", "入选时")
        self.save(act("timeline", rev=2))
        self.edit("note", "新写的")
        self.assertEqual(self.item("timeline")["text"], "入选时")
        for extra in ({}, {"shelf":"home"}, {"shelf":"diary"}, {"shelf":"star"}, {"shelf":"note","source":None}):
            with self.assertRaises(Error):
                self.save(dict(op="delete", id=A, rev=4, **extra))
        old = self.op("delete", "timeline")
        self.save(act("timeline", rev=5))
        self.assertEqual(self.item("timeline")["text"], "新写的")
        later = self.op("delete", "timeline")
        for replay in (old, {**later, "shelf":"note"}, {**later, "rev":0}):
            with self.assertRaises(Error):
                self.restore(replay)
        self.restore(later)
        with self.assertRaises(Error):
            self.restore(later)
        self.op("delete", "note")
        self.save(dict(act("pin", rev=9, value=False), **{"from": "home"}))
        self.assertFalse(self.read("home")["items"])
        self.assertFalse(self.read("note")["items"])
        self.assertEqual(self.item("timeline")["text"], "新写的")

    def test_two_devices_racing_to_change_one_entry(self):
        self.save(new())
        self.save(act("timeline"))
        def race(shelf):
            try:
                self.save(dict(op="delete", id=A, rev=2, shelf=shelf))
                return "saved"
            except Error as exc:
                return exc.code
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(race, ["timeline", "timeline"]), ["changed", "saved"])
        self.assertEqual(self.read("timeline")["items"], [])
        self.assertEqual(self.item("note")["text"], "周末去书店")
