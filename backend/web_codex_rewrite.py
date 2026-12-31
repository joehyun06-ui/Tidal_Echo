"""Tool-free rewrites. Only a verified wake may bind an isolated Engawa reader."""
import asyncio
from contextlib import nullcontext, suppress

from .codex_generation_hardening_transport import CodexGenerationHardeningTransport
from .codex_generation_protocol import CodexGenerationError, CodexGenerationProtocol, GENERATION_RPC_METHODS, final_answer_from_turn
from .web_codex_fork import _pin
from .web_session_fork import ForkError


async def generate(runtime, sid, request_id, instruction, passage, *, owned_session=None, wake=False,
                   wake_active=None, receipt=False):
    foundation = runtime.foundation
    if not runtime.generation_enabled:
        raise ForkError("rewrite_unavailable", 503)
    done = asyncio.get_running_loop().create_future()
    thread = turn = final = None

    def receive(method, params):
        nonlocal final
        if thread is None or params.get("threadId") != thread.thread_id:
            return
        if method == "item/completed":
            item = params.get("item")
            if isinstance(item, dict) and item.get("phase") in {"final_answer", "finalAnswer", None}:
                value = final_answer_from_turn({"items": [item]})
                if value is not None:
                    final = (params.get("turnId"), value)
        elif not done.done() and isinstance(params.get("turn"), dict):
            done.set_result(params["turn"])

    # The generation worker already owns this gate and the pinned session.
    # Independent rewrite requests must still acquire it and verify idleness.
    async with (nullcontext() if owned_session is not None else foundation.activity_gate.generation()):
        pin = owned_session if owned_session is not None else _pin(runtime.config.store_path, sid)
        if owned_session is not None and pin.get("api_session") != sid:
            raise ForkError("rewrite_provider_unavailable")
        scope = foundation.runtime.scope(methods=GENERATION_RPC_METHODS,
            notifications=frozenset({"item/completed", "turn/completed"}), handler=receive)
        protocol = CodexGenerationProtocol(foundation.generation.config, CodexGenerationHardeningTransport(scope))
        reader = None
        try:
            if receipt and (owned_session is None or wake):
                raise ForkError("rewrite_provider_unavailable")
            if wake or receipt:
                from .codex_generation_protocol import ModelSelection
                selection = ModelSelection(pin["model"], pin["reasoning_effort"], pin["model_provider"])
            else:
                selection = await protocol.qualify(pin["model"], pin["reasoning_effort"])
            if wake:
                manager = getattr(runtime, "chat_mcp", None)
                if manager and callable(wake_active) and manager.wake_reader is None:
                    from .engawa_wake import NativeReader
                    reader = NativeReader(wake_active)
                    protocol.install_chat_mcp(reader)
                    manager.wake_reader = reader
            thread = await protocol.start_thread(api_session=sid, attempt_id=request_id, persona=instruction,
                                                 selection=selection, ephemeral=True)
            if thread.model_provider != pin["model_provider"]:
                raise ForkError("rewrite_provider_unavailable")
            if reader:
                reader.thread = thread.thread_id
            turn = await protocol.start_turn(thread_id=thread.thread_id, client_message_id=request_id, text=passage,
                                            model=pin["model"], reasoning_effort=pin["reasoning_effort"])
            if reader:
                reader.turn = turn.turn_id
                reader.ready.set()
            result = await done
            error = result.get("error")
            if (request_id.startswith("desk-agent-") and result.get("id") == turn.turn_id
                    and result.get("status") == "failed" and isinstance(error, dict)
                    and error.get("codexErrorInfo") in ("usageLimitExceeded", "rateLimitExceeded")
                    and not final):
                return {"outcome": "rate_limited"}
            if result.get("id") != turn.turn_id or result.get("status") != "completed" or result.get("error"):
                raise ForkError("rewrite_output_incomplete", 422)
            text = final_answer_from_turn(result)
            if text is None and final and final[0] == turn.turn_id:
                text = final[1]
            return {"outcome": "success", "text": text}
        finally:
            if reader:
                manager.wake_reader = None
                await reader.close()
            try:
                async with asyncio.timeout(2):
                    if thread and turn and (not done.done() or done.cancelled()):
                        with suppress(CodexGenerationError):
                            await protocol.interrupt(thread_id=thread.thread_id, turn_id=turn.turn_id)
                    if thread:
                        with suppress(CodexGenerationError):
                            await protocol.unsubscribe(thread_id=thread.thread_id)
            except TimeoutError:
                pass
            finally:
                if (wake or receipt) and thread and getattr(runtime, "progress", None):
                    for key in tuple(runtime.progress.turns):
                        if key[0] == thread.thread_id:
                            runtime.progress.turns.pop(key, None)
                await scope.close()
