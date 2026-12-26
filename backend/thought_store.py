"""Private single-user relay. Sever a card on removal of either linked message."""
from contextlib import closing, contextmanager
from hashlib import sha256
import sqlite3
import uuid

from .trace_prose import repeats_reply


@contextmanager
def connect(path):
    with closing(sqlite3.connect(path, timeout=.5)) as conn, conn:
        conn.row_factory = sqlite3.Row
        yield conn


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS thoughts (
        id TEXT PRIMARY KEY, session_id TEXT NOT NULL, provider TEXT NOT NULL,
        prompt_id INTEGER UNIQUE NOT NULL, message_id INTEGER UNIQUE, content TEXT NOT NULL,
        source_language TEXT, created_at INTEGER DEFAULT (unixepoch()), summary TEXT)""")
    if "summary" not in {r[1] for r in conn.execute("PRAGMA table_info(thoughts)")}:
        conn.execute("ALTER TABLE thoughts ADD COLUMN summary TEXT")
    conn.execute("""CREATE TABLE IF NOT EXISTS thought_translations (
        thought_id TEXT NOT NULL, target_language TEXT NOT NULL, provider TEXT NOT NULL,
        model TEXT NOT NULL, source_hash TEXT NOT NULL, translated_content TEXT NOT NULL,
        created_at INTEGER DEFAULT (unixepoch()),
        PRIMARY KEY(thought_id, target_language, provider, model, source_hash))""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS erase_thought_translation AFTER DELETE ON thoughts
        BEGIN DELETE FROM thought_translations WHERE thought_id=OLD.id; END""")
    for name, action in (("remove", "DELETE"), ("change", "UPDATE OF text,kind,meta")):
        when = "" if name == "remove" else """WHEN OLD.text IS NOT NEW.text OR OLD.kind IS NOT NEW.kind OR
          json_extract(NEW.meta,'$.web_deleted') IS NOT NULL OR
          json_extract(OLD.meta,'$.api_session') IS NOT json_extract(NEW.meta,'$.api_session')"""
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS {name}_message_thought AFTER {action} ON messages
            {when} BEGIN DELETE FROM thoughts WHERE message_id=OLD.id OR prompt_id=OLD.id; END""")


def stage(path, sid, mid, provider, prose, *, source_language=None, expected_text=None,
          summary=None, legacy_text=None, book=None):
    # Cross-process handoff. Only seal() can attach a completed, canonical reply.
    with connect(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        initialize(conn)
        # The legacy planner reads a shorter prefix and has no observation
        # table. Still reject a changed prompt in the same write transaction.
        if legacy_text is not None and not conn.execute(
                "SELECT 1 FROM messages WHERE id=? AND substr(text,1,1800)=?",
                (mid, legacy_text)).fetchone():
            return
        if expected_text is not None:
            if not conn.execute("""SELECT 1 FROM messages m JOIN trace_observations j ON j.mid=m.id
                    WHERE m.id=? AND j.sid=? AND substr(m.text,1,4000)=? AND j.writing='valid'""",
                    (mid,sid,expected_text)).fetchone():
                return
        conn.execute("DELETE FROM thoughts WHERE message_id IS NULL AND created_at < unixepoch()-86400")
        tid = uuid.uuid4().hex
        locked = bool(book and book.card.get("locked"))
        inserted = conn.execute("""INSERT OR IGNORE INTO thoughts(id,session_id,provider,prompt_id,content,source_language,summary)
            SELECT ?,?,?,id,?,?,? FROM messages WHERE id=? AND direction='in' AND kind='user'
              AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.web_deleted') IS NULL""",
            (tid, sid, provider, "" if locked else prose, source_language, None if locked else summary, mid, sid))
        if inserted.rowcount and book and book.card:
            if (book.sid,book.mid,book.provider)!=(sid,mid,provider):
                raise ValueError("scent_scope_changed")
            book.attach(path,conn,tid,prose,summary)


def seal(conn, reply_id, meta):
    """Within the reply transaction. Only the opaque handle reaches the PWA."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='thoughts'").fetchone():
        return
    conn.execute("SAVEPOINT thought_binding")
    try:
        args = (meta["api_session"], meta["provider"], int(meta["reply_to"]))
        where = "session_id=? AND provider=? AND prompt_id=? AND message_id IS NULL"
        if meta["finish_reason"] != "completed":
            conn.execute("DELETE FROM thoughts WHERE " + where, args)
            return
        row = conn.execute("SELECT id,content,summary FROM thoughts WHERE " + where, args).fetchone()
        if row:
            # Both inline and separate writers have the canonical answer only
            # here. Discard a duplicate, never edit or retry the spoken reply.
            answer = conn.execute("SELECT text FROM messages WHERE id=?", (reply_id,)).fetchone()
            if not answer or repeats_reply(row[1], answer[0]):
                conn.execute("DELETE FROM thoughts WHERE id=?", (row[0],))
                return
            if repeats_reply(row[2], answer[0]):
                conn.execute("UPDATE thoughts SET summary=NULL WHERE id=?", (row[0],))
            conn.execute("UPDATE thoughts SET message_id=? WHERE id=?", (reply_id, row[0]))
            conn.execute("UPDATE messages SET meta=json_set(meta,'$.thought_id',?) WHERE id=?", (row[0], reply_id))
    except sqlite3.Error:
        conn.execute("ROLLBACK TO thought_binding")
    finally:
        conn.execute("RELEASE thought_binding")


def read(conn, sid, tid):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='thoughts'").fetchone():
        return None
    row = conn.execute("""SELECT t.* FROM thoughts t JOIN messages m ON m.id=t.message_id
        JOIN messages p ON p.id=t.prompt_id WHERE t.id=? AND t.session_id=?
        AND m.direction='out' AND m.kind='reply' AND p.direction='in' AND p.kind='user'
        AND json_extract(m.meta,'$.api_session')=t.session_id AND json_extract(p.meta,'$.api_session')=t.session_id
        AND json_extract(m.meta,'$.web_deleted') IS NULL AND json_extract(p.meta,'$.web_deleted') IS NULL
        AND json_extract(m.meta,'$.channel')='web' AND json_extract(m.meta,'$.provider')=t.provider
        AND json_extract(m.meta,'$.finish_reason')='completed' AND json_extract(m.meta,'$.thought_id')=t.id
        AND json_extract(m.meta,'$.source')=t.provider||'_generation'
        AND json_extract(m.meta,'$.reply_to')=CAST(t.prompt_id AS TEXT)""", (tid, sid)).fetchone()
    return dict(row) if row else None


def preview(row):
    """A stored synopsis if present; otherwise a short literal excerpt (legacy)."""
    summary = row.get("summary")
    if isinstance(summary, str) and 0 < len(summary.strip()) <= 40:
        return summary.strip()
    text = " ".join(row["content"].split())
    if len(text) <= 32:
        return text
    return text[:32].rstrip() + "…"


def cache_key(row, target, translator):
    return (row["id"], target, translator.provider, translator.model,
            sha256(row["content"].encode()).hexdigest())
