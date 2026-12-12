"""Fail-closed compatibility entry point for legacy Native Codex callbacks."""

from pathlib import Path

from . import codex_completion_ceiling as ceiling


class CodexWebCompletionError(RuntimeError):
    def __init__(self, category: str):
        super().__init__(category)
        self.category = category


def complete_codex_web_generation(
    path: str | Path,
    *,
    callback_identity: str,
    generation_id: str,
    client_message_id: str,
    api_session: str,
    reply_to: str | int,
    text: str,
    ts: str,
    usage: dict[str, int] | None = None,
    finish_reason: str = "completed",
    timeout_seconds: float = 30.0,
    turn_timing: dict | None = None,
) -> dict:
    try:
        ceiling.require_native_automatic_completion()
    except ceiling.NativeAutomaticCompletionBlocked as exc:
        raise CodexWebCompletionError(str(exc)) from None
