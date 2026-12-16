"""One optional terminal diary operation, never a function/tool round.

Split before processing public heart cards. Once a private boundary is seen,
nothing after it can become public, even after a bad close or a second tag.
"""
from dataclasses import dataclass
import json
import re

from . import trace_inline, web_private_room as room

OPEN = "<gt-private>"
CLOSE = "</gt-private>"
# Be permissive only when hiding. Execution requires the exact terminal frame,
# the current ticket, a valid command and a durable public delivery.
TAG = re.compile(r"(?:<|&lt;|＜)\s*/?\s*gt[-_ ]?privat", re.I)
BARE = re.compile(r"""[{,]\s*["'](?:gt_private|paragraphs|write|decisions|allow_full|public_preview)["']\s*:""", re.I)
STARTS = tuple(prefix + close + name for prefix in ("<", "&lt;", "＜")
               for close in ("", "/") for name in ("gt-private>", "gtprivate>"))
FIELDS = ("gt_private", "paragraphs", "write", "decisions", "allow_full", "public_preview")


def project(raw, *, live=False):
    """Return a safe prefix and at most one complete private JSON string."""
    tag, bare = TAG.search(raw), BARE.search(raw)
    if bare and (not tag or bare.start() < tag.start()):
        return raw[:bare.start()].rstrip(), None
    if tag:
        body = raw[:tag.start()].rstrip()
        tail = raw[tag.start():].rstrip()
        if (not live and body and raw[tag.start()-1] == "\n" and tail.startswith(OPEN)
                and tail.endswith(CLOSE) and len(tail) <= 12000 + len(OPEN) + len(CLOSE)):
            candidate = tail[len(OPEN):-len(CLOSE)]
            if not TAG.search(candidate):
                return body, candidate
        return body, None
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


def private_arguments(args, nonce):
    """Block a misrouted frame before a tool can store or forward it."""
    if not nonce:
        return False
    payload = json.dumps(args, ensure_ascii=False)
    return (nonce in payload or bool(TAG.search(payload))
            or bool(BARE.search(payload.replace('\\"', '"'))))


@dataclass(repr=False)
class Joint:
    plan: room.Plan
    heart: object
    candidate: str | None = None

    @property
    def sid(self):
        return self.plan.sid

    @property
    def mid(self):
        return self.plan.mid

    @property
    def instruction(self):
        hint = getattr(self.heart, "instruction", self.heart)
        return (hint + "\n" if hint else "") + self.plan.instruction

    def finish(self, raw):
        safe, self.candidate = project(raw)
        if hasattr(self.heart, "finish"):
            return self.heart.finish(safe)
        return trace_inline.split(safe)[0]

    def commit(self, reply, db=None):
        candidate, self.candidate = self.candidate, None
        room.commit(self.plan, reply, candidate, db)


async def prepare(path, sid, mid, provider, persona, writer, scorer, *, native=None):
    from .inner_trace import prepare as heart
    plan = None
    if provider == "api" or native:
        plan = await room.prepare(path, sid, mid, native)
    hint = await heart(path, sid, mid, provider, persona, writer, scorer=scorer, single_pass=bool(plan))
    return Joint(plan, hint) if plan else hint
