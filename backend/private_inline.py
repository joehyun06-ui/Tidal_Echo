"""Optional pending thought, shared note, shared diary and private diary, in one answer.

Split before processing public heart cards. Once a private boundary is seen,
nothing after it can become public, even after a bad close or a second tag.
"""
import asyncio
from dataclasses import dataclass
import json
import re

from . import call_scene, scent_book, web_records, web_elsewhere, web_life_time, still_true, web_overnight
from . import web_message_quote as quotes
from . import trace_inline, web_private_room as room, web_nest_gifts as gifts, pending_thoughts as later

from . import web_blackbox as mood, bubble_inline as bubbles, chat_choices as choices, wake_attention as attention

BUBBLE, END_BUBBLE = "<gt-bubble>", "</gt-bubble>"

BOX, END_BOX = "<gt-box>", "</gt-box>"
LATER, END_LATER = "<gt-later>", "</gt-later>"
NOTE, END_NOTE = "<gt-note>", "</gt-note>"
DIARY, END_DIARY = "<gt-diary>", "</gt-diary>"
OPEN = "<gt-private>"
CLOSE = "</gt-private>"
# Be permissive only when hiding. Execution requires the exact terminal frame,
# the current ticket, a valid command and a durable public delivery.
TAG = re.compile(r"(?:<|&lt;|＜)\s*/?\s*gt[-_ ]?(?:quote|au|now|pick|song|sound|privat|diar|note|later|box|bubble|chat|life|wake)", re.I)
BARE = re.compile(r"""[{,]\s*["'](?:gt_quote|gt_au|gt_now|gt_pick|gt_song|gt_sound|gt_wake|gt_life|gt_chat|gt_bubble|gt_box|gt_tone|gt_later|gt_note|gt_diary|gt_private|room_choice|paragraphs|write|decisions|allow_full|public_preview)["']\s*:""", re.I)
STARTS = tuple(prefix + close + name for prefix in ("<", "&lt;", "＜")
               for close in ("", "/") for name in ("gt-quote>", "gtquote>", "gt-au>", "gtau>", "gt-now>", "gtnow>", "gt-pick>", "gtpick>", "gt-song>", "gtsong>", "gt-sound>", "gtsound>", "gt-wake>", "gtwake>", "gt-life>", "gtlife>", "gt-chat>", "gtchat>", "gt-bubble>", "gtbubble>", "gt-box>", "gtbox>", "gt-private>", "gtprivate>", "gt-note>", "gtnote>", "gt-diary>", "gtdiary>", "gt-later>", "gtlater>"))
FIELDS = ("gt_quote", "gt_au", "gt_now", "gt_pick", "gt_song", "gt_sound", "gt_wake", "gt_life", "gt_chat", "gt_bubble", "gt_box", "gt_tone", "gt_later", "gt_note", "gt_diary", "gt_private", "room_choice", "paragraphs", "write", "decisions", "allow_full", "public_preview")


