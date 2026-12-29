"""A small receipt for one canonical web turn. Never retain prompts, results or credentials."""
import hashlib
import json
import re
import sqlite3
import time
import unicodedata
from contextlib import closing

from .web_session_context import META_KEY, CURRENT_VERSION

STATES = ("available", "read", "partial", "unread", "unknown")
BAD = re.compile(r"sk[-_]|gh[pousr]_|github_pat|bearer|eyJ[A-Za-z0-9_-]{8}|access.?key|api.?key|password|secret|token|密钥|密码|://|[A-Za-z0-9_-]{24}", re.I)
KINDS = ("file", "tree", "photo", "prompt", "profile", "skill", "world", "field",
         "lore", "past", "recall", "history", "images", "omitted", "continuity", "memory", "moment", "project_tools", "citation", "confirmed")
TABLE = """CREATE TABLE IF NOT EXISTS web_input_receipts(
  provider TEXT, sid TEXT, mid INTEGER, stamp INTEGER, evidence TEXT, PRIMARY KEY(provider,sid,mid))"""
ERRORS = (sqlite3.Error, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, RecursionError, OSError)


def label(value):
    if not isinstance(value, str):
        return ""
    value = unicodedata.normalize("NFKC", value).strip()
    if BAD.search(value) or not re.fullmatch(r"[\w .·()（）\[\]【】、，\-]{1,90}", value):
        return ""
    return value


