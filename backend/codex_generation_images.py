"""Bounded, canonical image inputs for the production Codex Web runtime.

Only relay-created local uploads are read. Live turns use LocalImage. A retained
question uses Responses API image content to restore history without a turn.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import stat
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .codex_canary_ingress import CodexCanaryIngressError, _connect_read_only, read_web_message

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGES = 4
# This window only covers the local relay -> job INSERT, never upload,
# worker queueing time or inference. The relay stamps ts on the server.
IMAGE_HANDOFF_WINDOW = dt.timedelta(seconds=60)
_UPLOAD = re.compile(r"^/(?:[A-Za-z0-9_-]+/)*uploads/(att-[A-Za-z0-9_-]{14}\.[A-Za-z0-9]{1,8})$")


@dataclass(frozen=True)
class ImageInput:
    path: Path = field(repr=False)
    sha256: str
    mime: str
    size: int


@dataclass(frozen=True)
class ImageMessageInput:
    text: str = field(repr=False)
    images: tuple[ImageInput, ...]

    def digest(self) -> str:
        if not isinstance(self.text, str) or len(self.text) > 1_048_576 or not 1 <= len(self.images) <= MAX_IMAGES:
            raise CodexCanaryIngressError("codex_generation_input_invalid")
        payload = {"version": 1, "text": self.text, "images": [
            {"name": image.path.name, "sha256": image.sha256, "mime": image.mime, "size": image.size}
            for image in self.images
        ]}
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def wire_items(self) -> list[dict]:
        return ([{"type": "text", "text": self.text}] if self.text else []) + [
            {"type": "localImage", "path": str(image.path)} for image in self.images
        ]


def image_handoff_deadline(saved_at, meta):
    from .continuity_context import web_image_prompt

    if (meta.get("web_deleted") is not None or meta.get("version_copy") or meta.get("branch_origin")
            or meta.get("api_generation_id") or meta.get("provider", "codex") != "codex"
            or not meta.get("client_request_id") or not web_image_prompt(meta)):
        return None
    try:
        stamp = dt.datetime.fromisoformat(saved_at)
        return stamp + IMAGE_HANDOFF_WINDOW if stamp.utcoffset() is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def web_handoff_deadline(saved_at, meta):
    """Bound the local ACK -> enqueue gap, never the duration of generation.

    Plain text uses the real Web send receipt, not a synthetic/history row.
    Images keep their original admission contract.
    """
    if meta.get("attachments"):
        return image_handoff_deadline(saved_at, meta)
    if (meta.get("channel") != "web" or meta.get("source") != "relay"
            or meta.get("provider", "codex") != "codex" or meta.get("api_generation_id")
            or meta.get("web_deleted") is not None or meta.get("version_copy")
            or meta.get("branch_origin") or meta.get("codex_recording")
            or not meta.get("client_request_id")):
        return None
    from .web_send_receipt import request_meta
    from fastapi import HTTPException
    try:
        request_meta(meta)
        stamp = dt.datetime.fromisoformat(saved_at)
        return stamp + IMAGE_HANDOFF_WINDOW if stamp.utcoffset() is not None else None
    except (HTTPException, TypeError, ValueError, OverflowError):
        return None


def admission_deadline(relay_db, mid, sid):
    """Read the accepted Web input's server clock after canonical validation."""
    with closing(_connect_read_only(relay_db)) as conn:
        row = conn.execute("SELECT ts,meta FROM messages WHERE id=?", (mid,)).fetchone()
    if not row:
        raise CodexCanaryIngressError("codex_canary_message_missing")
    meta = json.loads(row["meta"])
    if meta.get("api_session") != sid or meta.get("web_deleted") is not None:
        raise CodexCanaryIngressError("codex_canary_input_contract_changed")
    return web_handoff_deadline(row["ts"], meta)


def _mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 13:
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    raise CodexCanaryIngressError("codex_image_format_unsupported")