def project(raw, *, live=False, notes=None, diaries=None, thoughts=None, boxes=None, keeps=None, chats=None, lives=None, wakes=None, sounds=None, songs=None, stories=None, living=None, picks=None, references=None):
    """Return a safe prefix and at most one complete private JSON string."""
    tag, bare = TAG.search(raw), BARE.search(raw)
    if bare and (not tag or bare.start() < tag.start()):
        return raw[:bare.start()].rstrip(), None
    if tag:
        body = raw[:tag.start()].rstrip()
        tail = raw[tag.start():].rstrip()
        if live or not body or raw[tag.start()-1] != "\n":
            return body, None
        # Only release complete, ordered frames after checking the entire suffix.
        outputs = []
        for start, close, size, dest in (("<gt-quote>", "</gt-quote>", 180, references), ("<gt-au>", "</gt-au>", 2000, stories), ("<gt-now>", "</gt-now>", 1800, living), ("<gt-pick>", "</gt-pick>", 240, picks), ("<gt-song>", "</gt-song>", 2050, songs), ("<gt-sound>", "</gt-sound>", 500, sounds), ("<gt-chat>", "</gt-chat>", 180, chats), ("<gt-life>", "</gt-life>", 800, lives), ("<gt-wake>", "</gt-wake>", 1200, wakes), (BOX, END_BOX, 1200, boxes), (BUBBLE, END_BUBBLE, 3200, keeps), (LATER, END_LATER, 2400, thoughts), (NOTE, END_NOTE, 6000, notes), (DIARY, END_DIARY, 25000, diaries)):
            if not tail.startswith(start):
                continue
            value, end, rest = tail[len(start):].partition(close)
            if not end or len(value) > size or TAG.search(value) or (rest and not rest.startswith("\n")):
                return body, None
            tail = rest[1:]
            if dest is not None:
                outputs.append((dest, value))
        candidate = None
        if tail:
            if not tail.startswith(OPEN) or not tail.endswith(CLOSE) or len(tail)>12000+len(OPEN)+len(CLOSE):
                return body, None
            candidate = tail[len(OPEN):-len(CLOSE)]
            if TAG.search(candidate):
                return body, None
        for dest,value in outputs:
            dest.append(value)
        return body,candidate
    if live:
        # Hold delimiters across arbitrary token boundaries. Do not expose
        # an unfinished object while its initial key could still be private.
        start = max(raw.rfind(c) for c in "<&＜")
        if start >= 0:
            fragment = "".join(raw[start:].lower().split()).replace("_", "-")
            if any(p.startswith(fragment) for p in STARTS):
                raw = raw[:start]
        mark = max(raw.rfind("{"), raw.rfind(","))
        if mark >= 0:
            fragment = "".join(raw[mark+1:].lower().split()).replace("'", '"')
            if any(('"' + key + '":').startswith(fragment) for key in FIELDS):
                raw = raw[:mark]
        raw = raw.rstrip()
    return raw, None


def protect(text, guard, live):
    """Never forward an exact copy of a cue or ticket, even across deltas."""
    if not isinstance(guard, tuple):
        return text
    for phrase in guard:
        text = text.replace(phrase, "…")
        if live:
            for size in range(min(len(text), len(phrase)-1), 0, -1):
                if text.endswith(phrase[:size]):
                    text = text[:-size]
                    break
    return text


def private_arguments(args, nonce):
    """Block a misrouted frame before a tool can store or forward it."""
    if not nonce:
        return False
    payload = json.dumps(args, ensure_ascii=False)
    needles = nonce if isinstance(nonce, tuple) else (nonce,)
    return (any(part in payload for part in needles) or bool(TAG.search(payload))
            or bool(re.search(r"(?i)(?:<|&lt;|＜)\s*/?\s*(?:gt[_ -]?heart|trace(?:\s+lock))",payload))
            or bool(re.search(r'"locked"\s*:\s*true',payload.replace('\\"', '"'),re.I))
            or bool(BARE.search(payload.replace('\\"', '"'))))


def separate(data, diary, nonce):
    """Reject a copied private paragraph. Never read an earlier diary entry."""
    if diary is not None:
        cmd = json.loads(diary, object_pairs_hook=room.distinct)
        if cmd.get("gt_private") != nonce or set(cmd) - {"gt_private", "write", "decisions", "room_choice"}:
            return None
        paragraphs = cmd.get("write", {}).get("paragraphs", [])
        if not isinstance(paragraphs, list):
            return None
        parts = ["".join(p.split()).casefold() for p in paragraphs]
        for key in ("text", "title", "url", "trigger", "quote"):
            value = "".join(data.get(key, "").split()).casefold()
            if value and any(p and (p in value or value in p) for p in parts):
                return None
    return data


def separate_note(data, diary, nonce):
    return separate(gifts.fields(data), diary, nonce)


