"""Private chat drawings. Render out of transaction, publish only with a completed reply."""
from contextlib import closing, contextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import sys
import threading
import time

from . import chat_choices, pencil_scene as scene, web_journal as journal
from .pencil_runtime import LIMIT, render
from .web_worlds import Error, check

NAME = scene.NAME
definition = scene.definition
HERE = Path(__file__).resolve().parent
_SLOT = threading.BoundedSemaphore(1)


def uploads():
    return Path(os.environ.get("RELAY_UPLOAD_DIR") or HERE / "uploads")


def bind(binding):
    if not binding:
        return None
    try:
        with closing(sqlite3.connect(binding.store.path, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            if eligible(db, binding):
                return Tool(binding)
    except (sqlite3.Error, ValueError, OSError, TypeError, KeyError, AttributeError, journal.ctx.ContextError):
        pass


def eligible(db, b):
    turn = journal.current_input(db, b.sid, b.mid, allow_photo=True)
    return turn and turn[0] == b.frozen and not chat_choices.state(db, b.sid)["muted"]


def authorize(db, b, job):
    current = b.store.current(db, b.sid, b.mid)
    check(current and eligible(db, b), "stale", 409)
    if hasattr(b.store, "generation_path"):
        check(job and all(current[k] and current[k] == job[k] for k in
                          ("generation_id", "thread_id", "turn_id")), "stale", 409)
        return current["generation_id"]
    check(job is None, "stale", 409)
    return f"api-gen-{b.mid}"


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS gt_pencil_pending(
        sid TEXT, prompt INTEGER, generation TEXT, style TEXT, digest TEXT,
        expires INTEGER, jpeg BLOB, PRIMARY KEY(sid,prompt,generation,style))""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS gt_pencil_drop AFTER DELETE ON messages
                  BEGIN DELETE FROM gt_pencil_pending WHERE prompt=OLD.id; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS gt_pencil_forget AFTER UPDATE OF meta ON messages
                  WHEN json_valid(NEW.meta) AND json_extract(NEW.meta,'$.web_deleted') IS NOT NULL
                  BEGIN DELETE FROM gt_pencil_pending WHERE prompt=OLD.id; END""")
    db.execute("DELETE FROM gt_pencil_pending WHERE expires<?", (int(time.time()),))


@contextmanager
def drawing_slot(path):
    # The API and native providers can run in separate processes on the same
    # small host. Never run two rasterizers at once or block a relay writer.
    check(_SLOT.acquire(blocking=False), "drawing_busy", 409)
    try:
        with open(str(path) + ".pencil.lock", "a+b") as lock:
            if sys.platform == "linux":
                import fcntl
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise Error("drawing_busy", 409) from None
            yield
    finally:
        _SLOT.release()


class Tool(journal.Tool):
    def run(self, args, job):
        try:
            data = scene.validate(args)
        except ValueError as exc:
            return {"status":"error", "error":"invalid_drawing", "field":str(exc)[:40]}
        styles = scene.STYLES if args["style"] == "both" else (args["style"],)
        digest = hashlib.sha256(data).hexdigest()
        b = self.b
        with drawing_slot(b.store.path):
            with b.store.db() as db:
                generation = authorize(db, b, job)
                setup(db)
                key = b.sid, b.mid, generation
                found = dict(db.execute("""SELECT style,digest FROM gt_pencil_pending
                                           WHERE sid=? AND prompt=? AND generation=?""", key))
                check(all(found.get(style, digest) == digest for style in styles), "style_already_drawn", 409)
            # Decode and draw away from all DB locks. No work for an exact retry.
            missing = [style for style in styles if style not in found]
            if missing:
                root = uploads()
                root.mkdir(parents=True, exist_ok=True)
                check(os.access(root, os.W_OK) and shutil.disk_usage(root).free > 8*LIMIT, "storage_full", 503)
                seed = secrets.randbits(32)
                images = [(style, render(data, style, seed)) for style in missing]
                with b.store.db() as db:
                    check(authorize(db, b, job) == generation, "stale", 409)
                    for style, jpeg in images:
                        db.execute("INSERT INTO gt_pencil_pending VALUES(?,?,?,?,?,?,?)",
                                   (*key, style, digest, int(time.time())+1800, jpeg))
        return {"status":"success", "styles":list(styles), "state":"on_final_reply",
                "next":"画好了，会随本轮最终回复发出。请用一句自然的话收尾，无需贴链接、代码或再次调用。"}


def pending(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gt_pencil_pending'").fetchone()


def discard(db, sid, mid, generation):
    if pending(db):
        db.execute("DELETE FROM gt_pencil_pending WHERE sid=? AND prompt=? AND generation=?",
                   (sid, mid, generation))


@contextmanager
def delivery():
    """Keep a rolled-back reply from leaking an upload. Scope includes the DB commit."""
    created = []

    def attach(db, meta, quiet):
        if not pending(db):
            return
        key = meta["api_session"], int(meta["reply_to"]), meta["generation_id"]
        rows = db.execute("""SELECT style,jpeg FROM gt_pencil_pending WHERE sid=? AND prompt=?
                             AND generation=? AND expires>=? ORDER BY rowid""",
                          (*key, int(time.time()))).fetchall()
        discard(db, *key)
        if not rows or quiet or meta["finish_reason"] != "completed":
            return
        prefix = os.environ.get("RELAY_PUBLIC_PREFIX", "/relay").rstrip("/")
        items = []
        for style, data in rows:
            name = "att-" + secrets.token_urlsafe(10) + ".jpg"
            path = uploads() / name
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                created.append(path)
                stream.write(data)
            items.append({"name": ("蜡笔画" if style=="crayon" else "钢笔淡彩")+".jpg",
                          "kind":"image", "mime":"image/jpeg", "size":len(data),
                          "url":f"{prefix}/uploads/{name}"})
        meta["attachments"] = [*meta.get("attachments", []), *items]

    try:
        yield attach
    except BaseException:
        for path in created:
            with suppress(OSError):
                path.unlink()
        raise
