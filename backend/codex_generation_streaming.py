"""P3 streaming and exact-turn interruption over the existing durable worker."""
from __future__ import annotations

import asyncio
import time
import hashlib
import uuid
from collections import OrderedDict
from contextlib import closing

from pathlib import Path

from . import codex_generation_store as store
from .codex_canary_ingress import CodexCanaryIngressError
from .codex_generation_images import load_image_web_message
from .codex_generation_protocol import CodexGenerationError
from .codex_generation_progress import PROGRESS_NOTIFICATIONS, ReplyProgress, safe_id
from .codex_generation_subscription_reliability import ResubscribingCodexGenerationRuntime


class GenerationControlError(RuntimeError):
    def __init__(self, category, status_code=409):
        super().__init__(category)
        self.category = category
        self.status_code = status_code


def find_job(path, api_session, generation_id=None):
    if not safe_id(api_session) or (generation_id is not None and not safe_id(generation_id)):
        raise GenerationControlError("generation_request_invalid", 400)
    with closing(store.connect(path)) as conn:
        row = conn.execute(
            "SELECT * FROM codex_generation_jobs WHERE api_session=?"
            + (" AND generation_id=?" if generation_id else "")
            + " ORDER BY id DESC LIMIT 1",
            (api_session, generation_id) if generation_id else (api_session,),
        ).fetchone()
    if row is None and generation_id:
        raise GenerationControlError("generation_not_found", 404)
    return dict(row) if row else None


