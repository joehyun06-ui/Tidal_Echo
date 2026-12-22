"""Restore the text Codex received while retaining the relay recording for playback."""
import hashlib
import json
import os
import re
import stat

from .web_session_context import ContextError, META_KEY, prompt
from .web_session_fork import ForkError

_RECORDING = re.compile(r"/(?:[A-Za-z0-9_-]+/)*uploads/((?:voice|att)-[A-Za-z0-9_-]{14}\.[A-Za-z0-9]{1,8})")
DIGEST_KEY = "voice_input_sha256"


def is_voice(row, meta):
    if row["direction"] != "in":
        return False
    if row["kind"] == "voice" or meta.get("voice") is True:
        return True
    attachments = meta.get("attachments")
    return isinstance(attachments, list) and any(
        isinstance(item, dict) and item.get("kind") == "audio" for item in attachments)


def copy_metadata(meta, digest):
    result = {key: meta[key] for key in ("voice", "transcribed", "recording_sha256", META_KEY) if key in meta}
    if digest:
        result[DIGEST_KEY] = digest
    return result


def previous_copy_metadata(relay, jobs, question, meta, turn_id):
    """Older forks kept the bound native turn and recording, but dropped ASR metadata."""
    originals = jobs.execute(
        "SELECT api_session,canonical_message_id,input_digest FROM codex_generation_jobs "
        "WHERE status='completed' AND turn_id=? LIMIT 2", (turn_id,)).fetchall()
    if len(originals) != 1:
        return {}
    job = originals[0]
    source = relay.execute(
        "SELECT text,meta FROM messages WHERE id=? AND direction='in' AND json_extract(meta,'$.api_session')=? "
        "AND json_extract(meta,'$.web_deleted') IS NULL", (job["canonical_message_id"], job["api_session"])).fetchone()
    if source is None or source["text"] != question["text"]:
        return {}
    original = json.loads(source["meta"])
    if original.get("attachments") != meta.get("attachments"):
        return {}
    return copy_metadata(original, job["input_digest"])


def recording_digest(attachments, upload_dir):
    error = ForkError("rewrite_voice_recording_unavailable")
    if not isinstance(attachments, list) or len(attachments) != 1 or upload_dir is None:
        raise error
    item = attachments[0]
    if not isinstance(item, dict) or item.get("kind") != "audio" or not isinstance(item.get("mime"), str):
        raise error
    url, size = item.get("url"), item.get("size")
    match = _RECORDING.fullmatch(url) if isinstance(url, str) and len(url) <= 512 else None
    if not match or not item["mime"].startswith("audio/") or type(size) is not int or size <= 0:
        raise error
    try:
        fd = os.open(upload_dir / match[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as recording:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise error
            digest = hashlib.sha256()
            remaining = size
            while remaining:
                chunk = recording.read(min(65536, remaining))
                if not chunk:
                    raise error
                digest.update(chunk)
                remaining -= len(chunk)
            if recording.read(1):
                raise error
            return digest.hexdigest()
    except OSError:
        raise error from None


def verified_recording(row, meta, digest, upload_dir, core_db=None):
    """Return the original model input, its transcript and the verified audio digest."""
    error = ForkError("rewrite_voice_transcript_unavailable")
    text = row["text"]
    if not digest or not text.strip() or meta.get("transcribed") is not True:
        raise error
    # Only accept the exact original generation input, including a saved
    # per-turn context if present. The recorder may add a display-only mic.
    bare = text.removeprefix("🎤 ")
    if not bare.strip():
        raise error
    try:
        background = prompt(meta, core_db)
    except ContextError:
        raise error from None
    prefixes = ("", background + "\n\n【当前用户消息】\n") if background else ("",)
    for prefix in prefixes:
        for candidate in (bare, text):
            value = prefix + candidate
            if hashlib.sha256(value.encode()).hexdigest() == digest:
                actual = recording_digest(meta.get("attachments"), upload_dir)
                if meta.get("recording_sha256", actual) != actual:
                    raise ForkError("rewrite_voice_recording_unavailable")
                return value, candidate, actual
    raise error


def history_text(row, meta, digest, upload_dir, core_db=None):
    return verified_recording(row, meta, digest, upload_dir, core_db)[0]


def attachment_hash(attachment):
    return hashlib.sha256(json.dumps(attachment, sort_keys=True).encode()).hexdigest()


def recording_for_resend(question, evidence, upload_dir, mode, core_db=None):
    """Bind only this recording to a fork. Receipts contain no audio or transcript."""
    meta = {**json.loads(question["meta"]), **evidence}
    _, transcript, digest = verified_recording(question, meta, evidence.get(DIGEST_KEY), upload_dir, core_db)
    recording = {"sha256": digest, "attachment_hash": attachment_hash(meta["attachments"][0])}
    if mode == "regenerate":
        recording["transcript_hash"] = hashlib.sha256(transcript.strip().encode()).hexdigest()
    return recording
