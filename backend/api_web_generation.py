"""Durable, at-most-once API Web runs. No provider retries or memory policy changes."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

TERMINAL = {"completed", "interrupted", "failed"}
MAX_TEXT = 64000


class ApiGenerationError(RuntimeError):
    def __init__(self, category, status_code=409):
        super().__init__(category)
        self.category, self.status_code = category, status_code


def stamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value else None


def _web_history_content(sid, upload_dir, evidence, corrections=None):
    """Only read images referenced by the selected, non-deleted local history.

    Reserve a separate four-image budget for history. Never split one question's
    gallery, substitute older images, or treat an unreadable turn as empty.
    """
    from .codex_canary_ingress import CodexCanaryIngressError
    from .codex_generation_images import MAX_IMAGES, load_history_images
    remaining = MAX_IMAGES

    def render(row, text):
        nonlocal remaining
        if row["direction"] != "in" or row["kind"] != "user":
            return text
        meta = json.loads(row["meta"])
        if (meta.get("api_session") != sid or meta.get("web_deleted") is not None
                or meta.get("provider") == "codex"
                or not (meta.get("source") == "web_fork" or
                        (meta.get("source") == "relay" and meta.get("channel") == "web"))):
            return text
        if corrections:
            from .web_message_correction import with_note
            text = with_note(text, corrections.get(row["id"]))
        attachments = meta.get("attachments")
        if not isinstance(attachments, list) or not any(
                isinstance(item, dict) and item.get("kind") == "image" for item in attachments):
            return text
        if len(attachments) > remaining:
            remaining = 0
            evidence["omitted_groups"] += 1
            return (text + "\n[此条历史消息的图片超出上下文图片上限，未附上]").lstrip()
        remaining -= len(attachments)
        try:
            images = load_history_images(attachments, upload_dir)
        except CodexCanaryIngressError:
            evidence["omitted_groups"] += 1
            return (text + "\n[此条历史消息的图片无法读取，未附上]").lstrip()
        parts = [{"type": "text", "text": text}] if text else []
        return parts + [{"type": "image_url", "image_url": {"url": img["image_url"]}} for img in images]

    def counted(row, text):
        content = render(row, text)
        if content:
            evidence["history_messages"] += 1
            if isinstance(content, list):
                evidence["history_images"] += sum(part["type"] == "image_url" for part in content)
        return content

    return counted


def input_messages(legacy, sid, mid, text, *, evidence=None):
    """Build the Web request using the same scoped context window as text."""
    from .codex_generation_images import load_image_web_message, ImageMessageInput, MAX_IMAGE_BYTES
    upload_dir = Path(os.environ.get('RELAY_UPLOAD_DIR') or Path(__file__).parent / 'uploads')
    value = load_image_web_message(legacy.RELAY_DB, canonical_message_id=mid, api_session=sid,
        upload_dir=upload_dir, expected_text=text)
    evidence = evidence if evidence is not None else {}
    evidence.update(history_messages=0, history_images=0, omitted_groups=0)
    from .codex_canary_ingress import read_web_message
    from .web_history_budget import roll_history
    from .web_session_context import prompt_parts
    from .web_elsewhere import PERSONA
    _, meta = read_web_message(legacy.RELAY_DB, canonical_message_id=mid, api_session=sid)
    world = (meta.get("web_context_v1") or {}).get("world")
    from .web_message_correction import notes, with_note
    corrections = notes(legacy.RELAY_DB, sid, mid)
    history = _web_history_content(sid, upload_dir, evidence, corrections)
    if world and hasattr(legacy, "build_messages"):
        messages = legacy.build_messages(text, before_id=mid, session_id=sid, history_content=history)
    else:
        messages = legacy.build_ingest_messages(text, msg_id=mid, session_id=sid, history_content=history)
    if world:
        messages = [{"role": "system", "content": PERSONA}] + [
            item for item in messages if item["role"] in ("user", "assistant")]

    current = with_note(text, corrections.get(mid))
    if isinstance(value, ImageMessageInput):
        parts = [{'type':'text','text':current}] if current else []
        for image in value.images:
            fd = os.open(image.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != image.size:
                    raise ApiGenerationError('api_image_unavailable')
                data = handle.read(MAX_IMAGE_BYTES + 1)
            if len(data) != image.size or hashlib.sha256(data).hexdigest() != image.sha256:
                raise ApiGenerationError('api_image_unavailable')
            parts.append({'type':'image_url','image_url':{'url':f'data:{image.mime};base64,'+base64.b64encode(data).decode('ascii')}})
        messages[-1] = {'role':'user','content':parts}
    elif current != text:
        messages[-1] = {'role':'user','content':current}
    fixed, tail = prompt_parts(meta, legacy.RELAY_DB)
    # Questions about voice delivery are text-only, but still need the app
    # capability to answer accurately. Leave frozen prompts and history intact.
    from . import web_voice_reply as voice
    if not world and isinstance(text, str) and voice.TOPIC.search(text):
        mode = voice.delivery_mode(legacy.RELAY_DB, sid, mid)
        if mode in ("text", "off"):
            tail = (tail + "\n" + voice.delivery_guide(mode)).strip()
    if fixed:
        # Only new Web snapshots opt into the compact layout. History is
        # already filtered by session, deletion, before_id and history_n.
        count = roll_history(messages, evidence["history_messages"], text)
        if count:
            evidence["history_excerpted"] = count
        if messages and messages[0]["role"] == "system":
            # Keep the first turn's boundary identical when history arrives.
            messages.insert(1, {"role": "user", "content": fixed})
            evidence["fixed_block"] = True
        else:
            tail = fixed + "\n" + tail
    if not world:
        from .wake_recall import recall
        recap = recall(legacy.RELAY_DB, sid, "api", mid=mid, recent=messages)
        if recap:
            tail = (tail + "\n" + recap).strip()
    if tail:
        messages.insert(len(messages) - 1, {"role": "user", "content": tail})
    if world:
        return messages
    from . import web_stickers
    call = bool((meta.get("web_context_v1") or {}).get("web_call"))
    return web_stickers.api_messages(legacy.RELAY_DB, messages, voice=call or voice.HINT in tail)


class Store:
    def __init__(self, path):
        self.path = str(path)

    @contextmanager
    def db(self):
        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def initialize(self):
        with self.db() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS api_web_generations (
                message_id INTEGER PRIMARY KEY, session_id TEXT NOT NULL,
                status TEXT NOT NULL, created_at REAL NOT NULL, started_at REAL,
                ended_at REAL, model TEXT, error TEXT, upstream_unknown INTEGER NOT NULL DEFAULT 0,
                reply_id INTEGER, notified INTEGER NOT NULL DEFAULT 0)""")
            conn.execute("CREATE INDEX IF NOT EXISTS api_web_generation_session ON api_web_generations(session_id,message_id)")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS api_web_generation_active ON api_web_generations(session_id) WHERE status IN ('queued','running','stopping')")
            conn.execute("CREATE TABLE IF NOT EXISTS api_web_closed_sessions (session_id TEXT PRIMARY KEY)")
            conn.execute("""CREATE TABLE IF NOT EXISTS api_web_steer_receipts (
                message_id INTEGER NOT NULL, request_id TEXT NOT NULL, revision INTEGER NOT NULL,
                text_sha256 TEXT NOT NULL, PRIMARY KEY(message_id, request_id))""")

    def accept_steer(self, sid, mid, request_id, text, revision, *, ready, check_only):
        try:
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if str(uuid.UUID(request_id)) != request_id or not text.strip() or len(text) > 800 or "\0" in text:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ApiGenerationError("generation_request_invalid", 400) from None
        with self.db() as conn:
            job = conn.execute("SELECT status FROM api_web_generations WHERE session_id=? AND message_id=?", (sid, mid)).fetchone()
            if not job:
                raise ApiGenerationError("generation_not_found", 404)
            previous = conn.execute("""SELECT revision,text_sha256 FROM api_web_steer_receipts
                                    WHERE message_id=? AND request_id=?""", (mid, request_id)).fetchone()
            if previous:
                if previous["revision"] != revision or previous["text_sha256"] != digest:
                    raise ApiGenerationError("generation_steer_conflict")
                return False
            if check_only:
                raise ApiGenerationError("generation_steer_not_received", 404)
            if not ready or job["status"] != "running":
                raise ApiGenerationError("generation_not_steerable")
            current = conn.execute("SELECT count(*) FROM api_web_steer_receipts WHERE message_id=?", (mid,)).fetchone()[0]
            if current != revision:
                raise ApiGenerationError("generation_not_steerable")
            conn.execute("INSERT INTO api_web_steer_receipts VALUES (?,?,?,?)", (mid, request_id, revision, digest))
            conn.execute("UPDATE api_web_generations SET upstream_unknown=1 WHERE message_id=?", (mid,))
            return True

    def recover(self):
        with self.db() as conn:
            conn.execute("""UPDATE api_web_generations SET status='failed', ended_at=?,
                error='api_process_restarted', upstream_unknown=(started_at IS NOT NULL)
                WHERE status IN ('queued','running','stopping')""", (time.time(),))

    def accept(self, session_id, text, meta):
        """Reserve both canonical input and job in one transaction, before dispatch."""
        with self.db() as conn:
            from . import chat_choices
            if not chat_choices.accepts(conn, session_id, text, meta.get("attachments") or meta.get("_gt_ticket") or meta.get("_call")):
                raise ApiGenerationError("emoji_only", 409)
            self._expire_queue(conn, session_id)
            if conn.execute("SELECT 1 FROM api_web_closed_sessions WHERE session_id=?", (session_id,)).fetchone():
                raise ApiGenerationError("generation_not_found", 404)
            if conn.execute("SELECT 1 FROM api_web_generations WHERE session_id=? AND status IN ('queued','running','stopping')", (session_id,)).fetchone():
                raise ApiGenerationError("generation_busy")
            if conn.execute("SELECT count(*) FROM api_web_generations WHERE status IN ('queued','running','stopping')").fetchone()[0] >= 32:
                raise ApiGenerationError("generation_unavailable", 503)
            now = time.time()
            from .web_model_routing import attach
            ticket = meta.pop("_gt_ticket", None)
            song = meta.pop("_song_gift", None)
            pickup = meta.pop("_night_pickup", None)
            chat_choices.rhythm.cancel(conn, session_id)
            meta = attach(conn, session_id, text, meta, "api")
            cur = conn.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,'in','user',?,?)", (stamp(now), text, json.dumps(meta, ensure_ascii=False)))
            mid = cur.lastrowid
            if song is not None:
                from . import web_records
                web_records.accept(conn, self.path, session_id, mid, song)
            if pickup is not None:
                from . import web_overnight
                web_overnight.accept(conn, session_id, mid, pickup)
            if ticket is not None:
                from . import web_handoff
                try:
                    web_handoff.claim(conn, session_id, mid, "api", ticket)
                except web_handoff.Error as exc:
                    raise ApiGenerationError("handoff_changed") from exc
            meta = {**meta, "api_generation_id": f"api-gen-{mid}"}
            conn.execute("UPDATE messages SET meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), mid))
            conn.execute("INSERT INTO api_web_generations(message_id,session_id,status,created_at) VALUES (?,?,'queued',?)", (mid, session_id, now))
            return {"id": mid, "ts": stamp(now), "direction": "in", "kind": "user", "text": text, "meta": meta}

    def _expire_queue(self, conn, session_id):
        # A delayed/failed internal dispatch must never leave the composer stuck.
        # Expired jobs cannot later be claimed; no inference is repeated.
        conn.execute("""UPDATE api_web_generations SET status='failed',ended_at=?,error='api_dispatch_not_started'
            WHERE session_id=? AND status='queued' AND created_at<?""", (time.time(), session_id, time.time() - 45))

    def get(self, session_id, mid=None):
        with self.db() as conn:
            self._expire_queue(conn, session_id)
            query = "SELECT * FROM api_web_generations WHERE session_id=?"
            params = [session_id]
            if mid is not None:
                query += " AND message_id=?"; params.append(mid)
            row = conn.execute(query + " ORDER BY message_id DESC LIMIT 1", params).fetchone()
            return dict(row) if row else None

    def claim(self, sid, mid, expected_text):
        with self.db() as conn:
            self._expire_queue(conn, sid)
            row = conn.execute("SELECT * FROM api_web_generations WHERE session_id=? AND message_id=?", (sid, mid)).fetchone()
            if row is None:
                raise ApiGenerationError("generation_not_found", 404)
            source = conn.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
            meta = json.loads(source["meta"]) if source else {}
            if meta.get("web_deleted") is not None:
                raise ApiGenerationError("generation_not_found", 404)
            if not source or source["direction"] != "in" or source["kind"] != "user" or source["text"] != expected_text or any(meta.get(k) != v for k, v in {"api_session": sid, "channel": "web", "source": "relay"}.items()):
                raise ApiGenerationError("generation_request_invalid", 400)
            changed = conn.execute("UPDATE api_web_generations SET status='running',started_at=? WHERE message_id=? AND status='queued'", (time.time(), mid)).rowcount
            return bool(changed)

    def route(self, mid, model):
        with self.db() as conn:
            conn.execute("UPDATE api_web_generations SET model=? WHERE message_id=? AND status='running'", (str(model or '')[:160], mid))

    def stop(self, sid, mid):
        with self.db() as conn:
            row = conn.execute("SELECT * FROM api_web_generations WHERE session_id=? AND message_id=?", (sid, mid)).fetchone()
            if row is None:
                raise ApiGenerationError("generation_not_found", 404)
            if row["status"] == "queued":
                conn.execute("UPDATE api_web_generations SET status='interrupted',ended_at=? WHERE message_id=?", (time.time(), mid))
                return False
            if row["status"] == "running":
                conn.execute("UPDATE api_web_generations SET status='stopping',upstream_unknown=1 WHERE message_id=?", (mid,))
                return True
            return False

    def finish(self, sid, mid, *, status, text='', api=None, error=None, unknown=False, evidence=None, diary=None, turn=None):
        from . import pencil_case
        if status not in TERMINAL or not isinstance(text, str) or len(text) > MAX_TEXT:
            raise ApiGenerationError("generation_response_invalid", 502)
        with pencil_case.delivery() as attach_drawing, self.db() as conn:
            row = conn.execute("SELECT * FROM api_web_generations WHERE session_id=? AND message_id=?", (sid, mid)).fetchone()
            if not row or row["status"] in TERMINAL:
                return
            now = time.time(); reply_id = None
            if text.strip():
                # Still require the canonical source; a deletion cannot resurrect content.
                source = conn.execute("SELECT kind,meta FROM messages WHERE id=? AND json_extract(meta,'$.web_deleted') IS NULL", (mid,)).fetchone()
                if not source or source["kind"] != "user" or json.loads(source["meta"]).get("api_session") != sid:
                    raise ApiGenerationError("generation_not_found", 404)
                meta = {"channel": "web", "source": "api_generation", "provider": "api",
                        "api_session": sid, "reply_to": str(mid), "generation_id": f"api-gen-{mid}",
                        "stream_id": f"api-gen-{mid}", "finish_reason": status,
                        "api": api or {"model": row["model"], "usage": {}},
                        "generation": {"started_at": stamp(row["started_at"]), "ended_at": stamp(now),
                                       "elapsed_ms": round(max(0, now - (row["started_at"] or now)) * 1000)}}
                from .web_public_process import snapshot
                from .web_model_routing import receipt
                source_meta = json.loads(source["meta"])
                from . import web_stickers
                from . import chat_choices
                quiet = chat_choices.state(conn, sid)["muted"]
                if quiet and not chat_choices.expressive(text):
                    text = "🤐"
                text = web_stickers.finalize(self.path, text, source_meta, meta)
                if not quiet:
                    text = chat_choices.rhythm.format_reply(conn, sid, source_meta, meta, text)
                    from .web_voice_reply import mark
                    mark(conn, source_meta, meta, text)
                    if diary and getattr(diary, "quote_id", None):
                        from .web_message_quote import attach_reply
                        attach_reply(conn, meta, diary.quote_id)
                route_receipt = receipt(source_meta)
                if route_receipt:
                    meta["model_route"] = route_receipt
                facts = snapshot(conn, "api", sid, mid, source_meta, details=evidence,
                                 final=True, completed=status == "completed" and not unknown)
                if facts:
                    meta["public_process"] = facts
                    if unknown:
                        facts["upstream_unknown"] = True
                attach_drawing(conn, meta, quiet or row["status"] != "running")
                if status == "completed" and not unknown:
                    from . import api_stations, usage_ledger, cache_monitor
                    conn.execute("SAVEPOINT reply_meter")
                    try:
                        api_stations.tally(conn, meta["api"])
                        cache_monitor.record(conn, meta["api"], turn, sid)
                    except (sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError, usage_ledger.LedgerError):
                        # Statistics must never discard an already generated reply.
                        conn.execute("ROLLBACK TO reply_meter")
                    conn.execute("RELEASE reply_meter")
                reply_id = conn.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,'out','reply',?,?)", (stamp(now), text, json.dumps(meta, ensure_ascii=False))).lastrowid
                from .inline_cards import publish
                publish(conn, reply_id, meta, quiet)
                from .thought_store import seal
                seal(conn, reply_id, meta)
            else:
                pencil_case.discard(conn, sid, mid, f"api-gen-{mid}")
            conn.execute("UPDATE api_web_generations SET status=?,ended_at=?,reply_id=?,error=?,upstream_unknown=max(upstream_unknown,?) WHERE message_id=?", (status, now, reply_id, error, int(unknown), mid))

            if diary and reply_id and row["status"] == "running" and status == "completed":
                return diary.commit(reply_id, conn)

    def notification(self, sid, mid):
        with self.db() as conn:
            job = conn.execute("SELECT * FROM api_web_generations WHERE session_id=? AND message_id=?", (sid, mid)).fetchone()
            row = conn.execute("SELECT * FROM messages WHERE id=?", (job["reply_id"],)).fetchone() if job else None
            if not row:
                raise ApiGenerationError("generation_not_found", 404)
            conn.execute("UPDATE api_web_generations SET notified=1 WHERE message_id=?", (mid,))
            msg = dict(row); msg["meta"] = json.loads(msg["meta"])
            from .web_public_process import trace_outcomes
            trace_outcomes(conn, sid, [msg])
            return {"message": msg, "duplicate": bool(job["notified"])}


