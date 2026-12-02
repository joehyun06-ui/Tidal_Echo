"""P2-B Codex generation worker over the durable store and P2-A protocol.

The worker is deliberately transport-agnostic: canonical input loading and relay
completion are injected. Nothing in this module is wired into api_loop yet.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import math
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from pathlib import Path
from typing import Protocol

from . import codex_generation_provider_binding as provider_binding
from . import codex_generation_store as store
from .codex_generation_images import ImageMessageInput
from .codex_generation_protocol import (
    ModelSelection,
    CodexGenerationError,
    CodexGenerationProtocol,
    CodexProcessActivityGate,
    CodexThreadStartNotSent,
    CodexTurnStartNotSent,
    GenerationNotification,
    correlated_turn_from_page,
    deterministic_workspace,
    input_digest,
)

_LOG = logging.getLogger(__name__)
_TURN_LEASE_TASK: ContextVar[asyncio.Task | None] = ContextVar("turn_lease_task", default=None)


class CanonicalMessageLoader(Protocol):
    def __call__(self, job: Mapping[str, object]) -> str | ImageMessageInput | Awaitable[str | ImageMessageInput]: ...


class CompletionCallback(Protocol):
    def __call__(
        self,
        job: Mapping[str, object],
        text: str,
        usage: Mapping[str, int] | None,
    ) -> int | Awaitable[int]: ...


class PersonaLoader(Protocol):
    def __call__(self) -> str: ...


_FATAL_PRE_TURN_CATEGORIES = frozenset({
    "codex_generation_disabled",
    "codex_generation_account_unavailable",
    "codex_generation_model_unavailable",
    "codex_generation_effort_invalid",
    "codex_generation_provider_unavailable",
    "codex_generation_persona_invalid",
    "codex_generation_thread_contract_mismatch",
})


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


def _persona_digest(persona: str) -> str:
    return hashlib.sha256(persona.encode("utf-8")).hexdigest()


class CodexGenerationEventInbox:
    """Small bounded per-turn event buffer safe when notifications beat the waiter."""

    def __init__(self, *, max_turns: int = 32, max_events_per_turn: int = 16,
                 current_epoch: Callable[[], int | None] | None = None) -> None:
        self._max_turns = max_turns
        self._max_events = max_events_per_turn
        self._current_epoch = current_epoch
        self._queues: dict[str, asyncio.Queue[GenerationNotification]] = {}
        self._order: list[str] = []
        self._lock = asyncio.Lock()

    def accepts(self, event: GenerationNotification) -> bool:
        epoch = self._current_epoch() if self._current_epoch is not None else None
        return bool(event.thread_id and event.turn_id) and (epoch is None or event.connection_epoch == epoch)

    async def on_event(self, event: GenerationNotification) -> None:
        if not self.accepts(event):
            return
        async with self._lock:
            queue = self._queues.get(event.turn_id)
            if queue is None:
                while len(self._queues) >= self._max_turns and self._order:
                    old = self._order.pop(0)
                    self._queues.pop(old, None)
                queue = asyncio.Queue(maxsize=self._max_events)
                self._queues[event.turn_id] = queue
                self._order.append(event.turn_id)
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(event)

    async def wait_terminal(
        self,
        turn_id: str,
        *,
        timeout_seconds: float,
        paused=None,
        thread_id: str | None = None,
    ) -> tuple[GenerationNotification, Mapping[str, int] | None]:
        async with self._lock:
            queue = self._queues.get(turn_id)
            if queue is None:
                queue = asyncio.Queue(maxsize=self._max_events)
                self._queues[turn_id] = queue
                self._order.append(turn_id)
        usage: Mapping[str, int] | None = None
        usage_epoch: int | None = None
        remaining = timeout_seconds
        deadline = asyncio.get_running_loop().time() + timeout_seconds + (900 if paused else 0)
        async with asyncio.timeout_at(deadline):
            while True:
                before = asyncio.get_running_loop().time()
                was_paused = bool(paused and paused())
                try:
                    event = await asyncio.wait_for(queue.get(), min(0.25, max(0.001, remaining)))
                except TimeoutError:
                    event = None
                if not was_paused:
                    remaining -= asyncio.get_running_loop().time() - before
                if event is None:
                    if remaining <= 0:
                        raise TimeoutError
                    continue
                if not self.accepts(event) or (thread_id is not None and event.thread_id != thread_id):
                    continue
                if event.connection_epoch != usage_epoch:
                    usage = None
                    usage_epoch = event.connection_epoch
                if event.usage is not None:
                    usage = event.usage
                if event.terminal:
                    return event, usage

    async def discard(self, turn_id: str) -> None:
        async with self._lock:
            self._queues.pop(turn_id, None)
            try:
                self._order.remove(turn_id)
            except ValueError:
                pass


class CodexGenerationWorker:
    def __init__(
        self,
        *,
        store_path: str | Path,
        protocol: CodexGenerationProtocol,
        activity_gate: CodexProcessActivityGate,
        persona_loader: PersonaLoader,
        canonical_message_loader: CanonicalMessageLoader,
        completion_callback: CompletionCallback,
        event_inbox: CodexGenerationEventInbox | None = None,
        turn_timeout_seconds: float = 120.0,
        lease_seconds: int = store.DEFAULT_LEASE_SECONDS,
        lease_renew_interval_seconds: float | None = None,
    ) -> None:
        self.store_path = Path(store_path)
        self.protocol = protocol
        self.activity_gate = activity_gate
        self.persona_loader = persona_loader
        self.canonical_message_loader = canonical_message_loader
        self.completion_callback = completion_callback
        self.event_inbox = event_inbox or CodexGenerationEventInbox()
        if turn_timeout_seconds <= 0 or turn_timeout_seconds > 900:
            raise ValueError("invalid_codex_generation_turn_timeout")
        self.turn_timeout_seconds = float(turn_timeout_seconds)
        self.lease_seconds = store._lease_seconds(lease_seconds)
        interval = self.lease_seconds / 3 if lease_renew_interval_seconds is None else lease_renew_interval_seconds
        if (type(interval) not in (int, float) or not math.isfinite(interval)
                or not 0 < interval <= self.lease_seconds / 3):
            raise ValueError("invalid_codex_generation_lease_renew_interval")
        self.lease_renew_interval_seconds = float(interval)

    async def on_generation_event(self, event: GenerationNotification) -> None:
        await self.event_inbox.on_event(event)

    async def run_once(self) -> bool:
        recovery = store.claim_recovery_job(self.store_path, lease_seconds=self.lease_seconds)
        if recovery is not None:
            await self._run_with_lease(recovery, self._recover)
            return True
        job = store.claim_next_job(self.store_path, lease_seconds=self.lease_seconds)
        if job is None:
            return False
        await self._run_with_lease(job, self._process)
        return True

    async def _heartbeat(self, claim: store.JobClaim) -> None:
        while True:
            await asyncio.sleep(self.lease_renew_interval_seconds)
            renewal = asyncio.create_task(asyncio.to_thread(
                store.renew_job_lease, self.store_path, claim, lease_seconds=self.lease_seconds,
            ))
            try:
                await asyncio.shield(renewal)
            except asyncio.CancelledError:
                # Cancellation cannot stop an already-running SQLite transaction.
                await asyncio.gather(renewal, return_exceptions=True)
                raise

    async def _run_with_lease(self, job: store.ClaimedJob, operation) -> None:
        claim = job.claim

        async def run():
            token = _TURN_LEASE_TASK.set(heartbeat)
            try:
                store.assert_job_claim(self.store_path, claim)
                await operation(job, claim=claim)
            finally:
                _TURN_LEASE_TASK.reset(token)

        heartbeat = asyncio.create_task(self._heartbeat(claim), name="codex-lease-heartbeat")
        work = asyncio.create_task(run(), name="codex-claimed-work")
        try:
            done, _ = await asyncio.wait((work, heartbeat), return_when=asyncio.FIRST_COMPLETED)
            if work in done:
                await work
            else:
                try:
                    await heartbeat
                except (store.CodexGenerationStoreError, OSError, sqlite3.Error):
                    raise store.JobLeaseLost() from None
        except store.JobLeaseLost:
            _LOG.warning("codex_generation_lease_lost")
        finally:
            for task in (work, heartbeat):
                if not task.done():
                    task.cancel()
            await asyncio.gather(work, heartbeat, return_exceptions=True)

    def _load_persona(self, session: Mapping[str, object]) -> str:
        persona = self.persona_loader()
        if not isinstance(persona, str) or not persona.strip():
            raise CodexGenerationError("codex_generation_persona_invalid")
        if _persona_digest(persona) != session.get("persona_hash"):
            raise CodexGenerationError("codex_generation_persona_contract_changed")
        return persona

    async def _load_input(self, job: Mapping[str, object]) -> str | ImageMessageInput:
        text = await _maybe_await(self.canonical_message_loader(job))
        if not isinstance(text, (str, ImageMessageInput)):
            raise CodexGenerationError("codex_generation_input_unavailable")
        if input_digest(text) != job.get("input_digest"):
            raise CodexGenerationError("codex_generation_input_contract_changed")
        return text

    async def _process(self, job: Mapping[str, object], *, claim: store.JobClaim) -> None:
        job_id = int(job["id"])
        session = store.get_session(self.store_path, str(job["api_session"]))
        if session is None or session.get("status") != "active":
            store.mark_failed(self.store_path, claim=claim, job_id=job_id, category="session_unavailable")
            return
        try:
            persona = self._load_persona(session)
            text = await self._load_input(job)
        except CodexGenerationError as exc:
            store.mark_failed(self.store_path, claim=claim, job_id=job_id, category=exc.category)
            return

        async with self.activity_gate.generation():
            session = store.get_session(self.store_path, str(job["api_session"])) or session
            if not session.get("thread_id"):
                ok = await self._create_thread(job, session, persona, claim=claim)
                if not ok:
                    return
                session = store.get_session(self.store_path, str(job["api_session"])) or session
            if session.get("model_provider") == provider_binding.UNRESOLVED_MODEL_PROVIDER:
                store.mark_failed(
                    self.store_path,
                    claim=claim,
                    job_id=job_id,
                    category="codex_generation_provider_contract_changed",
                )
                return
            await self._dispatch_turn(job_id, session, text, persona, claim=claim)

    async def _create_thread(
        self,
        job: Mapping[str, object],
        session: Mapping[str, object],
        persona: str,
        *,
        claim: store.JobClaim,
    ) -> bool:
        job_id = int(job["id"])
        attempt_id = f"attempt-{job_id}-{int(job['attempt_count'])}"
        cwd = deterministic_workspace(
            self.protocol.config.workspace_root,
            str(job["api_session"]),
            attempt_id,
        )
        store.begin_thread_dispatch(
            self.store_path,
            claim=claim,
            job_id=job_id,
            thread_attempt_id=attempt_id,
            cwd=str(cwd),
        )
        try:
            result = await self.protocol.start_thread(
                api_session=str(job["api_session"]),
                attempt_id=attempt_id,
                persona=persona,
                selection=ModelSelection(str(session["model"]), session.get("reasoning_effort")),
                before_send=lambda: store.assert_job_claim(self.store_path, claim),
            )
        except CodexThreadStartNotSent as exc:
            if exc.category in _FATAL_PRE_TURN_CATEGORIES:
                store.mark_failed(self.store_path, claim=claim, job_id=job_id, category=exc.category)
            else:
                store.abandon_thread_attempt_and_requeue(
                    self.store_path, claim=claim, job_id=job_id, confirmed_not_sent=True,
                )
            return False
        except CodexGenerationError:
            self._mark_thread_start_uncertain(job_id, claim=claim)
            return False
        pinned_provider = session.get("model_provider")
        if (
            result.model != session.get("model")
            or result.reasoning_effort != session.get("reasoning_effort")
            or (pinned_provider not in (None, provider_binding.UNRESOLVED_MODEL_PROVIDER)
                and result.model_provider != pinned_provider)
        ):
            self._mark_thread_start_uncertain(job_id, claim=claim)
            return False
        try:
            provider_binding.bind_first_thread_and_provider(
                self.store_path,
                claim=claim,
                job_id=job_id,
                thread_attempt_id=attempt_id,
                thread_id=result.thread_id,
                cwd=str(result.cwd),
                model_provider=result.model_provider,
            )
        except store.JobLeaseLost:
            raise
        except (store.CodexGenerationStoreError, OSError, sqlite3.Error):
            # COMMIT itself can be uncertain to this worker. Recovery reads the
            # durable marker or existing binding after expiry.
            _LOG.warning("codex_thread_binding_unconfirmed")
            return False
        return True

    def _mark_thread_start_uncertain(self, job_id: int, *, claim: store.JobClaim) -> None:
        store.mark_dispatch_uncertain(
            self.store_path, job_id=job_id, claim=claim, category=store.THREAD_START_UNCERTAIN,
        )

    @staticmethod
    def _require_live_turn_worker() -> None:
        # Renewal can fail while SQLite still shows time on the last lease.
        # Reject late returns even when a transport suppresses cancellation.
        heartbeat = _TURN_LEASE_TASK.get()
        task = asyncio.current_task()
        if (heartbeat is not None and heartbeat.done()) or (task is not None and task.cancelling()):
            raise store.JobLeaseLost()

    async def _dispatch_turn(
        self,
        job_id: int,
        session: Mapping[str, object],
        text: str | ImageMessageInput,
        persona: str,
        *,
        claim: store.JobClaim,
    ) -> None:
        self._require_live_turn_worker()
        job = store.get_job(self.store_path, job_id)
        if job is None:
            raise store.JobLeaseLost()
        basis = store.TurnDispatchBasis.freeze(job, session, input_digest=input_digest(text))
        try:
            job = store.begin_turn_dispatch(self.store_path, claim=claim, job_id=job_id, basis=basis)
        except store.JobLeaseLost:
            raise
        except store.CodexGenerationStoreError as exc:
            if exc.category == "codex_generation_turn_basis_changed":
                store.mark_failed(self.store_path, claim=claim, job_id=job_id, category=exc.category)
            return

        def before_send():
            self._require_live_turn_worker()
            store.assert_turn_dispatch(self.store_path, claim=claim, basis=basis)

        try:
            started = await self.protocol.start_turn(
                thread_id=str(job["thread_id"]),
                client_message_id=str(job["client_message_id"]),
                text=text,
                model=str(session["model"]),
                reasoning_effort=session.get("reasoning_effort"),
                before_send=before_send,
            )
        except CodexTurnStartNotSent as exc:
            self._require_live_turn_worker()
            store.mark_failed(self.store_path, claim=claim, job_id=job_id, category=exc.category)
            return
        except store.JobLeaseLost:
            raise
        except Exception:
            self._require_live_turn_worker()
            store.quarantine_turn_start(self.store_path, claim=claim)
            return
        self._require_live_turn_worker()
        try:
            store.record_turn_started(
                self.store_path, claim=claim, job_id=job_id, turn_id=started.turn_id, basis=basis,
            )
        except store.JobLeaseLost:
            raise
        except store.CodexGenerationStoreError:
            store.quarantine_turn_start(self.store_path, claim=claim)
            return
        except (OSError, sqlite3.Error):
            # Read the durable outcome after lease expiry if COMMIT was uncertain.
            _LOG.warning("codex_turn_binding_unconfirmed")
            return
        await self._await_or_recover_terminal(job_id, started.turn_id, session, persona, claim=claim)

    async def _await_or_recover_terminal(
        self,
        job_id: int,
        turn_id: str,
        session: Mapping[str, object],
        persona: str,
        *,
        claim: store.JobClaim,
    ) -> None:
        try:
            event, usage = await self.event_inbox.wait_terminal(
                turn_id, timeout_seconds=self.turn_timeout_seconds, thread_id=str(session["thread_id"]),
            )
        except TimeoutError:
            store.assert_job_claim(self.store_path, claim)
            try:
                await self.protocol.interrupt(thread_id=str(session["thread_id"]), turn_id=turn_id)
            except Exception:
                pass
            store.mark_dispatch_uncertain(self.store_path, claim=claim, job_id=job_id)
            return
        finally:
            await self.event_inbox.discard(turn_id)
        self._require_live_turn_worker()
        if not self.event_inbox.accepts(event):
            return
        await self._reconcile_and_maybe_deliver(job_id, session, persona, usage, claim=claim)

    async def _recover(self, job: Mapping[str, object], *, claim: store.JobClaim) -> None:
        job_id = int(job["id"])
        status = str(job["status"])
        if status == "thread_dispatching" and not job.get("thread_id"):
            self._mark_thread_start_uncertain(job_id, claim=claim)
            return
        if status == "turn_dispatching" or (
            status == "dispatch_uncertain" and job.get("thread_id") and not job.get("turn_id")
        ):
            store.quarantine_turn_start(self.store_path, claim=claim)
            return
        session = store.get_session(self.store_path, str(job["api_session"]))
        if session is None or not job.get("turn_id") or any(
            job[key] != session[key] for key in ("thread_id", "thread_attempt_id", "cwd")
        ):
            return
        if session.get("model_provider") == provider_binding.UNRESOLVED_MODEL_PROVIDER:
            store.mark_failed(
                self.store_path,
                claim=claim,
                job_id=job_id,
                category="codex_generation_provider_contract_changed",
            )
            return
        try:
            persona = self._load_persona(session)
        except CodexGenerationError as exc:
            store.mark_failed(self.store_path, claim=claim, job_id=job_id, category=exc.category)
            return
        async with self.activity_gate.generation():
            await self._reconcile_and_maybe_deliver(job_id, session, persona, None, claim=claim)

    async def _reconcile_and_maybe_deliver(
        self,
        job_id: int,
        session: Mapping[str, object],
        persona: str,
        usage: Mapping[str, int] | None,
        *,
        claim: store.JobClaim,
    ) -> None:
        job = store.get_job(self.store_path, job_id)
        if job is None or not job["turn_id"]:
            return
        self._require_live_turn_worker()
        store.assert_job_claim(self.store_path, claim)
        try:
            page = await self.protocol.resume_thread(
                thread_id=str(session["thread_id"]),
                model=str(session["model"]),
                model_provider=str(session["model_provider"]),
                reasoning_effort=session.get("reasoning_effort"),
                cwd=Path(str(session["cwd"])),
                persona=persona,
            )
        except Exception:
            return
        self._require_live_turn_worker()
        correlated = correlated_turn_from_page(page, str(job["client_message_id"]))
        if correlated is None or correlated.turn_id != job["turn_id"]:
            if job["status"] in {"turn_dispatching", "dispatch_uncertain"}:
                store.mark_failed(
                    self.store_path,
                    claim=claim,
                    job_id=job_id,
                    category="codex_generation_reconcile_unresolved",
                )
            return
        updated = store.record_reconciled_turn(
            self.store_path,
            claim=claim,
            job_id=job_id,
            turn_id=correlated.turn_id,
            status=correlated.status,
            expected_session=session,
        )
        if updated["status"] == "failed":
            try:
                await self.protocol.unsubscribe(thread_id=str(session["thread_id"]))
            except Exception:
                pass
            return
        if updated["status"] == "in_progress":
            await self._await_or_recover_terminal(
                job_id, correlated.turn_id, session, persona, claim=claim
            )
            return
        if updated["status"] != "callback_pending":
            return
        if not correlated.final_answer:
            store.mark_failed(
                self.store_path, claim=claim, job_id=job_id, category="codex_generation_empty_response"
            )
            return
        store.assert_job_claim(self.store_path, claim)
        try:
            assistant_message_id = await _maybe_await(
                self.completion_callback(updated, correlated.final_answer, usage)
            )
        except Exception:
            store.release_callback_lease(self.store_path, claim=claim)
            return
        if isinstance(assistant_message_id, bool) or not isinstance(assistant_message_id, int):
            store.release_callback_lease(self.store_path, claim=claim)
            return
        store.mark_completed(
            self.store_path,
            claim=claim,
            job_id=job_id,
            assistant_message_id=assistant_message_id,
        )
        try:
            await self.protocol.unsubscribe(thread_id=str(session["thread_id"]))
        except Exception:
            pass