def _read_image(attachment: object, upload_dir: Path) -> tuple[ImageInput, bytes]:
    if not isinstance(attachment, dict) or attachment.get("kind") != "image":
        raise CodexCanaryIngressError("codex_image_format_unsupported")
    raw = attachment.get("url")
    if not isinstance(raw, str) or len(raw) > 512:
        raise CodexCanaryIngressError("codex_image_reference_invalid")
    try:
        url = urlsplit(raw)
    except ValueError:
        raise CodexCanaryIngressError("codex_image_reference_invalid") from None
    match = _UPLOAD.fullmatch(url.path)
    if raw != url.path or url.scheme or url.netloc or url.query or url.fragment or not match:
        raise CodexCanaryIngressError("codex_image_reference_invalid")
    path = upload_dir.resolve() / match.group(1)
    try:
        # O_NOFOLLOW rejects symlinks; fstat verifies the opened file, not a
        # client-supplied path. Read one bounded buffer for validation + hashing.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise CodexCanaryIngressError("codex_image_reference_invalid")
            if not 0 < info.st_size <= MAX_IMAGE_BYTES:
                raise CodexCanaryIngressError("codex_image_too_large")
            data = handle.read(MAX_IMAGE_BYTES + 1)
    except OSError:
        raise CodexCanaryIngressError("codex_image_unavailable") from None
    if len(data) != info.st_size:
        raise CodexCanaryIngressError("codex_image_changed")
    mime = _mime(data)
    if attachment.get("mime") != mime or attachment.get("size") != len(data):
        raise CodexCanaryIngressError("codex_image_metadata_invalid")
    return ImageInput(path, hashlib.sha256(data).hexdigest(), mime, len(data)), data


def _image_uploads(attachments, upload_dir: Path):
    if not isinstance(attachments, list) or len(attachments) > MAX_IMAGES:
        raise CodexCanaryIngressError("codex_image_count_invalid")
    for attachment in attachments:
        yield _read_image(attachment, upload_dir)


def validate_image_uploads(attachments, upload_dir: Path) -> None:
    for _ in _image_uploads(attachments, upload_dir):
        pass


def load_history_images(attachments, upload_dir: Path) -> list[dict]:
    return [{"type": "input_image", "detail": "auto",
             "image_url": f"data:{image.mime};base64,{base64.b64encode(data).decode('ascii')}"}
            for image, data in _image_uploads(attachments, upload_dir)]


def load_image_web_message(
    relay_db: str | Path, *, canonical_message_id: int, api_session: str,
    upload_dir: Path, expected_text: str | None = None, expected_digest: str | None = None,
    include_context: bool = False, allow_recording: bool = False,
) -> str | ImageMessageInput:
    text, meta = read_web_message(relay_db, canonical_message_id=canonical_message_id, api_session=api_session)
    if not isinstance(text, str) or len(text) > 1_048_576:
        raise CodexCanaryIngressError("codex_canary_text_invalid")
    if expected_text is not None and text != expected_text:
        raise CodexCanaryIngressError("codex_canary_input_contract_changed")
    attachments = meta.get("attachments") or []
    if not text and not attachments:
        raise CodexCanaryIngressError("codex_canary_text_invalid")
    if allow_recording and meta.get("codex_recording") is True:
        from .web_codex_voice import recording_digest
        from .web_session_fork import ForkError
        try:
            if (meta.get("provider") != "codex" or meta.get("transcribed") is not True or not text.strip()
                    or recording_digest(attachments, upload_dir) != meta.get("recording_sha256")):
                raise CodexCanaryIngressError("codex_recording_invalid")
        except ForkError:
            raise CodexCanaryIngressError("codex_recording_unavailable") from None
        attachments = []  # The recording stays in relay history; Codex receives the confirmed transcript.
    if include_context:
        from .web_session_context import prompt, ContextError
        try:
            background = prompt(meta, relay_db)
        except ContextError:
            raise CodexCanaryIngressError("codex_canary_input_contract_changed") from None
        from .web_message_correction import notes
        notice = notes(relay_db, api_session, canonical_message_id).get(canonical_message_id)
        if notice:
            background = (background + "\n" + notice).strip()
        if background:
            text = background + "\n\n【当前用户消息】\n" + text
    value = ImageMessageInput(text, tuple(image for image, _ in _image_uploads(attachments, upload_dir))) if attachments else text
    digest = value.digest() if isinstance(value, ImageMessageInput) else hashlib.sha256(text.encode()).hexdigest()
    if expected_digest is not None and digest != expected_digest:
        raise CodexCanaryIngressError("codex_canary_input_contract_changed")
    return value