@dataclass(repr=False)
class Joint:
    plan: room.Plan | gifts.Offer | later.Offer | mood.Offer | bubbles.Offer | choices.Offer | attention.Context | scent_book.Book | call_scene.Turn | web_records.Offer | web_elsewhere.Turn | web_life_time.Turn | still_true.Turn | web_overnight.Turn
    heart: object
    candidate: str | None = None
    offer: gifts.Offer | None = None
    shared: dict | None = None
    pending: later.Offer | None = None
    action: dict | None = None
    box: mood.Offer | None = None
    change: dict | None = None
    bubble: bubbles.Offer | None = None
    keep: dict | None = None
    chat: choices.Offer | None = None
    decision: str | None = None
    wake: attention.Context | None = None
    update: dict | None = None
    book: scent_book.Book | None = None
    scene: call_scene.Turn | None = None
    sound: dict | None = None
    record: web_records.Offer | None = None
    song: dict | None = None
    story: web_elsewhere.Turn | None = None
    clock: web_life_time.Turn | None = None
    changes: tuple | None = None
    living: still_true.Turn | None = None
    facts: tuple | None = None
    night: web_overnight.Turn | None = None
    pick: tuple | None = None
    write_attempt: bool = False
    diary_offer: gifts.Offer | None = None
    entry: dict | None = None
    reference: quotes.Offer | None = None
    quote_id: int | None = None

    @property
    def muted(self):
        return bool(self.chat and self.chat.prefs["muted"])

    @property
    def tool_guard(self):
        # Explicitly repeating an ordinary fact in conversation is permissible.
        # A different window's exact excerpt must not become an external tool argument.
        if self.living:
            return self.guard + self.living.excerpts
        return self.guard

    @property
    def guard(self):
        if self.story:
            return (self.story.nonce,)
        if not self.box and not self.bubble and not self.chat and not self.wake and not self.book and not self.scene and not self.record and not self.clock and not self.living and not self.night:
            return self.plan.nonce
        parts = [self.plan.nonce]
        if self.box:
            parts.extend(item[k] for _, item in self.box.cues.values()
                         for k in ("reason", "relief") if len(item[k]) >= 4)
        if self.bubble:
            # Explicitly shared excerpts belong to this invitation only.
            # Don't let verbatim copies leak to tools or other writing features.
            parts.extend(self.bubble.excerpts)
        if self.wake:
            parts.extend(self.wake.excerpts)
        if self.book:
            parts.extend(self.book.excerpts)
        return tuple(parts)

    def public(self, text, *, live=False):
        if self.story:
            return protect(text, self.guard, live)
        if live and (self.night or self.record or self.scene or self.book and self.book.writing):
            return ""
        if live and self.chat and (self.chat.split or self.muted or self.chat.prefs["allow"]):
            return ""
        return protect(text, self.guard, live) if self.box or self.bubble or self.chat or self.wake or self.book or self.scene or self.record or self.clock or self.living or self.night else text

    @property
    def sid(self):
        return self.plan.sid

    @property
    def mid(self):
        return self.plan.mid

    @property
    def instruction(self):
        if self.story:
            return self.story.instruction
        hint = getattr(self.heart, "instruction", self.heart)
        parts = [hint]
        if self.book:
            parts.append(self.book.instruction)
        if self.chat:
            parts.append(self.chat.instruction)
        if self.box:
            parts.append(self.box.instruction)
        if self.bubble:
            parts.append(self.bubble.instruction)
        if self.pending:
            parts.append(self.pending.instruction)
        if self.offer:
            parts.append(self.offer.instruction)
        if self.diary_offer:
            parts.append(self.diary_offer.instruction)
        if isinstance(self.plan, room.Plan):
            parts.append(self.plan.instruction)
        if self.diary_offer:
            order = [tag for tag, enabled in (
                ("gt-quote", self.reference), ("gt-box", self.box), ("gt-bubble", self.bubble), ("gt-later", self.pending),
                ("gt-note", self.offer), ("gt-diary", True), ("gt-private", isinstance(self.plan, room.Plan))
            ) if enabled]
            if len(order) > 1:
                parts.append("只用本轮获准的标记，各自单独一行，依次为" + "、".join(order) + "。各自独立创作，不得互相抄录。")
        elif self.bubble:
            parts.append("只用本轮获准的标记。各自单独一行，依次为 gt-box、gt-bubble、gt-later、gt-note、gt-private，不得互相抄录。")
        elif self.box:
            parts.append("可选标记只出现在最终正文后的独立行，按 gt-box、gt-later、gt-note、gt-private 排列。不可互相复制。")
        elif self.pending and (self.offer or isinstance(self.plan, room.Plan)):
            parts.append("可选标记只出现在最终正文后的独立行，按 gt-later、gt-note、gt-private 排列。不可互相复制。")
        if self.clock:
            parts.append(self.clock.instruction)
        if self.wake:
            parts.append(self.wake.instruction)
            parts.append("如留字条，gt-wake 放在 gt-chat 之后、gt-box 等标记之前。")
        if self.scene:
            parts.append(self.scene.instruction)
        if self.record:
            parts.append(self.record.instruction)
        if self.night:
            parts.append(self.night.instruction)
        if self.living:
            parts.append(self.living.instruction)
        if self.reference:
            parts.append(self.reference.instruction)
        return "\n".join(p for p in parts if p)

    def finish(self, raw):
        if self.story:
            frames = []
            body, _ = project(raw, stories=frames)
            self.story.parse(frames)
            return trace_inline.split(self.public(body))[0]
        notes, thoughts, boxes, keeps = [], [], [], []
        box_reason = ""
        self.change = self.keep = None
        self.entry = self.shared = self.action = None
        diaries, references = [], []
        self.quote_id = None
        chats, wakes, sounds = [], [], []
        self.sound = self.song = None
        songs, lives, facts, picks = [], [], [], []
        self.facts = None
        self.changes = self.update = None
        if self.book and self.book.writing:
            raw = self.book.frame(raw, self.guard)
        safe, self.candidate = project(raw, references=references, notes=notes, diaries=diaries, thoughts=thoughts, boxes=boxes, keeps=keeps, chats=chats, lives=lives, wakes=wakes, sounds=sounds, songs=songs, living=facts, picks=picks)
        # A later guard can veto the private write. Still compare against its
        # original candidate when deciding whether a shared entry is safe.
        private_source = self.candidate
        # Retain one bit even if the suffix was truncated or a privacy guard
        # drops the command. Never keep a rejected draft for a second attempt.
        if isinstance(self.plan, room.Plan):
            suffix = raw[len(safe):]
            self.write_attempt = room.attempted_write(suffix, framed=self.candidate is not None)
        self.pick = self.night.parse(picks[0]) if self.night and len(picks)==1 else None
        self.decision = self.chat.parse(chats[0]) if self.chat and len(chats)==1 else None
        if self.muted or self.decision == "禁言":
            face = trace_inline.split(safe)[0].strip()
            if choices.expressive(face):
                return face
            self.decision = None
            if self.muted:
                return "🤐"
        if self.reference and len(references) == 1:
            self.quote_id = self.reference.parse(references[0])
        if self.living:
            safe = self.public(safe)
            self.facts = tuple(facts)
        if self.clock:
            safe = self.public(safe)
            if len(lives) == 1:
                self.changes = self.clock.parse(lives[0])
        if self.record:
            if len(songs) == 1:
                try:
                    item = self.record.parse(songs[0], self.guard)
                    if item and all(separate({"text": item[field]}, self.candidate, self.record.nonce)
                                    for field in ("title", "artist", "note")):
                        self.song = item
                except Exception:
                    self.song = None
            safe = self.public(safe)
        if self.scene:
            if len(sounds) == 1:
                self.sound = self.scene.parse(sounds[0])
            safe = self.public(safe)
        if self.wake:
            safe = self.public(safe)
            if wakes:
                try:
                    cmd = json.loads(wakes[0], object_pairs_hook=room.distinct)
                    if (cmd.pop("gt_wake") == self.wake.nonce and self.wake.nonce not in json.dumps(cmd)
                            and not any(s in wakes[0] for s in self.guard[1:] if s not in self.wake.excerpts)
                            and all(separate({"text":cmd.get(key,"")}, self.candidate, self.wake.nonce)
                                    for key in ("scene","note"))):
                        self.update = attention.change(cmd)
                except Exception:
                    self.update = None
            if any(s in part for s in self.wake.excerpts for part in
                   notes + thoughts + boxes + keeps + [self.candidate or ""]):
                notes, thoughts, boxes, keeps, self.candidate = [], [], [], [], None
        if self.book:
            if any(s in part for s in self.book.excerpts for part in
                   notes + thoughts + boxes + keeps + chats + wakes + [self.candidate or ""]):
                notes, thoughts, boxes, keeps, self.candidate = [], [], [], [], None
                self.decision = self.update = None
            safe = self.public(safe)
        if self.chat:
            safe = self.public(safe)
        if self.box or self.bubble:
            safe = self.public(safe)
            if any(phrase in part for phrase in self.guard[1:] for part in notes + thoughts + [self.candidate or ""]):
                notes, thoughts, self.candidate = [], [], None
            if boxes and self.box:
                try:
                    cmd = json.loads(boxes[0], object_pairs_hook=room.distinct)
                    parsed = mood.fields(cmd, self.box)
                    box_reason = why = parsed.get("reason", "")
                    copied = self.bubble and any(s in why for s in self.bubble.excerpts)
                    if (not why or (not copied and self.box.nonce not in why and why not in safe and
                            not any(why in part for part in notes + thoughts + [self.candidate or ""]) and
                            separate({"text":why}, self.candidate, self.box.nonce))):
                        self.change = cmd
                except Exception:
                    self.change = None
        if keeps and self.bubble:
            try:
                cmd = self.bubble.validate(json.loads(keeps[0], object_pairs_hook=room.distinct))
                content = (cmd["text"], cmd.get("title", ""))
                blocked = [*self.guard, *[v for v in box_reason.splitlines() if v]]
                if (not any(x in value for x in blocked for value in content)
                        and not any(len(v) >= 4 and v in box_reason for v in content)
                        and not any(v and v in p for v in content for p in notes + thoughts)
                        and separate(cmd, self.candidate, self.bubble.nonce)):
                    self.keep = cmd
            except Exception:
                self.keep = None
        if notes and self.offer:
            try:
                data = json.loads(notes[0], object_pairs_hook=room.distinct)
                if isinstance(data, dict) and data.pop("gt_note", None) == self.offer.nonce:
                    self.shared = separate_note(data, self.candidate, self.offer.nonce)
            except Exception:
                pass
        if diaries and self.diary_offer:
            try:
                data = json.loads(diaries[0], object_pairs_hook=room.distinct)
                nonce = self.diary_offer.nonce
                if data.pop("gt_diary") == nonce:
                    entry = gifts.diary_fields(data)
                    # Check decoded text, including escaped characters and bold spans.
                    plain = entry["text"].replace("**", "")
                    blocked = [nonce, *box_reason.splitlines()]
                    if isinstance(self.tool_guard, tuple):
                        blocked.extend(self.tool_guard)
                    if (not any(p and p in plain for p in blocked)
                            and separate({"text":plain}, private_source, nonce)):
                        self.entry = entry
            except Exception:
                self.entry = None
        if thoughts and self.pending:
            try:
                command = json.loads(thoughts[0], object_pairs_hook=room.distinct)
                data = later.fields(command, self.pending)
                if separate(data, self.candidate, self.pending.nonce):
                    self.action = command
                if self.entry and data.get("text") and later.norm(data["text"]) in later.norm(self.entry["text"]):
                    self.entry = None
                if self.shared and data.get("text") and later.norm(data["text"]) in later.norm(self.shared["text"]):
                    self.shared = self.action = None
            except Exception:
                self.action = None
        if hasattr(self.heart, "finish"):
            return self.heart.finish(safe)
        return trace_inline.split(safe)[0]

    def commit(self, reply, db=None):
        if self.story:
            self.story.commit(reply, db)
            return
        pick, self.pick = self.pick, None
        if self.night:
            self.night.commit(reply, pick, db)
        song, self.song = self.song, None
        if self.record and song:
            self.record.commit(reply, song, db)
        sound, self.sound = self.sound, None
        if self.scene:
            self.scene.commit(reply, sound, db)
        decision, self.decision = self.decision, None
        if self.chat and decision:
            choices.commit(self.chat, decision, reply, db)
        changes, self.changes = self.changes, None
        if self.clock and changes and not self.muted and decision != "禁言":
            self.clock.commit(changes, reply, db)
        facts, self.facts = self.facts, None
        if self.living and facts is not None and not self.muted and decision != "禁言":
            self.living.commit(facts, reply, db)
        update, self.update = self.update, None
        if self.wake and update:
            self.wake.chat_commit(update, reply, db)
        candidate, self.candidate = self.candidate, None
        shared, self.shared = self.shared, None
        entry, self.entry = self.entry, None
        action, self.action = self.action, None
        outcome = None
        if isinstance(self.plan, room.Plan):
            rejected = self.write_attempt and candidate is None
            self.write_attempt = False
            outcome = room.commit(self.plan, reply, candidate, db, rejected=rejected)
        if self.offer and shared:
            gifts.commit(self.offer, shared, reply, db)
        if self.diary_offer and entry:
            gifts.commit(self.diary_offer, entry, reply, db)
        if self.pending and action:
            later.commit(self.pending, action, reply, db)
        change, self.change = self.change, None
        if self.box and change:
            mood.commit(self.box, change, reply, db)
        keep, self.keep = self.keep, None
        if self.bubble and keep:
            bubbles.commit(self.bubble, keep, reply, db)
        return outcome


