"""The production TTS copy can add direction, never new dialogue."""

import re
import unittest

from backend.web_voice_performance import Tone, clean_repeats, direction, groups, language, script


class Performance(unittest.TestCase):
    def test_short_lines_stay_together_and_an_address_does_not_switch_voice(self):
        short = "Come here, 团团. Close your eyes. I’ll stay right here with you."
        self.assertEqual(groups(short), [short])
        self.assertEqual(language(short), "en")
        self.assertEqual(language("Hey, 团团!"), "en")
        self.assertEqual(language("嗯嗯。"), "zh")
        self.assertEqual(language("今晚一起听英文播客好吗？"), "zh")
        self.assertEqual(language("..."), "en")
        first = "We can leave together at 3.15 this afternoon."
        second = "下午我们可以一起散步。"
        self.assertEqual(groups(first + " " + second), [first, second])
        self.assertEqual(len(groups("好。嗯。" * 100)), 3)
        self.assertNotIn("3. [", script(first + " We have lots of time."))

    def test_only_accidental_echoes_and_only_the_spoken_copy(self):
        line = "This is a good place to stop for lunch."
        self.assertEqual(clean_repeats(line + " " + line), line)
        self.assertEqual(clean_repeats("Until the sun goes down, Until the sun goes down, wait."),
                         "Until the sun goes down, wait.")
        self.assertEqual(clean_repeats("今天一起出门，今天一起出门，怎么样？"), "今天一起出门，怎么样？")
        for original in ("嗯嗯。嗯嗯。好好好。", "Go. Go.", "Repeat. " + line + " " + line,
                         "“" + line + " " + line + "”", (line + " ") * 3):
            self.assertEqual(clean_repeats(original), original)
        self.assertEqual(script(line + " " + line, Tone.PLAIN), line + " " + line)

    def test_one_air_cue_at_a_boundary_and_only_explicit_kisses(self):
        body = "Please sit with me awhile. We still have most of the afternoon."
        self.assertIn("awhile. [soft inhale] We", script(body))
        self.assertNotIn("exhale", script(body))
        self.assertEqual(direction("哄我睡"), Tone.NIGHT)
        self.assertEqual(direction("在你耳边"), Tone.CLOSE)
        night = script(body, Tone.NIGHT)
        self.assertTrue(night.endswith(" [soft exhale]"))
        self.assertNotIn("inhale", night)
        self.assertNotIn("exhale", script(body, Tone.NIGHT, final=False))
        self.assertNotIn("inhale", script(body.replace("sit", "breathe")))
        self.assertIn("[soft kiss]", script("亲你一下。"))
        for phrase in ("别亲你一下。", "No kiss.", "Do you want a kiss?", "早安。"):
            self.assertNotIn("[soft kiss]", script(phrase))
        self.assertNotIn("[soft kiss]", script("亲你一下。", Tone.PLAIN))
        self.assertNotIn("[soft kiss]", script("亲你一下。", Tone.SERIOUS))

    def test_conversation_pauses_and_laughter(self):
        self.assertEqual(
            script("Really? You’re still awake?"),
            "[amused] Really? ... You’re still awake? [small chuckle]",
        )
        self.assertIn("真的？ ... 你还醒着？ [small chuckle]", script("真的？你还醒着？"))
        self.assertNotIn("chuckle", script("Still awake?"))
        self.assertNotIn("chuckle", script("Really? You’re still awake? " + "More. " * 20))
        self.assertEqual(script("Really? ... Still awake?").count("..."), 1)
        self.assertEqual(script(""), "")

    def test_tone_follows_delivery_and_an_optional_shift(self):
        for text, expected in (
            ("Good night.", "[softly, unhurried] Good night."),
            ("我在。慢慢说。", "[gently reassuring] 我在。慢慢说。"),
            ("We did it!", "[brightly, with warmth] We did it!"),
            ("How was it?", "[curious, conversational] How was it?"),
            ("It's 9:30.", "[warm, low] It's 9:30."),
            (
                "Lights out. Sleep well.",
                "[warm, low] Lights out. [softly, unhurried] Sleep well.",
            ),
            (
                "明天再聊。我在这里。",
                "[warm, low] 明天再聊。 [gently reassuring] 我在这里。",
            ),
        ):
            with self.subTest(text=text):
                self.assertEqual(script(text), expected)

    def test_respects_cues_and_does_not_laugh_at_distress(self):
        for cue, tone in (
            ("我想听语音，原样读", Tone.PLAIN),
            ("I want to hear your voice, softly", Tone.SOFT),
            ("给我发语音，别笑", Tone.SERIOUS),
            ("发条语音，调皮一点", Tone.TEASING),
            ("我想听语音，我好难过", Tone.REASSURE),
            ("用语音说，低声一点", Tone.LOW),
            ("我想听语音", None),
        ):
            self.assertIs(direction(cue), tone)
        for body in (
            "真的？还没睡，哪里疼吗？",
            "Really? Still awake after that nightmare?",
            "I’m sorry. You got me.",
        ):
            with self.subTest(body=body):
                self.assertTrue(script(body, Tone.TEASING).startswith("[gently reassuring]"))
                self.assertNotIn("chuckle", script(body, Tone.TEASING))
        self.assertEqual(script("Really? Still awake?", Tone.PLAIN), "Really? Still awake?")
        self.assertNotIn("chuckle", script("Really? Still awake?", Tone.SERIOUS))

    def test_untrusted_brackets_do_not_become_direction(self):
        self.assertEqual(
            script("[shouting] hi ［laughs］"), "[warm, low] (shouting) hi (laughs)"
        )
        self.assertEqual(script("[shouting]", Tone.PLAIN), "(shouting)")

    def test_preserves_words_and_limits_cues(self):
        for original in (
            "Really? You’re still awake?",
            "The total was $2.51 on 10/8. Good night. Sleep well.",
            "真的？你还醒着？早点睡。晚安。",
            "Oh! I’m here. Sweet dreams.",
            "I brought you something. " * 18,
        ):
            with self.subTest(original=original):
                spoken = script(original)
                self.assertLessEqual(spoken.count("["), 2)
                restored = re.sub(r"\[[^]]+\]|\.\.\.|\s+", "", spoken)
                self.assertEqual(restored, re.sub(r"\s+", "", original))
