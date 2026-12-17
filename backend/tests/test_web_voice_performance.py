"""The production TTS copy can add direction, never new dialogue."""

import re
import unittest

from backend.web_voice_performance import Tone, direction, script


class Performance(unittest.TestCase):
    def test_conversation_pauses_and_laughter(self):
        self.assertEqual(
            script("Really? You’re still awake?"),
            "[quietly amused, natural conversational delivery] Really? ... You’re still awake? [small chuckle]",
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
            ("It's 9:30.", "[warm, relaxed conversation] It's 9:30."),
            (
                "Lights out. Sleep well.",
                "[warm, relaxed conversation] Lights out. [softly, unhurried] Sleep well.",
            ),
            (
                "明天再聊。我在这里。",
                "[warm, relaxed conversation] 明天再聊。 [gently reassuring] 我在这里。",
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
            script("[shouting] hi ［laughs］"), "[warm, relaxed conversation] (shouting) hi (laughs)"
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
