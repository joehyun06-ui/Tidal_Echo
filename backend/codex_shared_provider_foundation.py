"""Composition root for shared Codex provider foundations."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace

from .codex_account_control_facade import (
    P1_ACCOUNT_NOTIFICATIONS,
    P1_ACCOUNT_RPC_METHODS,
    CodexAccountControlFacade,
)
from .codex_app_server_shared_transport import (
    CodexSharedAppServerRuntime,
    CodexSharedTransportConfig,
)
from .codex_generation_hardening_transport import CodexGenerationHardeningTransport
from .codex_generation_protocol import (
    GENERATION_NOTIFICATIONS,
    GENERATION_RPC_METHODS,
    CodexGenerationConfig,
    CodexGenerationProtocol,
    CodexProcessActivityGate,
    GenerationNotification,
    project_notification,
)


GenerationEventHandler = Callable[[GenerationNotification], Awaitable[None] | None]


class SharedCodexProviderFoundation:
    """One runtime, two independently gated scoped facades."""

    def __init__(
        self,
        transport_config: CodexSharedTransportConfig,
        generation_config: CodexGenerationConfig,
        *,
        control_enabled: bool = True,
        generation_event_handler: GenerationEventHandler | None = None,
        _runtime: CodexSharedAppServerRuntime | None = None,
    ) -> None:
        self.activity_gate = CodexProcessActivityGate()
        self.runtime = _runtime or CodexSharedAppServerRuntime(transport_config)
        self._generation_event_handler = generation_event_handler

        control_scope = self.runtime.scope(
            methods=P1_ACCOUNT_RPC_METHODS,
            notifications=P1_ACCOUNT_NOTIFICATIONS,
            handler=self._on_account_notification,
        )
        self.control = CodexAccountControlFacade(
            control_scope,
            self.activity_gate,
            enabled=control_enabled,
        )

        generation_scope = self.runtime.scope(
            methods=GENERATION_RPC_METHODS,
            notifications=GENERATION_NOTIFICATIONS,
            handler=self._on_generation_notification,
        )
        hardened_generation_scope = CodexGenerationHardeningTransport(generation_scope)
        self.generation = CodexGenerationProtocol(
            generation_config, hardened_generation_scope
        )

    async def _on_account_notification(
        self, method: str, params: Mapping[str, object]
    ) -> None:
        await self.control.on_notification(method, params)

    async def _on_generation_notification(
        self, method: str, params: Mapping[str, object]
    ) -> None:
        event = project_notification(method, params)
        if event is None or self._generation_event_handler is None:
            return
        epoch = getattr(self.runtime, "connection_epoch", None)
        outcome = self._generation_event_handler(replace(event, connection_epoch=epoch))
        if inspect.isawaitable(outcome):
            task = asyncio.ensure_future(outcome)
            task.add_done_callback(self._consume_callback_result)

    @staticmethod
    def _consume_callback_result(task: asyncio.Future) -> None:
        try:
            task.result()
        except (asyncio.CancelledError, Exception):
            pass

    async def close(self) -> None:
        await self.runtime.close()