def assert_idle(conn, session_id, *, deleting=False):
    """Use the caller's transaction: deleting chat also deletes its run metadata."""
    has_api = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='api_web_generations'").fetchone())
    if has_api and conn.execute("SELECT 1 FROM api_web_generations WHERE session_id=? AND status IN ('queued','running','stopping')", (session_id,)).fetchone():
        raise ApiGenerationError("generation_busy")
    if deleting:
        if has_api:
            conn.execute("INSERT OR IGNORE INTO api_web_closed_sessions VALUES (?)", (session_id,))
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='api_web_steer_receipts'").fetchone():
                conn.execute("""DELETE FROM api_web_steer_receipts WHERE message_id IN
                             (SELECT message_id FROM api_web_generations WHERE session_id=?)""", (session_id,))
            conn.execute("DELETE FROM api_web_generations WHERE session_id=?", (session_id,))
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='desk_access'").fetchone():
            conn.execute("DELETE FROM desk_access WHERE session_id=?", (session_id,))
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='desk_reviews'").fetchone():
                conn.execute("UPDATE desk_jobs SET state='cancelled',draft=NULL WHERE ticket IN "
                             "(SELECT ticket FROM desk_reviews WHERE reviewer=?) AND "
                             "state IN ('queued','checking','running','saving','paused','pausing')", (session_id,))
                conn.execute("DELETE FROM desk_reviews WHERE reviewer=? OR ticket IN "
                             "(SELECT ticket FROM desk_jobs WHERE sid=?)", (session_id, session_id))
            conn.execute("UPDATE desk_jobs SET state='cancelled',draft=NULL WHERE sid=? AND "
                         "state IN ('queued','checking','running','saving','paused','pausing')", (session_id,))
        for table in ('web_mcp_actions', 'web_mcp_codex_actions', 'web_mcp_chat_settings'):
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                conn.execute(f"DELETE FROM {table} WHERE session_id=?", (session_id,))


