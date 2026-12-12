"""Canonical SQL state for API Web admission, claim and completion."""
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

from . import api_web_generation_admission as admission
from .api_provider_dispatch_attempts import ProviderAttemptStore, provider_attempt_scope
from .session_lifecycle_codec import strictly_load

TERMINAL = {"completed", "interrupted", "failed"}
MAX_TEXT = 64000
QUEUE_TTL_SECONDS = 45


class ApiGenerationError(RuntimeError):
    def __init__(self, category, status_code=409):
        super().__init__(category)
        self.category, self.status_code = category, status_code


def stamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value else None


def _web_history_content(sid, upload_dir, evidence):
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
    messages = legacy.build_ingest_messages(text, msg_id=mid, session_id=sid,
        history_content=_web_history_content(sid, upload_dir, evidence))
    if isinstance(value, ImageMessageInput):
        parts = [{'type':'text','text':text}] if text else []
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
    from .codex_canary_ingress import read_web_message
    from .web_session_context import prompt
    _, meta = read_web_message(legacy.RELAY_DB, canonical_message_id=mid, api_session=sid)
    background = prompt(meta)
    if background:
        messages.insert(len(messages) - 1, {"role": "user", "content": background})
    return messages


class Store:
    def __init__(self, path):
        self.path = str(Path(path).absolute())

    def _connection(self, *, mode="rw"):
        readonly = mode == "ro"
        conn = sqlite3.connect(Path(self.path).as_uri() + "?mode=" + mode, uri=True,
                               timeout=5, isolation_level=None)
        try:
            databases = [(name, path) for _, name, path in conn.execute("PRAGMA database_list")]
            if databases != [("main", str(Path(self.path).resolve(strict=True)))]:
                raise ApiGenerationError("generation_unavailable", 503)
            conn.row_factory = sqlite3.Row
            if readonly:
                conn.execute("PRAGMA query_only=ON")
            return conn
        except BaseException:
            conn.close()
            raise

    @contextmanager
    def db(self, *, mode="rw"):
        conn = self._connection(mode=mode)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def initialize(self):
        with self.db(mode="rwc") as conn:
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
                error='api_process_restarted', upstream_unknown=(status IN ('running','stopping'))
                WHERE status IN ('queued','running','stopping')""", (time.time(),))

    def accept(self, session_id, text, meta):
        """Reserve both canonical input and job in one transaction, before dispatch."""
        with self.db() as conn:
            return self._accept(conn, session_id, text, meta)

    def _accept(self, conn, session_id, text, meta):
        self._expire_queue(conn, session_id)
        if conn.execute("SELECT 1 FROM api_web_closed_sessions WHERE session_id=?", (session_id,)).fetchone():
            raise ApiGenerationError("generation_not_found", 404)
        if conn.execute("SELECT 1 FROM api_web_generations WHERE session_id=? AND status IN ('queued','running','stopping')", (session_id,)).fetchone():
            raise ApiGenerationError("generation_busy")
        if conn.execute("SELECT count(*) FROM api_web_generations WHERE status IN ('queued','running','stopping')").fetchone()[0] >= 32:
            raise ApiGenerationError("generation_unavailable", 503)
        now = time.time()
        cur = conn.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,'in','user',?,?)", (stamp(now), text, json.dumps(meta, ensure_ascii=False)))
        mid = cur.lastrowid
        meta = {**meta, "api_generation_id": f"api-gen-{mid}"}
        conn.execute("UPDATE messages SET meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), mid))
        conn.execute("INSERT INTO api_web_generations(message_id,session_id,status,created_at) VALUES (?,?,'queued',?)", (mid, session_id, now))
        return {"id": mid, "ts": stamp(now), "direction": "in", "kind": "user", "text": text, "meta": meta}

    def accept_idempotent(self, request, *, context_metadata):
        """Bind one Web send to its canonical message and queued job."""
        sha = request.sha
        with self.db() as conn:
            if not self._has_table(conn, admission.TABLE):
                conn.execute(admission.RECEIPT_SQL)
            receipt = conn.execute(
                "SELECT * FROM gm02aa_api_admission_receipts WHERE request_id=?", (request.request_id,),
            ).fetchone()
            if receipt is not None:
                return self._admission_replay(conn, receipt, request.session_id, sha)
            meta = {**context_metadata(), **request.metadata()}
            message = self._accept(conn, request.session_id, request.text, meta)
            mid = message["id"]
            job = conn.execute("SELECT created_at FROM api_web_generations WHERE message_id=?", (mid,)).fetchone()
            conn.execute("""INSERT INTO gm02aa_api_admission_receipts
                (request_id, request_sha, session_id, message_id, generation_id, created_at, version)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (request.request_id, sha, request.session_id, mid, f"api-gen-{mid}",
                 job["created_at"], admission.VERSION))
            return message

    @staticmethod
    def _admission_replay(conn, receipt, sid, sha):
        if (receipt["version"], receipt["session_id"], receipt["request_sha"]) != (admission.VERSION, sid, sha):
            raise ApiGenerationError("admission_conflict")
        mid = receipt["message_id"]
        gid = f"api-gen-{mid}"
        msg = conn.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        job = conn.execute("SELECT * FROM api_web_generations WHERE message_id=?", (mid,)).fetchone()
        if (msg is None or job is None or receipt["generation_id"] != gid
                or job["session_id"] != sid or job["created_at"] != receipt["created_at"]):
            raise ApiGenerationError("admission_conflict")
        try:
            message = dict(msg)
            raw_meta = message["meta"]
            if type(raw_meta) is not str or message["ts"] != stamp(job["created_at"]):
                raise ValueError()
            meta = strictly_load(raw_meta.encode("utf-8"), 2 * admission.MAX_BODY_BYTES)
            source = {**meta, "direction": message["direction"], "kind": message["kind"]}
            if (any(source.get(key) != value for key, value in admission.WEB_SOURCE.items())
                    or meta["api_session"] != sid or meta["api_generation_id"] != gid
                    or admission.request_sha(message["text"], meta) != sha):
                raise ValueError()
        except (KeyError, ValueError, TypeError, OverflowError, OSError, RecursionError):
            raise ApiGenerationError("admission_conflict") from None
        message["meta"] = meta
        return message

    def _expire_queue(self, conn, session_id):
        # Expired jobs cannot later be claimed.
        now = time.time()
        conn.execute("""UPDATE api_web_generations SET status='failed',ended_at=?,error='api_dispatch_not_started'
            WHERE session_id=? AND status='queued' AND created_at<?""", (now, session_id, now - QUEUE_TTL_SECONDS))

    @contextmanager
    def _read_db(self):
        if not Path(self.path).exists():
            yield None
            return
        conn = self._connection(mode="ro")
        try:
            conn.execute("BEGIN")
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _has_table(conn, name):
        return conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name=?",
                            (name,)).fetchone() is not None

    def read(self, session_id, mid=None):
        with self._read_db() as conn:
            if conn is None or not self._has_table(conn, "api_web_generations"):
                return None
            query = "SELECT * FROM api_web_generations WHERE session_id=?"
            params = [session_id]
            if mid is not None:
                query += " AND message_id=?"
                params.append(mid)
            row = conn.execute(query + " ORDER BY message_id DESC LIMIT 1", params).fetchone()
            return dict(row) if row else None

    # Existing internal callers also use the read-only lookup.
    get = read

    def has_admission(self, mid):
        with self._read_db() as conn:
            return (conn is not None and self._has_table(conn, admission.TABLE)
                    and conn.execute("SELECT 1 FROM gm02aa_api_admission_receipts WHERE message_id=?",
                                     (mid,)).fetchone() is not None)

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
            self._expire_queue(conn, sid)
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

    def finish(self, sid, mid, *, status, text='', api=None, error=None, unknown=False, evidence=None):
        if status not in TERMINAL or not isinstance(text, str) or len(text) > MAX_TEXT:
            raise ApiGenerationError("generation_response_invalid", 502)
        with self.db() as conn:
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
                facts = snapshot(conn, "api", sid, mid, json.loads(source["meta"]), details=evidence)
                if facts:
                    meta["public_process"] = facts
                    if unknown:
                        facts["upstream_unknown"] = True
                reply_id = conn.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,'out','reply',?,?)", (stamp(now), text, json.dumps(meta, ensure_ascii=False))).lastrowid
            conn.execute("UPDATE api_web_generations SET status=?,ended_at=?,reply_id=?,error=?,upstream_unknown=max(upstream_unknown,?) WHERE message_id=?", (status, now, reply_id, error, int(unknown), mid))

    def notification(self, sid, mid):
        with self.db() as conn:
            job = conn.execute("SELECT * FROM api_web_generations WHERE session_id=? AND message_id=?", (sid, mid)).fetchone()
            row = conn.execute("SELECT * FROM messages WHERE id=?", (job["reply_id"],)).fetchone() if job else None
            if not row:
                raise ApiGenerationError("generation_not_found", 404)
            if not job["notified"]:
                conn.execute("UPDATE api_web_generations SET notified=1 WHERE message_id=?", (mid,))
            msg = dict(row); msg["meta"] = json.loads(msg["meta"])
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
    def __init__(self, legacy, *, usage_collector=None, provider_attempts: ProviderAttemptStore | None = None):
        self.legacy, self.store = legacy, Store(legacy.RELAY_DB)
        self.usage_collector = usage_collector
        if provider_attempts is not None and provider_attempts.path != Path(self.store.path).resolve():
            raise ValueError("provider attempt store must use the canonical relay database")
        self.provider_attempts = provider_attempts
        self.tasks, self.providers, self.progress, self.corrections = {}, {}, {}, {}
        self.epoch = uuid.uuid4().hex
        self.closing = False

    def start(self):
        self.store.initialize()
        if self.provider_attempts is not None:
            self.provider_attempts.initialize()
            self.provider_attempts.terminalize_prior(self.epoch)
        self.store.recover()
        from .web_mcp_chat import Store as McpStore
        McpStore(self.legacy.RELAY_DB).recover()

    async def close(self):
        self.closing = True
        for task in list(self.providers.values()): task.cancel()
        if self.tasks: await asyncio.gather(*self.tasks.values(), return_exceptions=True)

    def status(self, sid, mid=None):
        job = self.store.read(sid, mid)
        generation = snapshot = None
        if job:
            expiry = job["created_at"] + QUEUE_TTL_SECONDS
            if job["status"] == "queued" and expiry < time.time():
                job.update(status="failed", error="api_dispatch_not_started", ended_at=expiry)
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
            nonlocal partial
            partial = (partial + chunk)[:MAX_TEXT]
            await publish(chunk)

        def on_plain_route(route):
            correction.route = dict(route)
            self.store.route(mid, route.get("model"))

        try:
            # Stop can arrive after admission but before the worker has started.
            job = self.store.get(sid, mid)
            if not job or job["status"] != "running" or self.closing:
                self.store.finish(sid, mid, status="interrupted" if not self.closing else "failed", error="api_process_restarted" if self.closing else None)
                return
            evidence = {}
            messages = input_messages(self.legacy, sid, mid, text, evidence=evidence)
            from .api_mcp_model import generate
            from .usage_ledger_capture import capture_scope
            while True:
                with (capture_scope(self.usage_collector, sid, gid),
                      provider_attempt_scope(self.provider_attempts, sid, mid, self.epoch)):
                    if correction.directions:
                        provider = self.legacy.run_model(correction.input(messages), stream_id=gid,
                            session_id=sid, emit_stream=True, progress_sink=sink, allow_fallback=False,
                            selected_route=correction.route)
                    else:
                        provider = generate(self.legacy, sid, mid, messages, sink,
                            lambda route: self.store.route(mid, route.get("model")), on_plain_route=on_plain_route)
                    task = asyncio.create_task(provider)
                self.providers[mid] = task
                try:
                    out = await task
                except asyncio.CancelledError:
                    if correction.pending and not self.closing and self.store.get(sid, mid)["status"] == "running":
                        partial = ""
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
                    self.store.finish(sid, mid, status="completed" if success else "failed",
                        text=(out.get("text") or '') if success else partial, api=api,
                        evidence={**evidence, "corrections": len(correction.directions)},
                        error=None if success else (out.get("error") if out.get("error") in {"api_mcp_incomplete", "api_mcp_unavailable"} else
                            "api_generation_unavailable" if out.get("error") == "api_provider_attempt_unavailable" else "api_provider_incomplete"),
                        unknown=out.get("outcome") == "dispatch_uncertain")
                break
            job = self.store.get(sid, mid)
            if job and job["reply_id"]:
                # Persistence is authoritative. Failed/lost fan-out is repaired by history GET, never inference.
                await self.legacy.relay_out({"type": "reply", "source": "api_generation", "provider": "api", "channel": "web", "api_session": sid, "generation_id": gid})
        except Exception:
            self.store.finish(sid, mid, status="failed", error="api_generation_unavailable", unknown=True)
        finally:
            from .web_mcp_chat import Store as McpStore
            McpStore(self.legacy.RELAY_DB).end(sid, mid)
            self.providers.pop(mid, None); self.progress.pop(mid, None); self.corrections.pop(mid, None)

