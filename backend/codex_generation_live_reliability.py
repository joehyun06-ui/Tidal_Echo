"""Live-canary reliability hardening layered over the reviewed P2 foundation.

This module supplies the alternate Codex canary worker and notification projection.

Rich notifications can be projected for observation. The shared worker applies
the native bound-turn snapshot hold before any terminal progression.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Mapping
from dataclasses import dataclass, replace

from .codex_canary_loop_integration import (
    CodexCanaryLoopIntegration,
    CodexCanaryLoopIntegrationError,
)
from .codex_generation_protocol import GenerationNotification, final_answer_from_turn, project_notification
from .codex_generation_runtime import CodexGenerationRuntime
from .codex_generation_runtime_config import compose_shared_transport_config
from .codex_generation_worker import CodexGenerationWorker
from .codex_shared_provider_foundation import SharedCodexProviderFoundation


@dataclass(frozen=True)
class RichGenerationNotification:
    method: str
    thread_id: str
    turn_id: str
    terminal: bool
    will_retry: bool | None = None
    error_info: str | None = None
    usage: Mapping[str, int] | None = None
    turn_status: str | None = None
    final_answer: str | None = None
    connection_epoch: int | None = None


def enrich_generation_notification(
    method: str,
    params: Mapping[str, object],
) -> GenerationNotification | RichGenerationNotification | None:
    """Preserve bounded final-turn data that the base projection intentionally drops."""
    event = project_notification(method, params)
    if event is None or method != "turn/completed":
        return event
    raw_turn = params.get("turn") if isinstance(params, dict) else None
    if not isinstance(raw_turn, dict):
        return event
    status = raw_turn.get("status")
    if status not in {"completed", "failed", "interrupted"}:
        return event
    answer = final_answer_from_turn(raw_turn) if status in {"completed", "interrupted"} else None
    return RichGenerationNotification(
        method=event.method,
        thread_id=event.thread_id,
        turn_id=event.turn_id,
        terminal=event.terminal,
        will_retry=event.will_retry,
        error_info=event.error_info,
        usage=event.usage,
        turn_status=str(status),
        final_answer=answer,
    )


class ReliableSharedCodexProviderFoundation(SharedCodexProviderFoundation):
    async def _on_generation_notification(
        self,
        method: str,
        params: Mapping[str, object],
    ) -> None:
        event = enrich_generation_notification(method, params)
        if event is None or self._generation_event_handler is None:
            return
        epoch = getattr(self.runtime, "connection_epoch", None)
        outcome = self._generation_event_handler(replace(event, connection_epoch=epoch))
        if inspect.isawaitable(outcome):
            task = asyncio.ensure_future(outcome)
            task.add_done_callback(self._consume_callback_result)


class ReliableCodexGenerationWorker(CodexGenerationWorker):
    """Retain the canary worker entry point with the shared bound-turn fence."""


class ReliableCodexGenerationRuntime(CodexGenerationRuntime):
    """Alternate-canary runtime composed with the live reliability worker/foundation."""

    def __init__(
        self,
        *,
        control_config,
        generation_config,
        relay_db,
        persona_loader,
        completion_callback,
    ) -> None:
        foundation = ReliableSharedCodexProviderFoundation(
            compose_shared_transport_config(control_config, generation_config),
            generation_config.generation,
            control_enabled=control_config.enabled,
            generation_event_handler=None,
        )
        super().__init__(
            control_config=control_config,
            generation_config=generation_config,
            relay_db=relay_db,
            persona_loader=persona_loader,
            completion_callback=completion_callback,
            _foundation=foundation,
        )
        foundation._generation_event_handler = self.event_inbox.on_event
        self.worker = ReliableCodexGenerationWorker(
            store_path=generation_config.store_path,
            protocol=self.foundation.generation,
            activity_gate=self.foundation.activity_gate,
            persona_loader=persona_loader,
            canonical_message_loader=self._load_canonical_message,
            completion_callback=completion_callback,
            event_inbox=self.event_inbox,
        )


class FailClosedCodexCanaryLoopIntegration(CodexCanaryLoopIntegration):
    """A pinned canary never crosses back to API merely because generation is frozen."""

    async def handle_ingest(self, body: Mapping[str, object]):
        if isinstance(body, dict):
            text = str(body.get("text") or body.get("message") or "").strip()
            session_id = str(
                body.get("session_id")
                or body.get("api_session")
                or self.legacy.active_session_id()
                or ""
            ).strip()
            if (
                text
                and session_id
                and not self.runtime.generation_enabled
                and self.runtime.controller.is_pinned(session_id)
            ):
                raise CodexCanaryLoopIntegrationError(
                    "codex_generation_disabled",
                    status_code=503,
                )
        return await super().handle_ingest(body)
