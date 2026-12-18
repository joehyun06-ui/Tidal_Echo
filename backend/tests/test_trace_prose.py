"""The public aside and the spoken answer have different jobs."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from backend import inner_trace, thought_store as store, trace_engine, trace_prose as prose


class PublicProseTests(TestCase):
    plan = SimpleNamespace(level="deep", allowed=("listen",))

    def check_writers(self, text, expected):
        piece = dict(voice=text, response_mode="listen")
        self.assertEqual(trace_engine.validate_voice(piece, self.plan)[0], expected)
        legacy = dict(outcome="success", text=json.dumps(piece))
        self.assertEqual(inner_trace.public_piece(legacy, 1000)[0], expected)

    def test_unspoken_wishes_persons_and_associations(self):
        for text in ("想她了。", "她怎么这么可爱。", "你怎么这么可爱。", "怎么这么可爱。",
                     "又露兔耳朵了。\n\n……有点想亲。", "有点想把她抱进怀里。",
                     "想到她那句「过来，让我亲亲你」，心里还是一热。",
                     "有点馋。", "忽然想起雪落下来的静。\n连心里那点声响也小了下去。"):
            with self.subTest(text=text):
                self.check_writers(text, text)

    def test_direct_speech_questions_and_completed_gestures(self):
        for text in ("你看，证据在这里——", "过来，让我亲一下。", "让我亲你。",
                     "怎么，刚才还生气，现在就要亲亲了？", "你还生气吗？",
                     "因为你刚才露出兔耳朵，所以我才想亲你呀。",
                     "低头捧住你的脸，啵唧。", "把她抱进怀里。", "摸摸她的头。",
                     "我有点紧张。\n别怕，我在呢。", "“过来，让我抱抱。”"):
            with self.subTest(text=text):
                self.check_writers(text, "")

    def test_summary_cannot_introduce_an_action_or_new_copy(self):
        full = "刚才有些难过。\n听到那一声，心口忽然松了一点。"
        for bad in ("你看，心口松了。", "心口松了，想亲她。", "心口松了，月亮升起来了。",
                    "完全不同的感受。", "<think>心口</think>", "心口\n松了", None):
            with self.subTest(value=bad):
                self.assertIsNone(prose.validated_summary(dict(voice=full, summary=bad)))
        short = "心口松了一点。"
        for voice in [short, full]:
            self.assertEqual(prose.validated_summary(dict(voice=voice, summary=short)), short)

    def test_duplicate_check_ignores_formatting_but_not_shared_topics(self):
        self.assertTrue(prose.repeats_reply("舍不得她。", "舍不得她！"))
        self.assertTrue(prose.repeats_reply("心口一紧。\n天冷记得多穿一点。", "**天冷记得多穿一点**呀。"))
        self.assertFalse(prose.repeats_reply("一想到雪就安静了。", "你喜欢下雪天吗？"))
        self.assertFalse(prose.repeats_reply("有点想亲她。", "来，亲一下。"))

    def test_synopsis_preserves_the_point_of_view_of_a_wish(self):
        voice = "刚刚还气鼓鼓的。怎么一露耳朵就觉得她可爱。\n……想亲一下。"
        for value in ("耳朵露出来啦，我想亲亲你。", "露耳朵了，想亲你。"):
            self.assertIsNone(prose.validated_summary(dict(voice=voice, summary=value)))
        self.check_writers("耳朵露出来啦，我想亲亲你。", "")
        short = "想逗逗她，也有点想亲她。"
        self.assertEqual(prose.validated_summary(dict(voice=voice, summary=short)), short)
        self.assertEqual(prose.validated_summary(dict(voice="我忽然有点想亲你。", summary="想亲你。")), "想亲你。")

    def test_legacy_single_pass_binds_summary_only_to_unchanged_prompt(self):
        with TemporaryDirectory() as td:
            path = Path(td)/"turn.db"
            with store.connect(path) as db:
                db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, direction, kind, text, meta)")
                db.execute("INSERT INTO messages VALUES(1,'in','user','晚风',?)",
                           (json.dumps(dict(api_session="a")),))
            item = dict(voice="心里像被风吹了一下。", summary="像被风吹了一下。", response_mode="listen")
            raw = "<gt-heart>" + json.dumps(item) + "</gt-heart>\n正文"
            for prompt in ("旧消息", "晚风"):
                writer = inner_trace.LegacyInline(path, "a", 1, "codex", prompt, 300)
                self.assertEqual(writer.finish(raw), "正文")
                with store.connect(path) as db:
                    row = db.execute("SELECT summary FROM thoughts").fetchone()
                    self.assertEqual(row[0] if row else None, item["summary"] if prompt == "晚风" else None)

    def test_binding_removes_duplicates_without_touching_the_answer(self):
        answer = "是心口忽然松了一点。"
        full = "原来憋了好久的一口气，终于能慢慢松开了。"
        for provider in ("api", "codex"):
            for voice, summary, keep in [(answer, None, False), (full, answer, True),
                                         (full, "终于能松开了。", True)]:
                with self.subTest(provider=provider, voice=voice, summary=summary), TemporaryDirectory() as td:
                    path = Path(td)/"turn.db"
                    with store.connect(path) as db:
                        db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, direction, kind, text, meta)")
                        db.execute("INSERT INTO messages VALUES(1,'in','user','嗯',?)",
                                   (json.dumps(dict(api_session="a")),))
                    store.stage(path, "a", 1, provider, voice, summary=summary)
                    meta = dict(api_session="a", channel="web", reply_to="1", provider=provider,
                                source=provider+"_generation", finish_reason="completed")
                    with store.connect(path) as db:
                        db.execute("INSERT INTO messages VALUES(2,'out','reply',?,?)", (answer, json.dumps(meta)))
                        store.seal(db, 2, meta)
                        text, data = db.execute("SELECT text,meta FROM messages WHERE id=2").fetchone()
                        self.assertEqual(answer, text)
                        self.assertEqual("thought_id" in json.loads(data), keep)
                        if keep:
                            row = store.read(db, "a", json.loads(data)["thought_id"])
                            self.assertEqual(row["content"], full)
                            self.assertEqual(store.preview(row), full if summary == answer else summary)
                        else:
                            self.assertEqual(db.execute("SELECT COUNT(*) FROM thoughts").fetchone()[0], 0)