@dataclass
class Correction:
    route: dict | None = None
    directions: list[str] = field(default_factory=list)
    pending: bool = False

    def eligible(self, task):
        return self.route is not None and task is not None and not task.done() and not self.pending and sum(map(len, self.directions)) + 800 <= MAX_TEXT

    def input(self, messages):
        instruction = "Answer the original request, applying these corrections in order:\n" + "\n".join(self.directions)
        return [*messages, {"role": "user", "content": instruction}]


def generation_mid(generation_id):
    try:
        mid = int(generation_id.removeprefix("api-gen-"))
    except (ValueError, AttributeError):
        raise ApiGenerationError("generation_request_invalid", 400) from None
    if not 0 < mid < 2**53 or generation_id != f"api-gen-{mid}":
        raise ApiGenerationError("generation_request_invalid", 400)
    return mid


class ApiWebRuntime:
    def __init__(self, legacy, *, usage_collector=None):
        self.legacy, self.store = legacy, Store(legacy.RELAY_DB)
        self.usage_collector = usage_collector
        self.tasks, self.providers, self.progress, self.corrections = {}, {}, {}, {}
        self.epoch = uuid.uuid4().hex
        self.closing = False

    def start(self):
        self.store.initialize(); self.store.recover()
        from .web_mcp_chat import Store as McpStore
        McpStore(self.legacy.RELAY_DB).recover()

    async def close(self):
        self.closing = True
        for task in list(self.providers.values()): task.cancel()
        if self.tasks: await asyncio.gather(*self.tasks.values(), return_exceptions=True)

    def status(self, sid, mid=None):
        job = self.store.get(sid, mid)
        generation = snapshot = None
        if job:
            mid = job["message_id"]
            terminal = job["status"] in TERMINAL
            generation = {"id": f"api-gen-{mid}", "provider": "api", "canonical_message_id": mid,
                          "status": job["status"], "terminal": terminal,
                          "can_stop": job["status"] == "queued" or job["status"] == "running" and mid in self.providers,
                          "assistant_message_id": job["reply_id"], "model": job["model"],
                          "created_at": stamp(job["created_at"]), "started_at": stamp(job["started_at"]),
                          "ended_at": stamp(job["ended_at"]), "error": job["error"],
                          "cancel_scope": "local_request", "upstream_result_unknown": bool(job["upstream_unknown"])}
            correction = self.corrections.get(mid)
            if job["status"] == "running" and correction:
                generation["can_steer"] = correction.eligible(self.providers.get(mid))
                generation["steer_revision"] = len(correction.directions)
            if job["started_at"]:
                generation["elapsed_ms"] = round(max(0, (job["ended_at"] or time.time()) - job["started_at"]) * 1000)
            if not terminal: snapshot = self.progress.get(mid)
        return {"ok": True, "contract_version": 1, "provider": "api", "api_session": sid, "generation": generation, "snapshot": snapshot}

    async def steer(self, sid, generation_id, request_id, text, *, revision=None, check_only=False):
        if type(revision) is not int or revision < 0:
            raise ApiGenerationError("generation_request_invalid", 400)
        mid = generation_mid(generation_id)
        correction = self.corrections.get(mid)
        task = self.providers.get(mid)
        ready = bool(not self.closing and correction and correction.eligible(task))
        if self.store.accept_steer(sid, mid, request_id, text, revision, ready=ready, check_only=check_only):
            correction.directions.append(text)
            correction.pending = True
            task.cancel()
        return {"ok": True, "api_session": sid, "generation_id": generation_id, "request_id": request_id,
                "state": "acknowledged", "revision": revision}

    async def stop(self, sid, generation_id):
        mid = generation_mid(generation_id)
        changed = self.store.stop(sid, mid)
        if changed:
            task = self.providers.get(mid)
            if task is not None: task.cancel()
            elif mid not in self.tasks: self.store.finish(sid, mid, status="failed", error="api_request_unavailable", unknown=True)
        return self.status(sid, mid)

    async def ingest(self, body):
        sid = str(body.get("session_id") or body.get("api_session") or '')
        mid = body.get("id")
        if isinstance(mid, bool) or not isinstance(mid, int) or mid <= 0:
            raise ApiGenerationError("generation_request_invalid", 400)
        text = str(body.get("text") or body.get("message") or '').strip()
        if self.closing: raise ApiGenerationError("generation_unavailable", 503)
        if self.store.claim(sid, mid, text):
            task = asyncio.create_task(self._run(sid, mid, text))
            self.tasks[mid] = task
            def settled(done):
                self.tasks.pop(mid, None)
                if not done.cancelled(): done.exception()
            task.add_done_callback(settled)
        return {"ok": True, "queued": True, "provider": "api", "generation_provider": "api",
                "generation_id": f"api-gen-{mid}", "api_session": sid, "canonical_message_id": mid, "status": "queued"}

    async def _run(self, sid, mid, text):
        gid = f"api-gen-{mid}"
        from .trace_inline import Inline, public_reply, split
        from .private_inline import Joint, project, prepare
        inline = diary = None
        receipt_route = outcome = None
        raw_stream = ''
        partial = ''
        correction = self.corrections[mid] = Correction()

        async def publish(chunk):
            previous = self.progress.get(mid)
            self.progress[mid] = {"type": "reply_snapshot", "provider": "api", "api_session": sid,
                "generation_id": gid, "stream_id": gid, "canonical_message_id": mid, "epoch": self.epoch,
                "revision": (previous["revision"] if previous else 0) + 1, "text": partial,
                "ts": previous["ts"] if previous else stamp(time.time())}
            await self.legacy.relay_out({**self.progress[mid], "type": "reply_delta", "snapshot": True, "delta": chunk})

        async def sink(chunk):
            nonlocal partial, raw_stream
            raw_stream = (raw_stream + chunk)[:MAX_TEXT]
            safe = diary.public(project(raw_stream, live=True)[0], live=True) if diary else raw_stream
            visible = split(safe, live=True)[0] if inline else public_reply(safe, live=True)
            if not partial and not visible.strip():
                return
            if not visible.startswith(partial) or len(visible) == len(partial):
                return
            chunk = visible[len(partial):]
            partial = visible
            await publish(chunk)

        def on_tool_route(route):
            nonlocal receipt_route
            receipt_route = dict(route)
            correction.route = None
            self.store.route(mid, route.get("model"))

        def on_plain_route(route):
            nonlocal receipt_route
            receipt_route = dict(route)
            correction.route = dict(route)
            self.store.route(mid, route.get("model"))

        try:
            # Stop can arrive after admission but before the worker has started.
            job = self.store.get(sid, mid)
            if not job or job["status"] != "running" or self.closing:
                self.store.finish(sid, mid, status="interrupted" if not self.closing else "failed", error="api_process_restarted" if self.closing else None)
                return
            from .web_model_routing import api_route, RoutingError
            try:
                from . import api_stations
                selected = api_stations.default_pricing(self.legacy, api_route(self.legacy, sid, mid))
            except RoutingError:
                self.store.finish(sid, mid, status="failed", error="api_route_changed")
                return
            options = {"selected_route": selected} if selected else {}
            evidence = {}
            messages = input_messages(self.legacy, sid, mid, text, evidence=evidence)
            evidence["assembled"] = True
            evidence["continuity"] = (getattr(self.legacy, "TRANSIENT_CONTINUITY_ENABLED", False) and
                                      any(m.get("role") == "developer" for m in messages))
            from .api_mcp_model import generate
            from .usage_ledger_capture import capture_scope, reply_accounting
            from . import cache_monitor
            turn = cache_monitor.Turn(evidence)
            receipts = []

            async def writer(instruction, material, limit):
                with capture_scope(self.usage_collector, sid, f"trace-{mid}"):
                    return await self.legacy.run_model(
                        [{"role": "system", "content": instruction}, {"role": "user", "content": material}],
                        session_id=sid, allow_fallback=False, max_tokens=limit * 2 + 250, rewrite=True, **options)

            async def score(instruction, material, limit):
                # Same authorized route. No fallback, no tools, separately metered.
                with capture_scope(self.usage_collector, sid, f"mood-{mid}"):
                    return await self.legacy.run_model(
                        [{"role":"system","content":instruction},{"role":"user","content":material}],
                        session_id=sid,allow_fallback=False,max_tokens=256,rewrite=True, **options)

            async def prepare_turn():
                persona = getattr(self.legacy, "PERSONA", "")
                return await prepare(self.legacy.RELAY_DB, sid, mid, "api", persona, writer, score)

            self.providers[mid] = asyncio.create_task(prepare_turn())
            try:
                hint = await self.providers[mid]
                if isinstance(hint, Joint):
                    diary = hint
            except asyncio.CancelledError:
                self.store.finish(sid, mid, status="failed" if self.closing else "interrupted")
                return
            if self.closing or self.store.get(sid, mid)["status"] != "running":
                self.store.finish(sid, mid, status="failed" if self.closing else "interrupted")
                return
            if isinstance(hint, (Inline, Joint)):
                inline = hint
                hint = inline.instruction
            if hint:
                messages.insert(len(messages) - 1, {"role": "user", "content": hint})
            while True:
                with capture_scope(self.usage_collector, sid, gid, receipts=receipts), cache_monitor.capture(turn):
                    from .web_handoff import api_input
                    current_messages = await asyncio.to_thread(api_input, self.legacy.RELAY_DB, sid, mid, messages)
                    if correction.directions:
                        provider = self.legacy.run_model(correction.input(current_messages), stream_id=gid,
                            session_id=sid, emit_stream=True, progress_sink=sink, allow_fallback=False,
                            selected_route=correction.route)
                    elif diary and diary.story:
                        provider = self.legacy.run_model(current_messages, stream_id=gid, session_id=sid,
                            emit_stream=True, progress_sink=sink, on_route=on_plain_route,
                            **({"allow_fallback": False, **options} if selected else {}))
                    else:
                        provider = generate(self.legacy, sid, mid, current_messages, sink,
                            on_tool_route, on_plain_route=on_plain_route, **options,
                            **({"inline": inline} if inline else {}))
                    task = asyncio.create_task(provider)
                self.providers[mid] = task
                try:
                    out = await task
                except asyncio.CancelledError:
                    if correction.pending and not self.closing and self.store.get(sid, mid)["status"] == "running":
                        partial = raw_stream = ""
                        await publish("")
                        if not self.closing and self.store.get(sid, mid)["status"] == "running":
                            correction.pending = False
                            continue
                    self.store.finish(sid, mid, status="failed" if self.closing else "interrupted", text=partial,
                                      evidence={**evidence, "corrections": len(correction.directions)},
                                      error="api_process_restarted" if self.closing else None, unknown=True)
                else:
                    success = out.get("outcome") == "success"
                    api = {"runtime": "api_loop", "model": out.get("model"), "usage": out.get("usage") or {},
                           "fallback_from": out.get("tried") or [], "session": sid,
                           "usage_complete": not correction.directions and out.get("usage_complete", True)}
                    if receipts:
                        api.update(await asyncio.to_thread(reply_accounting, self.usage_collector, sid, gid, receipts))
                    if out.get("cache_complete") is False:
                        api["cache_complete"] = False
                    api_stations.annotate(api, selected, receipts, turn)
                    answer = (out.get("text") or '') if success else partial
                    if success:
                        answer = await asyncio.to_thread(inline.finish, answer) if inline else public_reply(answer)
                        if not answer.strip():
                            success = False
                            answer = partial
                    if not success:
                        api.pop("reply_cost", None)
                    outcome = self.store.finish(sid, mid, status="completed" if success else "failed",
                        text=answer, api=api, diary=diary, turn=turn,
                        evidence={**evidence, "corrections": len(correction.directions)},
                        error=None if success else (out.get("error") if out.get("error") in {"api_mcp_incomplete", "api_mcp_unavailable"} else "api_provider_incomplete"),
                        unknown=out.get("outcome") == "dispatch_uncertain")
                break
            job = self.store.get(sid, mid)
            if job and job["reply_id"]:
                # Persistence is authoritative. Failed/lost fan-out is repaired by history GET, never inference.
                notify = self.legacy.relay_out({"type": "reply", "source": "api_generation", "provider": "api", "channel": "web", "api_session": sid, "generation_id": gid})
                if outcome and receipt_route and not self.closing:
                    from .web_private_room import deliver_receipt

                    async def confirm(instruction, notice):
                        # Follow the route that actually produced the answer, even
                        # after fallback or a tool round. No history or MCP tools.
                        with capture_scope(self.usage_collector, sid, f"ack-{mid}"):
                            return await self.legacy.run_model(
                                [{"role": "system", "content": instruction}, {"role": "user", "content": notice}],
                                session_id=sid, selected_route=receipt_route, allow_fallback=False,
                                emit_stream=False, max_tokens=128, rewrite=True)

                    await asyncio.gather(notify, deliver_receipt(diary.plan, outcome, confirm), return_exceptions=True)
                else:
                    await notify
        except Exception:
            self.store.finish(sid, mid, status="failed", error="api_generation_unavailable", unknown=True)
        finally:
            if diary:
                from .web_private_room import discard
                await asyncio.to_thread(discard, diary.plan)
            from .web_mcp_chat import Store as McpStore
            McpStore(self.legacy.RELAY_DB).end(sid, mid)
            self.providers.pop(mid, None); self.progress.pop(mid, None); self.corrections.pop(mid, None)