def opaque(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


def provider(store):
    return "codex" if hasattr(store, "generation_path") else "api"


def _load(db, key):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='web_input_receipts'").fetchone():
        return {}
    row = db.execute("SELECT evidence FROM web_input_receipts WHERE provider=? AND sid=? AND mid=?", key).fetchone()
    return json.loads(row[0]) if row else {}


def update(db, key, change):
    # Runs within the same transaction as permission checks. A missing receipt
    # must never change tool results, retry an operation or block a reply.
    try:
        db.execute(TABLE)
        data = _load(db, key)
        change(data)
        now = int(time.time())
        db.execute("INSERT OR REPLACE INTO web_input_receipts VALUES(?,?,?,?,?)",
                   (*key, now, json.dumps(data, ensure_ascii=False, separators=(",", ":"))))
        if key[2] % 32 == 0:
            db.execute("DELETE FROM web_input_receipts WHERE stamp<?", (now-86400,))
    except ERRORS:
        return


def native_input(path, sid, mid, reused):
    try:
        with closing(sqlite3.connect(path, timeout=.5)) as db, db:
            update(db, ("codex", sid, mid), lambda data: data.update(reused=bool(reused)))
    except ERRORS:
        return


def workspace(db, tool):
    """Freeze only explicitly visible names. Inspect/list operations are not reads."""
    from . import web_workspace as desk, workspace_chat as chat
    b = tool.b
    try:
        link = desk.access(db, b.frozen["relationship_id"], b.sid)
        if not link or link["token"] != tool.token or not desk.journal.current_input(db, b.sid, b.mid):
            return
        pid = link["project"]
        visible = (chat.catalog(db, pid, chat.selected(db, tool.token)) if tool.development else
                   {"files": desk.files(db, pid), "tree": [], "photos": []})
        files = {}
        for kind, group in (("file", "files"), ("tree", "tree"), ("photo", "photos")):
            for f in visible[group]:
                name = f.get("path") or f.get("name") or f.get("title", "")
                if kind == "file" and name.endswith(".zip"):
                    continue
                key = opaque(kind + ":" + (f.get("id") or name))
                files[key] = dict(kind=kind, label=label(name.split("/")[-1]), state="available")
        def put(data):
            data.setdefault("grant", opaque(tool.token))
            data.setdefault("files", files)
            from . import project_capabilities as caps
            project = caps.chat(db, b.sid, b.mid)
            if project and project[0]:
                data.setdefault("project_tools", len(project[0]))
        update(db, (provider(b.store), b.sid, b.mid), put)
    except ERRORS:
        return


def read(db, tool, kind, ref, *, start=0, length=0, total=0, digest="", excerpt=False):
    b = tool.b
    def put(data):
        if data.get("grant") != opaque(tool.token):
            return
        f = data["files"].get(opaque(kind + ":" + ref))
        if not f:
            return
        if excerpt:
            if f["state"] == "available":
                f.update(state="partial", excerpt=True)
            return
        if f.get("revision") != digest:
            f.update(revision=digest, spans=[])
            f.pop("total", None)
        merged = []
        for left, right in sorted([*f["spans"], [start, start+length]]):
            if merged and left <= merged[-1][1]:
                merged[-1][1] = max(right, merged[-1][1])
            else:
                merged.append([left, right])
        if total >= 0:
            f["total"] = total
        state = "read" if merged == [[0, f.get("total", -1)]] else "partial" if any(a < b for a, b in merged) else "unknown"
        f.update(state=state, spans=merged[:32], excerpt=False)
    update(db, (provider(b.store), b.sid, b.mid), put)


def _contexts(db, context, log, add, assembled):
    world = context.get("world")
    if world:
        from .web_worlds import FIELDS
        state = "read" if assembled else "unknown"
        add("world", state, world.get("title"))
        for key, title in FIELDS.items():
            if world.get("fields", {}).get(key, "").strip():
                add("field", state, title)
        scene = world.get("scene") or {}
        for key, kind in (("facts", "lore"), ("past", "past")):
            if scene.get(key):
                add(kind, state, n=len(scene[key]))
        if scene.get("recall") and scene.get("mode") in ("ai", "both"):
            add("recall", state)
        return
    refs = context.get("core_refs") or []
    ids = refs.get("ids", []) if isinstance(refs, dict) else refs
    available = refs.get("available", []) if isinstance(refs, dict) else []
    if ids or available:
        from .web_core_settings import rule_fields
        cols = rule_fields(db)
        for rev in [*ids, *available][:64]:
            row = db.execute(f"SELECT kind,title,{cols} FROM web_core_documents WHERE rev=? AND used=1", (rev,)).fetchone()
            if not row:
                add("profile", "unknown")
                continue
            kind, name, triggers, _, mode = row
            if rev in available:
                state = "read" if rev in log.get("skills", []) else "available"
            else:
                fixed = mode == "resident" if kind == "skill" else not json.loads(triggers)
                state = "read" if assembled and not (fixed and log.get("reused")) else "unknown"
            add(kind, state, name)


def receipt(db, service, sid, mid, source, details, *, final=False, completed=False):
    from .project_capabilities import restricted
    if restricted(source, sid) or source.get("synthetic") or source.get("autonomous"):
        return None
    items = []
    def add(kind, state, name="", n=0, excerpt=False):
        if kind not in KINDS or state not in STATES or len(items) >= 256:
            return
        item = {"kind": kind, "state": state}
        if label(name):
            item["label"] = label(name)
        if type(n) is int and 0 < n <= 100000:
            item["count"] = n
        if excerpt and state == "partial":
            item["excerpt"] = True
        items.append(item)

    try:
        key = (service, sid, mid)
        log = _load(db, key)
        assembled = "reused" in log if service == "codex" else details.get("assembled") is True
        context = source.get(META_KEY) or {}
        if not assembled and not log:
            return None
        if not context.get("world"):
            if context.get("confirmed_notes"):
                for note in context["confirmed_notes"]:
                    add("confirmed", "read" if assembled else "unknown", "来源 "+note[0][:8]+" 版本 "+str(note[1]))
            if source.get("keepsake_reference"):
                add("citation", "read" if assembled else "unknown")
            if "files" in log:
                # A revoked scope must not be replaced by today's project.
                active = db.execute("SELECT token FROM desk_access WHERE session_id=? AND token IS NOT NULL",
                                    (sid,)).fetchall()
                if any(opaque(t[0]) == log["grant"] for t in active):
                    if log.get("project_tools"):
                        add("project_tools", "available", n=log["project_tools"])
                    for f in log["files"].values():
                        state = f["state"]
                        if state == "available" and final:
                            state = "unread" if completed else "unknown"
                        add(f["kind"], state, f["label"], excerpt=f.get("excerpt"))
            if log.get("moment"):
                add("moment", "read")
        if context.get("version") in (1, CURRENT_VERSION):
            _contexts(db, context, log, add, assembled)
        if service == "api" and assembled:
            if details.get("history_messages"):
                add("history", "partial" if details.get("history_excerpted") else "read", n=details["history_messages"])
            if details.get("omitted_groups"):
                add("omitted", "unread", n=details["omitted_groups"])
            if details.get("continuity"):
                add("continuity", "read")
        if assembled and source.get("attachments") and not source.get("transcribed"):
            n = sum(a.get("kind") == "image" for a in source["attachments"])
            if n:
                add("images", "read", n=n)
        if not context.get("world"):
            add("memory", "unknown")
        if final and log:
            db.execute("DELETE FROM web_input_receipts WHERE provider=? AND sid=? AND mid=?", key)
        return items or None
    except ERRORS:
        return None
