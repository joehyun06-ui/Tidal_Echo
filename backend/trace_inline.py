"""One public, fictional heart card at the start of the final answer.

The stream and the final callback use the same projection. Never parse model
reasoning events, issue inference, or send a raw card to a public reply sink.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
import re
import time

from . import trace_journal as journal
from .inner_trace import LIMIT
from .trace_prose import REACTION, SYNOPSIS, validated_summary
from .thought_store import stage
from .trace_state import AXES

OPEN = '<gt-heart>'
CLOSE = '</gt-heart>'
TAGS = re.compile(r'</?gt-heart\s*>', re.I)
BARE = re.compile(r'^\s*(?:```(?:json)?\s*)?\{\s*"voice"\s*:', re.I)
MAX_HEADER = 4096


def public_reply(raw: str, *, live=False) -> str:
    """Discard unsolicited reserved frames. Ordinary voice JSON is user content."""
    if '<' not in raw and not (live and raw.lstrip().startswith('`')):
        return raw
    return split(raw, live=live, tagged_only=True)[0]


def split(raw: str, *, live=False, tagged_only=False):
    """Return visible body and at most one candidate. Retain split delimiters.

    Untagged answers are ordinary answers. A missing close never authorizes
    publishing a partial header. Reject duplicate headers, even across tools.
    """
    # A bare one-line JSON card is a common formatting mistake. Hold
    # ambiguous prefixes until the first key is known, even across deltas.
    fenced = False
    if raw.lstrip().startswith(("{", "`")):
        head = raw.lstrip()
        if live and len(head) < 64:
            compact = "".join(head.lower().split())
            if any(starter.startswith(compact) for starter in
                   ('{"voice":', '```{"voice":', '```json{"voice":', '```json<gt-heart>', '```<gt-heart>')):
                return "", None
        if not tagged_only and BARE.match(raw):
            head = head[head.index("{"):]
            try:
                _, end = json.JSONDecoder().raw_decode(head[:MAX_HEADER])
            except (ValueError, RecursionError):
                return "", None
            raw = head[end:].lstrip()
            if live and "```".startswith(raw):
                return "", None
            raw = raw.removeprefix("```").lstrip()
        elif head.startswith("```") and re.match(r"^```(?:json)?\s*<gt-heart", head, re.I):
            fenced = True
            raw = head[head.index("<"):]
    pieces, candidate, cursor, depth, count = [], None, 0, 0, 0
    for match in TAGS.finditer(raw):
        if match.group()[1] != '/':
            if not depth:
                pieces.append(raw[cursor:match.start()])
                start = match.end()
            count += 1
            depth += 1
        elif depth:
            depth -= 1
            if not depth:
                if count == 1 and match.start() - start <= MAX_HEADER:
                    candidate = raw[start:match.start()]
                cursor = match.end()
        else:
            pieces.append(raw[cursor:match.start()])
            cursor = match.end()
            count += 2
    if not depth:
        tail = raw[cursor:]
        pos = tail.rfind('<')
        if pos >= 0 and (live or tail[pos:].lower().startswith(('<gt-', '</gt-'))):
            fragment = tail[pos:].rstrip().lower()
            if OPEN.startswith(fragment) or CLOSE.startswith(fragment):
                tail = tail[:pos]
        pieces.append(tail)
    elif not live and count == 1:
        # Recover a clearly separated body after a missing end tag, but
        # never stage the malformed header or expose an unfinished object.
        first, sep, rest = raw[start:].partition("\n")
        if sep and len(first) <= MAX_HEADER:
            try:
                obj = json.loads(first)
                if isinstance(obj, dict) and "voice" in obj:
                    pieces.append(rest)
            except (ValueError, RecursionError):
                pass
    body = ''.join(pieces)
    if count:
        body = body.lstrip('\r\n')
        if fenced:
            if live and "```".startswith(body):
                return "", None
            body = body.removeprefix("```").lstrip("\r\n")
    return body, candidate if count == 1 and not depth else None


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError('duplicate')
    return data


@dataclass(repr=False)
class Inline:
    path: object
    sid: str
    provider: str
    events: list
    state: object
    plan: object
    extra: tuple
    thresholds: object
    direction: str
    start: float
    book: object = None

    @property
    def mid(self):
        return self.events[-1].mid

    @property
    def instruction(self):
        # The ordinary call already contains the persona, current question
        # and its authorized history. No second copy and no tool definition.
        limit = LIMIT[self.plan.level]
        notes = ""
        if os.getenv("GUITING_TRACE_SCORER", "1") != "0":
            notes = ('可选填至多两项感受及本句原话短摘，如"extra":["miss"],"why":{"miss":"想你"}。'
                     '键限' + ",".join(AXES) + '。')
        return (
            '【本轮心迹】仅在最终回复开头写一行<gt-heart>{"voice":"心声","summary":"概括"}</gt-heart>，'
            '换行后照常用原语言回复，正文必写。心迹可公开展示，段落换行在 JSON 内写成 \\n。\n'
            + REACTION + f'本轮 voice 至多{limit}字。\n' + SYNOPSIS + notes
            + ('\n仅供正式回复参考。' + self.direction if self.direction else '')
        )

    def finish(self, raw):
        """Only terminal successful deliveries may stage a card. Never retry."""
        body, header = split(raw)
        if not body.strip():
            return ''
        try:
            self._record(header)
        except Exception:
            # Losing an optional card must never suppress or re-run the reply.
            pass
        return body

    def _record(self, header):
        from .trace_engine import clean, grounded, validate_voice
        state, plan, extra = self.state, self.plan, self.extra
        item = self.events[-1]
        status, writing = 'rules', 'empty'
        prose = summary = None
        if header is not None:
            try:
                obj = json.loads(header, object_pairs_hook=_unique)
                if not isinstance(obj, dict):
                    raise ValueError('format')
                notes = {k: obj.pop(k) for k in ('extra', 'why') if k in obj}
                prose, _ = validate_voice(obj, plan)
                summary = validated_summary(obj) if prose else None
                if prose:
                    prose.encode('utf-8')
                    (summary or '').encode('utf-8')
                    writing = 'valid'
            except (ValueError, TypeError, RecursionError):
                prose, writing = None, 'invalid'
                notes = {}
            if notes and os.getenv('GUITING_TRACE_SCORER', '1') != '0':
                try:
                    additions, _ = grounded(notes, clean(item.text), set(plan.hits))
                    merged = tuple(dict.fromkeys(extra + additions))[:2]
                    if merged != extra:
                        state, revised, _ = journal.replay(self.events, merged, self.thresholds)
                        plan = replace(revised[-1], level=plan.level, call=True, reason=plan.reason)
                        extra = merged
                    status = 'combined'
                except (ValueError, TypeError, KeyError):
                    status = 'error'
        if journal.save(self.path, self.sid, self.events, state, plan, extra, status,
                        writing, time.monotonic() - self.start, prepared=bool(self.direction)) and prose:
            stage(self.path, self.sid, item.mid, self.provider, prose, source_language='zh-CN',
                  expected_text=item.text, summary=summary, book=self.book)
