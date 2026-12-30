"""P2-A Codex App Server generation protocol foundation.

This module deliberately owns no subprocess and has no HTTP or chat routing entry point.
It is a narrow generation facade intended to run over the same private App Server
transport as the P1 account-control facade once that transport is shared.

Safety properties:
- generation is disabled by default;
- only an explicit generation RPC allow-list may cross the transport;
- companion threads must be durable paginated threads;
- transport-level hardening owns environment/tool isolation;
- raw upstream error text never leaves this module;
- no API<->Codex fallback decision lives here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .codex_generation_images import ImageMessageInput
from .codex_generation_provider_binding import UNRESOLVED_MODEL_PROVIDER


MAX_USER_TEXT_CHARS = 1_048_576
MAX_ASSISTANT_TEXT_CHARS = 64_000
MAX_TURN_PAGE = 16
DEFAULT_RECOVERY_TURN_PAGE = 8

GENERATION_RPC_METHODS = frozenset({
    "account/read",
    "config/read",
    "model/list",
    "thread/start",
    "thread/resume",
    "thread/fork",
    "thread/inject_items",
    "thread/unsubscribe",
    "turn/start",
    "turn/interrupt",
    "turn/steer",
})

GENERATION_NOTIFICATIONS = frozenset({
    "turn/started",
    "turn/completed",
    "error",
    "thread/tokenUsage/updated",
})

KNOWN_CODEX_ERROR_INFO = frozenset({
    "unauthorized",
    "rateLimitExceeded",
    "usageLimitExceeded",
    "contextWindowExceeded",
    "serverOverloaded",
    "responseStreamDisconnected",
    "badRequest",
    "sandboxError",
    "internalServerError",
    "other",
})

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$")
_SAFE_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SAFE_PROVIDER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


class CodexGenerationError(RuntimeError):
    """Fixed, data-free generation failure safe for logs/status surfaces."""

    def __init__(self, category: str):
        super().__init__(category)
        self.category = category

    def __repr__(self) -> str:
        return f"<CodexGenerationError category={self.category!r}>"


class CodexRpcTransport(Protocol):
    """Private shared App Server transport contract expected by this facade."""

    async def request(self, method: str, params: Mapping[str, object]) -> object: ...


@dataclass(frozen=True)
class CodexGenerationConfig:
    enabled: bool
    workspace_root: Path
    model_policy: str = "default"
    recovery_turn_page: int = DEFAULT_RECOVERY_TURN_PAGE

    @classmethod
    def from_environ(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        persistent_root: Path = Path("/var/data"),
    ) -> "CodexGenerationConfig":
        env = os.environ if environ is None else environ
        raw_enabled = str(env.get("CODEX_GENERATION_ENABLED", "false"))
        if raw_enabled not in {"true", "false"}:
            raise CodexGenerationError("invalid_codex_generation_enabled")
        workspace = Path(
            str(env.get("CODEX_GENERATION_WORKSPACE", persistent_root / "codex-workspace"))
        )
        if not workspace.is_absolute() or ".." in workspace.parts:
            raise CodexGenerationError("invalid_codex_generation_workspace")
        policy = str(env.get("CODEX_GENERATION_MODEL", "default"))
        if policy != "default" and not _SAFE_MODEL.fullmatch(policy):
            raise CodexGenerationError("invalid_codex_generation_model")
        raw_page = str(env.get("CODEX_GENERATION_RECOVERY_TURNS", DEFAULT_RECOVERY_TURN_PAGE))
        if not raw_page.isascii() or not raw_page.isdecimal():
            raise CodexGenerationError("invalid_codex_generation_recovery_turns")
        page = int(raw_page)
        if page < 1 or page > MAX_TURN_PAGE:
            raise CodexGenerationError("invalid_codex_generation_recovery_turns")
        return cls(raw_enabled == "true", workspace, policy, page)


@dataclass(frozen=True)
class ModelSelection:
    model: str
    reasoning_effort: str | None
    # Set only from an existing, provider-bound session. Never a client option.
    pinned_provider: str | None = None


@dataclass(frozen=True)
class ThreadStartResult:
    thread_id: str
    model: str
    model_provider: str
    reasoning_effort: str | None
    cwd: Path


@dataclass(frozen=True)
class TurnStartResult:
    turn_id: str
    status: str


@dataclass(frozen=True)
class CorrelatedTurn:
    turn_id: str
    status: str
    final_answer: str | None


@dataclass(frozen=True)
class GenerationNotification:
    method: str
    thread_id: str
    turn_id: str
    terminal: bool
    will_retry: bool | None = None
    error_info: str | None = None
    usage: Mapping[str, int] | None = None


class CodexProcessActivityGate:
    """Keep P1 control RPCs from tearing down a shared process mid-generation.

    P2-A uses a single global generation slot. Read/control operations fail fast while
    generation is active; generation waits for an already-started control operation to
    leave before it begins. This preserves the existing P1 timeout/teardown semantics
    without letting a control timeout kill an active turn.
    """

    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._control_count = 0
        self._generation_active = False

    @property
    def generation_active(self) -> bool:
        return self._generation_active

    @asynccontextmanager
    async def control(self) -> AsyncIterator[None]:
        async with self._condition:
            if self._generation_active:
                raise CodexGenerationError("codex_generation_busy")
            self._control_count += 1
        try:
            yield
        finally:
            async with self._condition:
                self._control_count -= 1
                self._condition.notify_all()

    @asynccontextmanager
    async def generation(self) -> AsyncIterator[None]:
        async with self._condition:
            while self._control_count:
                await self._condition.wait()
            if self._generation_active:
                raise CodexGenerationError("codex_generation_busy")
            self._generation_active = True
        try:
            yield
        finally:
            async with self._condition:
                self._generation_active = False
                self._condition.notify_all()


def _mapping(value: object, category: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise CodexGenerationError(category)
    return value


def _safe_id(value: object, category: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
        raise CodexGenerationError(category)
    return value


def _safe_model(value: object) -> str:
    if not isinstance(value, str) or not _SAFE_MODEL.fullmatch(value):
        raise CodexGenerationError("codex_generation_model_unavailable")
    return value


def _safe_provider(value: object) -> str:
    if not isinstance(value, str) or not _SAFE_PROVIDER.fullmatch(value):
        raise CodexGenerationError("codex_generation_provider_unavailable")
    return value


def _bounded_nonnegative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return min(value, 10**18)


def input_digest(text: str | ImageMessageInput) -> str:
    if isinstance(text, ImageMessageInput):
        return text.digest()
    if not isinstance(text, str) or not text or len(text) > MAX_USER_TEXT_CHARS:
        raise CodexGenerationError("codex_generation_input_invalid")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def deterministic_workspace(root: Path, api_session: str, attempt_id: str) -> Path:
    _safe_id(api_session, "codex_generation_session_invalid")
    _safe_id(attempt_id, "codex_generation_attempt_invalid")
    path = root / "sessions" / api_session / attempt_id
    try:
        resolved_root = root.resolve(strict=False)
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        raise CodexGenerationError("codex_generation_workspace_invalid") from None
    if resolved_root == resolved or resolved_root not in resolved.parents:
        raise CodexGenerationError("codex_generation_workspace_invalid")
    return resolved


def resolve_model(model_list_result: object, policy: str = "default") -> ModelSelection:
    payload = _mapping(model_list_result, "codex_generation_model_unavailable")
    raw_models = payload.get("data", payload.get("models"))
    if not isinstance(raw_models, list) or not raw_models or len(raw_models) > 256:
        raise CodexGenerationError("codex_generation_model_unavailable")
    models: list[Mapping[str, object]] = [
        item for item in raw_models if isinstance(item, dict)
    ]
    if len(models) != len(raw_models):
        raise CodexGenerationError("codex_generation_model_unavailable")
    if policy == "default":
        matches = [item for item in models if item.get("isDefault") is True]
        if len(matches) != 1:
            raise CodexGenerationError("codex_generation_model_unavailable")
        selected = matches[0]
    else:
        matches = [item for item in models if item.get("model") == policy]
        if len(matches) != 1:
            raise CodexGenerationError("codex_generation_model_unavailable")
        selected = matches[0]
    model = _safe_model(selected.get("model"))
    effort = selected.get("defaultReasoningEffort")
    if effort is not None:
        if not isinstance(effort, str) or len(effort) > 32 or not effort.isascii():
            raise CodexGenerationError("codex_generation_model_unavailable")
    return ModelSelection(model, effort)


def require_chatgpt_account(account_result: object) -> None:
    payload = _mapping(account_result, "codex_generation_account_unavailable")
    account = payload.get("account")
    if not isinstance(account, dict):
        raise CodexGenerationError("codex_generation_account_unavailable")
    account_type = account.get("type", account.get("accountType"))
    if not isinstance(account_type, str) or account_type.casefold() not in {
        "chatgpt", "chatgptaccount"
    }:
        raise CodexGenerationError("codex_generation_account_unavailable")


def final_answer_from_turn(turn: Mapping[str, object]) -> str | None:
    """Project Codex 0.160 final text, accepting the historical fixture spelling."""
    items = turn.get("items")
    if not isinstance(items, list):
        return None
    final: str | None = None
    fallback: str | None = None
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "agentMessage":
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text or len(text) > MAX_ASSISTANT_TEXT_CHARS:
            continue
        phase = item.get("phase")
        if phase in {"final_answer", "finalAnswer"}:
            final = text
        elif phase is None:
            fallback = text
    return final if final is not None else fallback


def correlated_turn_from_page(page: object, client_message_id: str) -> CorrelatedTurn | None:
    _safe_id(client_message_id, "codex_generation_client_id_invalid")
    payload = _mapping(page, "codex_generation_recovery_invalid")
    turns = payload.get("data", payload.get("turns"))
    if not isinstance(turns, list):
        raise CodexGenerationError("codex_generation_recovery_invalid")
    for raw_turn in turns:
        if not isinstance(raw_turn, dict):
            raise CodexGenerationError("codex_generation_recovery_invalid")
        items = raw_turn.get("items")
        if not isinstance(items, list):
            continue
        matched = False
        for item in items:
            if (
                isinstance(item, dict)
                and item.get("type") == "userMessage"
                and item.get("clientId") == client_message_id
            ):
                matched = True
                break
        if not matched:
            continue
        turn_id = _safe_id(raw_turn.get("id"), "codex_generation_recovery_invalid")
        status = raw_turn.get("status")
        if status not in {"inProgress", "completed", "failed", "interrupted"}:
            raise CodexGenerationError("codex_generation_recovery_invalid")
        return CorrelatedTurn(turn_id, str(status), final_answer_from_turn(raw_turn))
    return None


def project_notification(method: str, params: object) -> GenerationNotification | None:
    if method not in GENERATION_NOTIFICATIONS:
        return None
    payload = _mapping(params, "codex_generation_protocol_error")
    thread_id = _safe_id(payload.get("threadId"), "codex_generation_protocol_error")
    if method in {"turn/started", "turn/completed"}:
        turn = _mapping(payload.get("turn"), "codex_generation_protocol_error")
        turn_id = _safe_id(turn.get("id"), "codex_generation_protocol_error")
        status = turn.get("status")
        if not isinstance(status, str):
            raise CodexGenerationError("codex_generation_protocol_error")
        return GenerationNotification(
            method, thread_id, turn_id, method == "turn/completed"
        )
    if method == "error":
        turn_id = _safe_id(payload.get("turnId"), "codex_generation_protocol_error")
        will_retry = payload.get("willRetry")
        if not isinstance(will_retry, bool):
            raise CodexGenerationError("codex_generation_protocol_error")
        error = _mapping(payload.get("error"), "codex_generation_protocol_error")
        info = error.get("codexErrorInfo")
        safe_info = info if isinstance(info, str) and info in KNOWN_CODEX_ERROR_INFO else "other"
        return GenerationNotification(
            method,
            thread_id,
            turn_id,
            terminal=not will_retry,
            will_retry=will_retry,
            error_info=safe_info,
        )
    turn_id = _safe_id(payload.get("turnId"), "codex_generation_protocol_error")
    usage_raw = _mapping(payload.get("tokenUsage"), "codex_generation_protocol_error")
    last = usage_raw.get("last")
    usage: dict[str, int] = {}
    if isinstance(last, dict):
        aliases = {
            "input_tokens": ("inputTokens", "input_tokens"),
            "output_tokens": ("outputTokens", "output_tokens"),
            "cached_input_tokens": ("cachedInputTokens", "cached_input_tokens"),
            "reasoning_output_tokens": ("reasoningOutputTokens", "reasoning_output_tokens"),
        }
        for output_name, names in aliases.items():
            value = next((last[name] for name in names if name in last), None)
            projected = _bounded_nonnegative_int(value)
            if projected is not None:
                usage[output_name] = projected
    return GenerationNotification(method, thread_id, turn_id, False, usage=usage)


class CodexGenerationProtocol:
    """Strict P2 generation facade over an injected shared App Server transport."""

    def __init__(self, config: CodexGenerationConfig, transport: CodexRpcTransport) -> None:
        self.config = config
        self._transport = transport

    def install_chat_mcp(self, manager):
        self._transport.chat_mcp = manager

    def _require_enabled(self) -> None:
        if not self.config.enabled:
            raise CodexGenerationError("codex_generation_disabled")

    async def _request(self, method: str, params: Mapping[str, object]) -> object:
        self._require_enabled()
        if method not in GENERATION_RPC_METHODS:
            raise CodexGenerationError("codex_generation_protocol_error")
        try:
            return await self._transport.request(method, dict(params))
        except CodexGenerationError:
            raise
        except Exception:
            raise CodexGenerationError("codex_generation_unavailable") from None

    async def qualify(self, model: str | None = None, reasoning_effort: str | None = None,
                      *, pinned_provider: str | None = None) -> ModelSelection:
        require_chatgpt_account(await self._request("account/read", {"refreshToken": False}))
        if model is None and pinned_provider is None:
            return resolve_model(await self._request("model/list", {}), self.config.model_policy)
        from .codex_model_catalog import read_models, valid_effort
        _safe_model(model)
        if pinned_provider is not None and _safe_provider(pinned_provider) == UNRESOLVED_MODEL_PROVIDER:
            raise CodexGenerationError("codex_generation_provider_unavailable")
        try:
            catalog = await read_models(self._request, pinned_model=model if pinned_provider else None)
        except CodexGenerationError:
            raise
        except Exception:
            raise CodexGenerationError("codex_generation_model_unavailable") from None
        row = next((item for item in catalog if item["model"] == model), None)
        if pinned_provider is not None:
            # An existing conversation can outlive its entry in the picker.
            # Keep its exact contract, including an unset effort. The native
            # thread must confirm the binding before any history is injected.
            if reasoning_effort is not None and (not valid_effort(reasoning_effort)
                    or row is not None and reasoning_effort not in row["reasoning_efforts"]):
                raise CodexGenerationError("codex_generation_effort_invalid")
            return ModelSelection(model, reasoning_effort, pinned_provider)
        if row is None:
            raise CodexGenerationError("codex_generation_model_unavailable")
        effort = reasoning_effort if reasoning_effort is not None else row["default_reasoning_effort"]
        if effort is not None and effort not in row["reasoning_efforts"]:
            raise CodexGenerationError("codex_generation_effort_invalid")
        return ModelSelection(model, effort)

    async def start_thread(
        self,
        *,
        api_session: str,
        attempt_id: str,
        persona: str,
        selection: ModelSelection | None = None,
        ephemeral: bool = False,
    ) -> ThreadStartResult:
        if not isinstance(persona, str) or not persona.strip() or len(persona) > 131_072:
            raise CodexGenerationError("codex_generation_persona_invalid")
        selection = await self.qualify() if selection is None else await self.qualify(
            selection.model, selection.reasoning_effort, pinned_provider=selection.pinned_provider
        )
        cwd = deterministic_workspace(self.config.workspace_root, api_session, attempt_id)
        params: dict[str, object] = {
            "model": selection.model,
            "cwd": str(cwd),
            "baseInstructions": persona,
            "ephemeral": ephemeral,
            "historyMode": "paginated",
        }
        if selection.pinned_provider is not None:
            params["modelProvider"] = selection.pinned_provider
        if selection.reasoning_effort is not None:
            params["config"] = {"model_reasoning_effort": selection.reasoning_effort}
        raw = _mapping(
            await self._request("thread/start", params),
            "codex_generation_thread_start_failed",
        )
        thread = _mapping(raw.get("thread"), "codex_generation_thread_start_failed")
        thread_id = _safe_id(thread.get("id"), "codex_generation_thread_start_failed")
        if thread.get("ephemeral") is not ephemeral or thread.get("historyMode") != "paginated":
            raise CodexGenerationError("codex_generation_thread_contract_mismatch")
        response_model = _safe_model(raw.get("model"))
        if response_model != selection.model:
            raise CodexGenerationError("codex_generation_thread_contract_mismatch")
        response_provider = _safe_provider(raw.get("modelProvider"))
        if selection.pinned_provider is not None and (
                response_provider != selection.pinned_provider or
                selection.reasoning_effort is not None and raw.get("reasoningEffort") != selection.reasoning_effort):
            raise CodexGenerationError("codex_generation_thread_contract_mismatch")
        response_cwd = raw.get("cwd")
        if not isinstance(response_cwd, str) or Path(response_cwd) != cwd:
            raise CodexGenerationError("codex_generation_thread_contract_mismatch")
        return ThreadStartResult(
            thread_id=thread_id,
            model=response_model,
            model_provider=response_provider,
            reasoning_effort=selection.reasoning_effort,
            cwd=cwd,
        )

    async def fork_thread(
        self, *, thread_id: str, last_turn_id: str, api_session: str,
        attempt_id: str, model: str, model_provider: str,
        reasoning_effort: str | None, persona: str, ephemeral: bool = False,
    ) -> ThreadStartResult:
        """Copy a completed native prefix without starting a model turn."""
        if not isinstance(persona, str) or not persona.strip() or len(persona) > 131_072:
            raise CodexGenerationError("codex_generation_persona_invalid")
        model = _safe_model(model)
        model_provider = _safe_provider(model_provider)
        cwd = deterministic_workspace(self.config.workspace_root, api_session, attempt_id)
        params = {
            "threadId": _safe_id(thread_id, "codex_generation_thread_invalid"),
            "lastTurnId": _safe_id(last_turn_id, "codex_generation_turn_invalid"),
            "model": model, "modelProvider": model_provider, "cwd": str(cwd),
            "baseInstructions": persona, "ephemeral": ephemeral, "excludeTurns": True,
        }
        if reasoning_effort is not None:
            params["config"] = {"model_reasoning_effort": reasoning_effort}
        raw = _mapping(await self._request("thread/fork", params), "codex_generation_fork_failed")
        thread = _mapping(raw.get("thread"), "codex_generation_fork_failed")
        fork_id = _safe_id(thread.get("id"), "codex_generation_fork_failed")
        if (fork_id == thread_id or thread.get("ephemeral") is not ephemeral
                or thread.get("historyMode") != "paginated" or raw.get("model") != model
                or raw.get("modelProvider") != model_provider or raw.get("cwd") != str(cwd)):
            raise CodexGenerationError("codex_generation_thread_contract_mismatch")
        return ThreadStartResult(fork_id, model, model_provider, reasoning_effort, cwd)

    async def append_text_history(self, thread_id: str, exchanges) -> None:
        """Restore exact public messages on a fresh thread, without starting turns."""
        thread_id = _safe_id(thread_id, "codex_generation_thread_invalid")
        async def inject(items):
            if await self._request("thread/inject_items", {"threadId": thread_id, "items": items}) != {}:
                raise CodexGenerationError("codex_generation_thread_contract_mismatch")

        batch, size = [], 0
        for question, answer in exchanges:
            # A retained answer may no longer have a corresponding prompt.
            pair = []
            if question is not None:
                pair.append({"type": "message", "role": "user",
                             "content": [{"type": "input_text", "text": question}]})
            if answer is not None:
                pair.append({"type": "message", "role": "assistant",
                             "content": [{"type": "output_text", "text": answer}]})
            # Bound both JSONL bytes and container count. Never truncate an exchange.
            cost = len(json.dumps(pair, ensure_ascii=False).encode("utf-8"))
            if batch and (len(batch) >= 120 or size + cost > 512 * 1024):
                await inject(batch)
                batch, size = [], 0
            batch.extend(pair)
            size += cost
        if batch:
            await inject(batch)

    async def append_exchange(self, thread_id: str, question: str, answer: str, *, image_content=()) -> None:
        await self._append_history(thread_id, question, answer=answer, image_content=image_content)

    async def append_user_message(self, thread_id: str, question: str, *, image_content=()) -> None:
        await self._append_history(thread_id, question, image_content=image_content)

    async def _append_history(self, thread_id, question, *, answer=None, image_content=()):
        content = ([{"type": "input_text", "text": question}] if question or not image_content else []) + list(image_content)
        items = [{"type": "message", "role": "user", "content": content}]
        if answer is not None:
            items.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": answer}]})
        if await self._request("thread/inject_items", {"threadId": _safe_id(thread_id, "codex_generation_thread_invalid"),
                                                      "items": items}) != {}:
            raise CodexGenerationError("codex_generation_thread_contract_mismatch")

    async def resume_thread(
        self,
        *,
        thread_id: str,
        model: str,
        model_provider: str,
        reasoning_effort: str | None,
        cwd: Path,
        persona: str,
    ) -> Mapping[str, object]:
        thread_id = _safe_id(thread_id, "codex_generation_thread_invalid")
        model = _safe_model(model)
        model_provider = _safe_provider(model_provider)
        if not isinstance(cwd, Path) or not cwd.is_absolute():
            raise CodexGenerationError("codex_generation_workspace_invalid")
        params: dict[str, object] = {
            "threadId": thread_id,
            "model": model,
            "modelProvider": model_provider,
            "cwd": str(cwd),
            "baseInstructions": persona,
            "excludeTurns": True,
            "initialTurnsPage": {
                "limit": self.config.recovery_turn_page,
                "sortDirection": "desc",
                "itemsView": "summary",
            },
        }
        if reasoning_effort is not None:
            params["config"] = {"model_reasoning_effort": reasoning_effort}
        result = _mapping(
            await self._request("thread/resume", params),
            "codex_generation_thread_resume_failed",
        )
        thread = _mapping(result.get("thread"), "codex_generation_thread_resume_failed")
        if thread.get("id") != thread_id or thread.get("historyMode") != "paginated":
            raise CodexGenerationError("codex_generation_thread_contract_mismatch")
        page = result.get("initialTurnsPage")
        return _mapping(page, "codex_generation_recovery_invalid")

    async def start_turn(
        self,
        *,
        thread_id: str,
        client_message_id: str,
        text: str | ImageMessageInput,
        model: str,
        reasoning_effort: str | None,
    ) -> TurnStartResult:
        thread_id = _safe_id(thread_id, "codex_generation_thread_invalid")
        client_message_id = _safe_id(
            client_message_id, "codex_generation_client_id_invalid"
        )
        input_digest(text)
        params: dict[str, object] = {
            "threadId": thread_id,
            "input": text.wire_items() if isinstance(text, ImageMessageInput) else [{"type": "text", "text": text}],
            "clientUserMessageId": client_message_id,
            "model": _safe_model(model),
            "environments": [],
        }
        if reasoning_effort is not None:
            params["effort"] = reasoning_effort
        raw = _mapping(
            await self._request("turn/start", params),
            "codex_generation_turn_start_failed",
        )
        turn = _mapping(raw.get("turn"), "codex_generation_turn_start_failed")
        turn_id = _safe_id(turn.get("id"), "codex_generation_turn_start_failed")
        status = turn.get("status")
        if status != "inProgress":
            raise CodexGenerationError("codex_generation_turn_contract_mismatch")
        return TurnStartResult(turn_id, status)

    async def steer(self, *, thread_id: str, turn_id: str, request_id: str, text: str) -> None:
        turn_id = _safe_id(turn_id, "codex_generation_turn_invalid")
        input_digest(text)
        result = _mapping(await self._request("turn/steer", {
            "threadId": _safe_id(thread_id, "codex_generation_thread_invalid"),
            "expectedTurnId": turn_id,
            "clientUserMessageId": _safe_id(request_id, "codex_generation_client_id_invalid"),
            "input": [{"type": "text", "text": text}],
        }), "codex_generation_steer_invalid")
        if result.get("turnId") != turn_id:
            raise CodexGenerationError("codex_generation_turn_contract_mismatch")

    async def interrupt(self, *, thread_id: str, turn_id: str) -> None:
        await self._request(
            "turn/interrupt",
            {
                "threadId": _safe_id(thread_id, "codex_generation_thread_invalid"),
                "turnId": _safe_id(turn_id, "codex_generation_turn_invalid"),
            },
        )

    async def unsubscribe(self, *, thread_id: str) -> None:
        await self._request(
            "thread/unsubscribe",
            {"threadId": _safe_id(thread_id, "codex_generation_thread_invalid")},
        )

