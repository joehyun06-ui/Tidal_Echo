"""Canonical request identity and SQL evidence for GM-02AA Web sends."""
from dataclasses import dataclass
import hashlib
import json

from .session_lifecycle_commands import _id
from .web_send_receipt import request_meta

VERSION = 1
MAX_BODY_BYTES = 512 * 1024
TABLE = "gm02aa_api_admission_receipts"
RECEIPT_SQL = """CREATE TABLE gm02aa_api_admission_receipts (
    request_id TEXT PRIMARY KEY NOT NULL,
    request_sha TEXT NOT NULL,
    session_id TEXT NOT NULL,
    message_id INTEGER NOT NULL UNIQUE,
    generation_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    version INTEGER NOT NULL
)"""
OPTIONAL_META = ("client_timezone", "client_request_id")
WEB_SOURCE = {"direction": "in", "kind": "user", "channel": "web", "source": "relay"}


def request_sha(text, meta):
    body = {
        "version": VERSION,
        "api_session": meta["api_session"],
        "text": text,
        "attachments": meta["attachments"],
        **{key: meta[key] for key in OPTIONAL_META if key in meta},
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class Admission:
    request_id: str
    session_id: str
    text: str
    attachments: list
    correlation: dict

    @classmethod
    def from_body(cls, request_id, body, *, max_text):
        fields = {"text", "attachments", "api_session", "session_id", "timezone", "client_request_id"}
        if type(body) is not dict or body.keys() - fields:
            raise ValueError("invalid_request")
        sid = _id(body.get("api_session"))
        if "session_id" in body and body["session_id"] != sid:
            raise ValueError("invalid_request")
        text = body.get("text", "")
        attachments = body.get("attachments", [])
        if type(text) is not str or len(text) > max_text or type(attachments) is not list:
            raise ValueError("invalid_request")
        text = text.strip()
        if not text and not attachments:
            raise ValueError("invalid_request")
        correlation = request_meta(body)
        if "timezone" in body:
            value = body["timezone"]
            if type(value) is not str or len(value) > 80 or any(ord(char) < 32 for char in value):
                raise ValueError("invalid_request")
            correlation["client_timezone"] = value
        result = cls(_id(request_id), sid, text, attachments, correlation)
        # Validate canonical UTF-8 and JSON before any storage work.
        result.sha
        return result

    def metadata(self):
        return {"user": "human", "channel": "web", "source": "relay",
                "api_session": self.session_id, "attachments": self.attachments, **self.correlation}

    @property
    def sha(self):
        return request_sha(self.text, self.metadata())
