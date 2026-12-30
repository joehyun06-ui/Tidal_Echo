"""Wake-only Engawa grants. No access to chat plugins, secrets, delivery or scheduling."""

from __future__ import annotations

import asyncio
import json

from . import engawa


class NativeReader:
    def __init__(self, active):
        self.reader = engawa.Reader(active, wake=True)
        self.ready = asyncio.Event()
        self.thread = self.turn = None
        self.pending = set()
        self.calls = set()

    def definitions(self):
        spec = engawa.definition(wake=True)
        return [
            {
                "name": engawa.NAME,
                "type": "function",
                "description": spec["description"],
                "inputSchema": spec["parameters"],
            }
        ]

    def turn_guide(self, params):
        return engawa.WAKE_GUIDE if params.get("threadId") == self.thread else None

    def voice_guide(self, params):
        return None

    def record_thread(self, method, params, result):
        # No persistent tool registration on the ephemeral wake thread.
        pass

    async def handle(self, params):
        fail = engawa._failure("expired")
        cid = params.get("callId")
        if (
            not self.thread
            or params.get("threadId") != self.thread
            or self.reader.closed
            or params.get("namespace") is not None
            or params.get("tool") != engawa.NAME
            or not isinstance(cid, str)
            or not 0 < len(cid) <= 160
            or params.get("supportedResultFormat") not in (None, "structuredContent")
            or set(params)
            - {"threadId", "turnId", "tool", "arguments", "callId", "namespace", "supportedResultFormat"}
            or cid in self.calls
            or self.pending
        ):
            return fail
        task = asyncio.current_task()
        self.pending.add(task)
        try:
            # App Server can deliver a tool request before turn/start resolves.
            await asyncio.wait_for(self.ready.wait(), timeout=3)
            if not self.turn or params.get("turnId") != self.turn or self.reader.closed:
                return fail
            self.calls.add(cid)
            return await self.reader.invoke(params.get("arguments"))
        except TimeoutError:
            return fail
        finally:
            self.pending.discard(task)

    async def close(self):
        self.reader.closed = True
        self.ready.set()
        tasks = tuple(self.pending)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class ApiReader:
    def __init__(self, active):
        self.reader = engawa.Reader(active, wake=True)
        self.stopped = False

    def definitions(self):
        return [engawa.definition(wake=True)] if not self.stopped else []

    async def invoke(self, name, arguments):
        if name != engawa.NAME or self.stopped:
            return json.dumps(engawa._failure())
        value = await self.reader.invoke(arguments)
        if value.get("status") == "expired":
            raise RuntimeError("wake_expired")
        if not value.get("ok") and not (value.get("retry") and value.get("more_images")):
            self.stopped = True
        return json.dumps(value, ensure_ascii=False, allow_nan=False)


class _QuietProvider:
    """Use the worker's model policy and token cap. Never stream wake text to chat."""

    STREAM_OUTPUT = False

    def __init__(self, legacy, config):
        self.legacy = legacy
        self.config = config

    def __getattr__(self, name):
        return getattr(self.legacy, name)

    def _chat_completion_body(self, route, messages, *, stream):
        return self.legacy._chat_completion_body(
            route,
            messages,
            stream=False,
            temperature=self.config.temperature,
            max_tokens=self.config.max_tokens,
        )

    def _responses_body(self, route, messages, *, stream):
        return self.legacy._responses_body(route, messages, stream=False, max_tokens=self.config.max_tokens)


async def decide_api(legacy, messages, config, active, *, selected_route=None):
    from . import api_mcp_model, usage_ledger_capture

    provider = _QuietProvider(legacy, config)
    reader = ApiReader(active)
    guided = [*messages, {"role": "developer", "content": engawa.WAKE_GUIDE}]

    async def discard(_):
        pass

    with usage_ledger_capture.request_deadline(legacy.LOOP_MODEL_TOTAL_TIMEOUT_SECONDS):
        async with asyncio.timeout(legacy.LOOP_MODEL_TOTAL_TIMEOUT_SECONDS):
            for route in ([selected_route] if selected_route else legacy.main_chain()):
                if not await asyncio.to_thread(active):
                    raise RuntimeError("model_failed")
                out = await api_mcp_model.run(
                    provider, route, guided, reader, discard, before_call=lambda: None, terminal_only=True
                )
                if not await asyncio.to_thread(active):
                    raise RuntimeError("wake_expired")
                if out["outcome"] == "route_unsupported":
                    continue
                if out["outcome"] == "tools_unsupported":
                    # Only an explicit rejection before any call or text may fall back.
                    return await legacy.run_model(
                        messages,
                        emit_stream=False,
                        allow_fallback=False,
                        selected_route=route,
                        temperature=config.temperature,
                        max_tokens=config.max_tokens,
                    )
                return out
    return {"outcome": "explicit_failed"}