async def prepare(path, sid, mid, provider, persona, writer, scorer, *, native=None):
    story = await asyncio.to_thread(web_elsewhere.turn, path, sid, mid)
    if story:
        return Joint(story, "", story=story)
    from .inner_trace import prepare as heart
    reference = plan = offer = diary_offer = pending = box = bubble = chat = wake = book = scene = record = clock = living = night = None
    if provider == "api" or native:
        chat = await asyncio.to_thread(choices.offer, path, sid, mid, native)
        if chat and chat.prefs["muted"]:
            return Joint(chat, "", chat=chat)
        plan = await room.prepare(path, sid, mid, native)
        offer = await asyncio.to_thread(gifts.offer, path, sid, mid, native, nonce=plan.nonce if plan else None)
        existing = plan or offer
        diary_offer = await asyncio.to_thread(gifts.offer, path, sid, mid, native,
                                             nonce=existing.nonce if existing else None, diary=True)
        existing = existing or diary_offer
        pending = await asyncio.to_thread(later.offer, path, sid, mid, native, existing.nonce if existing else None)
        existing = existing or pending
        box = await asyncio.to_thread(mood.offer, path, sid, mid, native, existing.nonce if existing else None)
    joint = plan or offer or diary_offer or pending or box
    if provider == "api" or native:
        bubble = await asyncio.to_thread(bubbles.offer, path, sid, mid, native, joint.nonce if joint else None)
        joint = joint or bubble
        if chat and joint:
            chat.nonce = joint.nonce
        joint = joint or chat
        wake = await asyncio.to_thread(attention.offer, path, sid, provider, mid=mid, native=native,
                                       nonce=joint.nonce if joint else None)
        joint = joint or wake
        book = await asyncio.to_thread(scent_book.offer, path, sid, mid, provider, native,
                                       joint.nonce if joint else None)
        joint = joint or book
        scene = await asyncio.to_thread(call_scene.offer, path, sid, mid, native, joint.nonce if joint else None)
        joint = joint or scene
        night = await asyncio.to_thread(web_overnight.offer, path, sid, mid, native, joint.nonce if joint else None)
        joint = joint or night
        if not scene:
            record = await asyncio.to_thread(web_records.offer, path, sid, mid, native, joint.nonce if joint else None)
            joint = joint or record
            clock = await asyncio.to_thread(web_life_time.offer, path, sid, mid, native, joint.nonce if joint else None)
            joint = joint or clock
        if (not scene or night) and not (book and book.writing):
            living = await asyncio.to_thread(still_true.offer, path, sid, mid, native, joint.nonce if joint else None)
            joint = joint or living
        reference = await asyncio.to_thread(quotes.offer, path, sid, mid, joint.nonce if joint else None)
        joint = joint or reference
    hint = await heart(path, sid, mid, provider, persona, writer, scorer=scorer, single_pass=bool(joint))
    if book:
        if book.writing and hasattr(hint, "book"):
            hint.book = book
        else:
            book.writing = False
    return Joint(joint, hint, reference=reference, offer=offer, diary_offer=diary_offer, pending=pending, box=box, bubble=bubble, chat=chat,
                 wake=wake, book=book, scene=scene, record=record, clock=clock, living=living, night=night) if joint else hint
