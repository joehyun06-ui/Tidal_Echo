"""Production P3 relay entrypoint for mixed API/Codex Web sessions.

This entrypoint keeps the reviewed Codex Web queued-ack/completion integration while
intentionally omitting qualification-era canary admin and recovery routes. Provider
capabilities, authoritative status, ordinary session lifecycle, Telegram/Kelivo,
and other P3 relay behavior remain owned by ``backend.p3_relay_app``.
"""

from __future__ import annotations

import os

from backend import codex_canary_relay_integration
from backend.codex_generation_routes import install_relay as install_generation_routes
from backend import p3_relay_app as bridge
from backend import api_web_generation_relay
from backend import web_elevenlabs
from backend.usage_ledger_entrypoint import install_relay as install_ledger_relay


codex_canary_relay_integration.install(bridge.relay_app)
install_generation_routes(bridge.relay_app)
from backend import codex_wake
codex_wake.install_relay(bridge.relay_app)
api_web_generation_relay.install(bridge.relay_app)
web_elevenlabs.install(bridge.relay_app)
from backend import web_calls
web_calls.install(bridge.relay_app)
from backend.web_session_context_routes import install_relay as install_context
install_context(bridge.relay_app)
from backend.web_context_budget_routes import install_relay as install_budget
install_budget(bridge.relay_app)
from backend.web_context_actions_routes import install_relay as install_context_actions
install_context_actions(bridge.relay_app)
from backend.web_mcp_settings_routes import install as install_mcp_settings
install_mcp_settings(bridge.relay_app)
from backend.web_mcp_chat_routes import install_relay as install_mcp_chat
install_mcp_chat(bridge.relay_app)
from backend.thought_routes import install as install_thoughts
install_thoughts(bridge.relay_app)
from backend.trace_journal import install as install_trace_journal
install_trace_journal(bridge.relay_app)
install_ledger_relay(bridge.relay_app, os.environ)
app = bridge.app

