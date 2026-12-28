"""Pinned Codex 0.160.0 generation hardening at the transport boundary.

The deny-list mirrors OpenAI Codex's own temporary structured thread profile for
0.160.0. Keeping the rewrite at the scoped-transport boundary means even a caller
that accidentally omits one of these settings cannot widen the companion thread.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from .codex_app_server_shared_transport import CodexScopedTransport, CodexTransportError


OFFICIAL_0160_DENY_CONFIG: Mapping[str, object] = {
    "features.apps": False,
    "features.code_mode": False,
    "features.code_mode_only": False,
    "features.context_management": False,
    "features.current_time_reminder": False,
    "features.deferred_executor": False,
    "features.enable_fanout": False,
    "features.goals": False,
    "features.hooks": False,
    "features.image_generation": False,
    "features.memories": False,
    "features.multi_agent": False,
    "features.multi_agent_v2": False,
    "features.plugins": False,
    "features.request_permissions_tool": False,
    "features.shell_snapshot": False,
    "features.shell_tool": False,
    "features.standalone_web_search": False,
    "features.token_budget": False,
    "features.tool_suggest": False,
    "features.unified_exec": False,
    "features.view_image": False,
    "cloud.skills.enabled": False,
    "skills.include_instructions": False,
    "token_budget.use_history_notes_extension": False,
    "tools.experimental_request_user_input.enabled": False,
    "tools.update_plan.enabled": False,
    "web_search": "disabled",
    "default_permissions": ":read-only",
}

_MCP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$")
_MCP_DOTTED = re.compile(r"^mcp_servers\.([A-Za-z0-9][A-Za-z0-9._:-]{0,159})\.enabled$")
_MAX_MCP_SERVERS = 128


def _effective_mcp_server_names(result: object) -> set[str]:
    """Project only MCP names from raw JSON-RPC or older SDK fixtures."""
    if not isinstance(result, dict):
        raise CodexTransportError("codex_app_server_protocol_error")
    config = result.get("config")
    if not isinstance(config, dict):
        raise CodexTransportError("codex_app_server_protocol_error")
    additional = config.get("additional")
    if additional is None:
        additional = {}
    if not isinstance(additional, dict):
        raise CodexTransportError("codex_app_server_protocol_error")
    names: set[str] = set()
    # Raw JSON-RPC flattens Config.additional. Also accept older SDK fixtures.
    for raw_mcp in (config.get("mcp_servers", {}), additional.get("mcp_servers", {})):
        if raw_mcp is None:
            continue
        if not isinstance(raw_mcp, dict) or len(raw_mcp) > _MAX_MCP_SERVERS:
            raise CodexTransportError("codex_app_server_protocol_error")
        for name in raw_mcp:
            if not isinstance(name, str) or _MCP_NAME.fullmatch(name) is None:
                raise CodexTransportError("codex_app_server_protocol_error")
            names.add(name)
    if len(names) > _MAX_MCP_SERVERS:
        raise CodexTransportError("codex_app_server_protocol_error")
    return names


class CodexGenerationHardeningTransport:
    """Generation-only scoped transport that force-applies the 0.160.0 isolation profile."""

    def __init__(self, transport: CodexScopedTransport) -> None:
        self._transport = transport
        self.chat_mcp = None

    async def request(self, method: str, params: Mapping[str, object]) -> object:
        if method == "turn/start" and self.chat_mcp:
            # Application-owned routing only. No names or user content enter
            # this channel, and the original message digest stays unchanged.
            guide = self.chat_mcp.turn_guide(params)
            voice = self.chat_mcp.voice_guide(params)
            context = {}
            if guide:
                context["guiting_remarks"] = {"kind": "application", "value": guide}
            if voice:
                context["guiting_voice"] = {"kind": "application", "value": voice}
            if context:
                params = {**params, "additionalContext": context}
        if method not in {"thread/start", "thread/resume", "thread/fork"}:
            return await self._transport.request(method, params)
        rewritten = dict(params)
        cwd = rewritten.get("cwd")
        if (
            not isinstance(cwd, str)
            or not cwd
            or "\x00" in cwd
            or not Path(cwd).is_absolute()
        ):
            raise CodexTransportError("codex_app_server_protocol_error")
        supplied_config = rewritten.get("config")
        if supplied_config is not None and not isinstance(supplied_config, dict):
            raise CodexTransportError("codex_app_server_protocol_error")
        mcp_names = _effective_mcp_server_names(
            await self._transport.request(
                "config/read",
                {"includeLayers": False, "cwd": cwd},
            )
        )
        if isinstance(supplied_config, dict):
            raw_mcp = supplied_config.get("mcp_servers")
            if isinstance(raw_mcp, dict):
                for name in raw_mcp:
                    if isinstance(name, str) and _MCP_NAME.fullmatch(name) is not None:
                        mcp_names.add(name)
            for key, value in supplied_config.items():
                if value is not False or not isinstance(key, str):
                    continue
                match = _MCP_DOTTED.fullmatch(key)
                if match is not None:
                    mcp_names.add(match.group(1))
        if len(mcp_names) > _MAX_MCP_SERVERS:
            raise CodexTransportError("codex_app_server_protocol_error")
        hardened = dict(OFFICIAL_0160_DENY_CONFIG)
        # 0.177.4 may ignore resume overrides on a subscribed thread. The
        # worker owns an idle session under the generation gate. Drop a stale
        # subscription (e.g. after interruption) before rejoining that session.
        manager = self.chat_mcp
        job = getattr(manager, "active", None)
        web = getattr(manager, "web", None)
        resume = (job and method == "thread/resume" and params.get("threadId")
                  and params["threadId"] == getattr(manager, "parent", None))
        if resume:
            detached = await self._transport.request("thread/unsubscribe", {"threadId": params["threadId"]})
            if not isinstance(detached, dict) or detached.get("status") not in ("notLoaded", "notSubscribed", "unsubscribed"):
                raise CodexTransportError("codex_app_server_protocol_error")
        scoped = False
        if job and web and not manager.stopping and job.get("api_session") == web.sid and job.get("canonical_message_id") == web.mid:
            suffix = Path(cwd).parts[-3:]
            child = (method in ("thread/start", "thread/fork") and rewritten.get("ephemeral") is True
                     and suffix == ("sessions", web.sid, "joint"))
            fresh = (method == "thread/start" and rewritten.get("ephemeral") is False and
                     suffix == ("sessions", web.sid, f"attempt-{job['id']}-{job['attempt_count']}"))
            scoped = bool(child or fresh or resume)
            if scoped and web.native:
                hardened["web_search"] = "live"
        if isinstance(supplied_config, dict) and "model_reasoning_effort" in supplied_config:
            effort = supplied_config["model_reasoning_effort"]
            if not isinstance(effort, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,31}", effort) is None:
                raise CodexTransportError("codex_app_server_protocol_error")
            hardened["model_reasoning_effort"] = effort
        hardened["mcp_servers"] = {
            name: {"enabled": False} for name in sorted(mcp_names)
        }
        rewritten["config"] = hardened
        if method != "thread/fork":
            rewritten["runtimeWorkspaceRoots"] = []
        rewritten["approvalPolicy"] = "never"
        rewritten.pop("permissions", None)
        rewritten["sandbox"] = "read-only"
        if method == "thread/start":
            rewritten["environments"] = []
            rewritten["dynamicTools"] = self.chat_mcp.definitions() if self.chat_mcp else []
            rewritten["selectedCapabilityRoots"] = []
            rewritten["experimentalRawEvents"] = False
        else:
            rewritten.pop("environments", None)
        result = await self._transport.request(method, rewritten)
        if (not isinstance(result, dict) or not isinstance(result.get("sandbox"), dict)
                or result["sandbox"].get("type") != "readOnly"
                or result.get("approvalPolicy") != "never"):
            raise CodexTransportError("codex_app_server_protocol_error")
        if scoped:
            thread = result.get("thread")
            if (not isinstance(thread, dict) or not thread.get("id") or
                    (not resume and thread.get("ephemeral") is not child) or
                    (resume and thread["id"] != params["threadId"])):
                raise CodexTransportError("codex_app_server_protocol_error")
            web.thread = thread["id"]
        if self.chat_mcp:
            self.chat_mcp.record_thread(method, params, result)
        return result