class GenerationControls:
    def __init__(self, path, protocol, progress):
        self.path, self.protocol, self.progress = path, protocol, progress
        self.stops = OrderedDict()
        self.stop_ack = {}
        self.prepare_worker = None

    def _before_dispatch(self, job):
        return not job.get("turn_id") and (
            job["status"] == "queued" or
            (job["status"] == "processing" and self.prepare_worker is not None)
        )

    def _retryable(self, job):
        # A GET may enable a fresh manual interrupt, never send one. An
        # outstanding RPC, a different binding or a terminal job cannot qualify.
        previous = self.stop_ack.get(job["generation_id"])
        return bool(previous and previous[:2] == (job["thread_id"], job["turn_id"])
                    and time.monotonic() - previous[2] >= 15)

    def status(self, api_session, generation_id=None):
        job = find_job(self.path, api_session, generation_id)
        if job is None:
            return {"ok": True, "contract_version": 1, "api_session": api_session, "generation": None}
        status = job["status"]
        terminal = status in {"completed", "failed"}
        if terminal:
            self.stops.pop(job["generation_id"], None)
            self.stop_ack.pop(job["generation_id"], None)
            status = "interrupted" if job.get("error_category") == "codex_turn_interrupted" else status
        elif status in {"in_progress", "dispatch_uncertain"}:
            status = self.stops.get(job["generation_id"], "running" if status == "in_progress" else status)
            if status == "stopping" and self._retryable(job):
                status = "stop_uncertain"
        elif status in {"processing", "thread_dispatching", "turn_dispatching"}:
            status = "starting"
        generation = {
            "id": job["generation_id"], "status": status, "terminal": terminal,
            "canonical_message_id": job["canonical_message_id"],
            "assistant_message_id": job.get("assistant_message_id"),
            "can_stop": not terminal and (job["generation_id"] not in self.stops or self._retryable(job))
                and (self._before_dispatch(job) or (job["status"] in {"in_progress", "dispatch_uncertain"}
                     and bool(job.get("thread_id") and job.get("turn_id")))),
            "updated_at": job["updated_at"],
        }
        from .web_public_process import timing
        session = store.get_session(self.path, api_session)
        model = (session or {}).get("model")
        if getattr(self, "relay_db", None):
            from .web_model_routing import job_choice
            try:
                override = job_choice(self.relay_db, api_session, job["canonical_message_id"])
                if override:
                    model = override["model"]
            except Exception:
                model = None
        web = getattr(getattr(self, "chat_mcp", None), "web", None)
        if (status == "running" and web and web.sid == api_session and web.mid == job["canonical_message_id"]
                and web.thread and web.thread == job.get("thread_id") and web.turn in (None, job.get("turn_id"))
                and web.activity and time.monotonic() < web.until):
            generation["web_activity"] = web.activity
        generation.update(timing(model, job["created_at"], job["updated_at"] if terminal else None))
        return {
            "ok": True, "contract_version": 1, "api_session": api_session,
            "generation": generation,
            "snapshot": self.progress.snapshot(job) if not terminal else None,
        }

    async def steer(self, api_session, generation_id, request_id, text):
        if not isinstance(text, str) or not 0 < len(text) <= 800 or not text.strip() or "\0" in text:
            raise GenerationControlError("generation_request_invalid", 400)
        try:
            if str(uuid.UUID(request_id)) != request_id:
                raise ValueError()
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        except (ValueError, AttributeError, TypeError, UnicodeError):
            raise GenerationControlError("generation_request_invalid", 400) from None
        job = find_job(self.path, api_session, generation_id)
        result = {"ok": True, "api_session": api_session, "generation_id": generation_id, "request_id": request_id}
        with closing(store.connect(self.path, timeout_seconds=2)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS codex_steer_receipts (
                job_id INTEGER NOT NULL REFERENCES codex_generation_jobs(id) ON DELETE CASCADE,
                request_id TEXT NOT NULL, text_sha256 TEXT NOT NULL, state TEXT NOT NULL,
                PRIMARY KEY(job_id, request_id))""")
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT text_sha256,state FROM codex_steer_receipts WHERE job_id=? AND request_id=?",
                                  (job["id"], request_id)).fetchone()
            if previous:
                if previous["text_sha256"] != digest:
                    raise GenerationControlError("generation_steer_conflict")
                if previous["state"] == "acknowledged":
                    return {**result, "state": "acknowledged"}
                raise GenerationControlError("generation_steer_uncertain")
            current = db.execute("""SELECT j.status,j.thread_id,j.turn_id FROM codex_generation_jobs j
                JOIN codex_sessions s ON s.api_session=j.api_session
                  AND (s.thread_id=j.thread_id OR j.thread_attempt_id='joint:'||s.thread_id)
                WHERE j.id=? AND s.status='active'""", (job["id"],)).fetchone()
            if (not current or current["status"] != "in_progress" or not current["turn_id"]
                    or generation_id in self.stops):
                raise GenerationControlError("generation_not_steerable")
            count, pending = db.execute("""SELECT count(*),sum(state='dispatching') FROM codex_steer_receipts
                                         WHERE job_id=?""", (job["id"],)).fetchone()
            if pending:
                raise GenerationControlError("generation_steer_uncertain")
            if count >= 8:
                raise GenerationControlError("generation_steer_limit")
            db.execute("INSERT INTO codex_steer_receipts VALUES (?,?,?,'dispatching')", (job["id"], request_id, digest))
            db.commit()
        try:
            await self.protocol.steer(thread_id=current["thread_id"], turn_id=current["turn_id"],
                                      request_id=request_id, text=text)
            with closing(store.connect(self.path, timeout_seconds=2)) as db:
                db.execute("UPDATE codex_steer_receipts SET state='acknowledged' WHERE job_id=? AND request_id=?",
                           (job["id"], request_id))
        except Exception:
            raise GenerationControlError("generation_steer_uncertain") from None
        return {**result, "state": "acknowledged"}

    async def stop(self, api_session, generation_id):
        job = find_job(self.path, api_session, generation_id)
        if job["status"] in {"completed", "failed"}:
            return self.status(api_session, generation_id)
        if self._before_dispatch(job):
            # Only release local work after we have won against turn/start.
            stopped = store.fail_before_dispatch(
                self.path, job, category="codex_turn_interrupted", preparing=self.prepare_worker is not None)
            if stopped and self.prepare_worker is not None:
                self.prepare_worker.cancel_preparation(api_session, generation_id)
            job = find_job(self.path, api_session, generation_id)
            if job["status"] in {"failed", "completed"}:
                return self.status(api_session, generation_id)
        if generation_id in self.stops and not self._retryable(job):
            return self.status(api_session, generation_id)
        if job["status"] not in {"in_progress", "dispatch_uncertain"} or not job.get("thread_id") or not job.get("turn_id"):
            raise GenerationControlError("generation_not_interruptible")
        self.stop_ack.pop(generation_id, None)
        self.stops[generation_id] = "stopping"
        if getattr(self, 'chat_mcp', None):
            try:
                self.chat_mcp.stop(api_session, generation_id)
            except Exception:
                # A tool receipt write must not prevent the exact turn interrupt.
                pass
        while len(self.stops) > 32:
            old, _ = self.stops.popitem(last=False)
            self.stop_ack.pop(old, None)
        try:
            # The generation facade owns this exact turn. P1's control gate must
            # not reject it just because that same generation is currently active.
            async with asyncio.timeout(10):
                await self.protocol.interrupt(thread_id=job["thread_id"], turn_id=job["turn_id"])
        except Exception:
            self.stops[generation_id] = "stop_uncertain"
        finally:
            if generation_id in self.stops:
                self.stop_ack[generation_id] = (job["thread_id"], job["turn_id"], time.monotonic())
        # An empty RPC result only acknowledges the request; terminal status is
        # read from the worker receipt after turn/completed (including races).
        return self.status(api_session, generation_id)


class StreamingCodexGenerationRuntime(ResubscribingCodexGenerationRuntime):
    def __init__(self, *, progress_callback, upload_dir=None, usage_collector=None, compaction_collector=None, **kwargs):
        super().__init__(**kwargs)
        self.wake_slot = asyncio.Lock()
        self.upload_dir = Path(upload_dir) if upload_dir is not None else None
        self.controller.upload_dir = self.upload_dir
        self.progress = ReplyProgress()
        self.controls = GenerationControls(self.config.store_path, self.foundation.generation, self.progress)
        self.controls.relay_db = self.relay_db
        self.progress_callback = progress_callback
        self.usage_collector = usage_collector
        if usage_collector is not None:
            from .usage_ledger_codex import NOTIFICATIONS as LEDGER_NOTIFICATIONS
            self._ledger_scope = self.foundation.runtime.scope(
                methods=frozenset(), notifications=LEDGER_NOTIFICATIONS, handler=self._on_ledger_usage)
        self._progress_task = None
        self._progress_scope = self.foundation.runtime.scope(
            methods=frozenset(), notifications=PROGRESS_NOTIFICATIONS,
            handler=self._on_progress,
        )
        from .web_context_budget import CodexBudgetObserver, NOTIFICATIONS
        self.context_budget = CodexBudgetObserver(self.relay_db, self.config.store_path)
        self._budget_scope = self.foundation.runtime.scope(
            methods=frozenset(), notifications=NOTIFICATIONS,
            handler=self.context_budget.receive,
        )
        from .web_codex_compaction import Compactions
        self.compactions = Compactions(self,usage_collector=compaction_collector)
        from .codex_mcp_chat import install
        install(self)
        self.controls.chat_mcp = self.chat_mcp
        self.controls.prepare_worker = self.worker

    def _on_progress(self, method, params):
        self.progress.receive(method, params)
        web = getattr(getattr(self, "chat_mcp", None), "web", None)
        if web and not self.chat_mcp.stopping and method in ("item/started", "item/completed") and isinstance(params, dict):
            web.receive(method, params)

    def _on_ledger_usage(self, method, params):
        try:
            self.usage_collector.receive(method, params, epoch=self.foundation.runtime.connection_epoch)
        except Exception:
            # Observability cannot fail or repeat a native generation.
            pass

    def _load_canonical_message(self, job):
        if self.upload_dir is None:
            return super()._load_canonical_message(job)
        try:
            return load_image_web_message(
                self.relay_db, canonical_message_id=int(job["canonical_message_id"]),
                api_session=str(job["api_session"]), upload_dir=self.upload_dir,
                expected_digest=str(job["input_digest"]), include_context=True, allow_recording=True,
            )
        except CodexCanaryIngressError as error:
            raise CodexGenerationError(error.category) from None

    async def start(self):
        if self.generation_enabled and (self._worker_task is None or self._worker_task.done()):
            from .codex_generation_runtime_config import prepare_generation_paths
            prepare_generation_paths(self.config, self.control_config)
            store.initialize(self.config.store_path)
            self.chat_mcp.store.recover()
        await super().start()
        if self.generation_enabled:
            self.compactions.initialize()
        if self.generation_enabled and (self._progress_task is None or self._progress_task.done()):
            self._progress_task = asyncio.create_task(self._publish_progress(), name="codex-reply-progress")

    async def _worker_loop(self):
        # One owner of the native generation slot: no parallel worker can race
        # a compaction with turn/start or a control operation.
        while True:
            # Don't claim a durable foreground job in the middle of an ephemeral wake.
            try:
                async with self.wake_slot:
                    worked = await self.compactions.run_once()
                    if not worked:
                        worked = await self.worker.run_once()
            except Exception:
                # Continue via the durable claim/reconciliation rules. Never
                # re-dispatch an existing turn or swallow task cancellation.
                print("[codex-generation] worker_cycle=failed next=durable_recovery", flush=True)
                await asyncio.sleep(3)
                continue
            if not worked:
                await asyncio.sleep(self.config.poll_interval_seconds)

    async def _publish_progress(self):
        sent = {}
        while True:
            self.progress.prune()
            if self.usage_collector is not None:
                await asyncio.to_thread(self.usage_collector.reconcile, epoch=self.foundation.runtime.connection_epoch)
            # Coalescing full snapshots bounds HTTP traffic and never drops text.
            for (thread, turn), record in tuple(self.progress.turns.items()):
                key = (thread, turn)
                if sent.get(key) == record["revision"]:
                    continue
                try:
                    with closing(store.connect(self.config.store_path)) as conn:
                        row = conn.execute(
                            "SELECT * FROM codex_generation_jobs WHERE thread_id=? AND turn_id=? "
                            "AND status IN ('in_progress','dispatch_uncertain') ORDER BY id DESC LIMIT 1",
                            key,
                        ).fetchone()
                    if row is not None:
                        snapshot = self.progress.snapshot(dict(row))
                        if snapshot:
                            await self.progress_callback(snapshot)
                        sent[key] = snapshot["revision"] if snapshot else record["revision"]
                except Exception:
                    # Progress is ephemeral. A failed publish must not fail the
                    # durable final reply; authenticated GET can repair a gap.
                    pass
            sent = {key: value for key, value in sent.items() if key in self.progress.turns}
            await asyncio.sleep(0.15)

    async def close(self):
        if self._progress_task:
            self._progress_task.cancel()
            try:
                await self._progress_task
            except asyncio.CancelledError:
                pass
            self._progress_task = None
        self.progress.turns.clear()
        await super().close()


def build_progress_callback(legacy):
    async def callback(snapshot):
        ok, _body, _uncertain = await legacy.relay_out({
            **snapshot, "type": "reply_delta", "snapshot": True,
        })
        if not ok:
            raise GenerationControlError("generation_progress_unavailable", 503)
    return callback

