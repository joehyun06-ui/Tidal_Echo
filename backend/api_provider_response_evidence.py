"""Bounded provider-returned identity for a single completed provider attempt."""

from dataclasses import dataclass, field
import re
import unicodedata


TABLE = "gm02ac_api_provider_response_evidence"
SCHEMA = """CREATE TABLE gm02ac_api_provider_response_evidence (
    message_id INTEGER NOT NULL,
    attempt_index INTEGER NOT NULL CHECK (attempt_index > 0),
    evidence_status TEXT NOT NULL CHECK (evidence_status IN ('absent', 'partial', 'observed', 'invalid', 'conflict')),
    reported_model TEXT,
    provider_response_id TEXT,
    observed_at REAL NOT NULL,
    CHECK (
        (evidence_status = 'observed' AND reported_model IS NOT NULL AND provider_response_id IS NOT NULL)
        OR (evidence_status = 'partial' AND (reported_model IS NULL) <> (provider_response_id IS NULL))
        OR (evidence_status IN ('absent', 'invalid', 'conflict') AND reported_model IS NULL AND provider_response_id IS NULL)
    ),
    PRIMARY KEY (message_id, attempt_index)
)"""

_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}")
_ID_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9]{1,23}[-_:]")
_CREDENTIAL = re.compile(
    r"^(?:bearer\b|basic\s|(?:sk|rk|pk|api[-_]?key|token|secret)[-_:]|gh[pousr]_|github_pat_|"
    r"xox[bpars]-|akia[A-Z0-9]{16}$|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.)", re.IGNORECASE,
)
_URL_PREFIX = re.compile(r"^(?://|www\.|(?:https?|ftp|file|data|mailto|ws|wss|urn):)", re.IGNORECASE)
_RESPONSE_PROGRESS = ("response.created", "response.queued", "response.in_progress")
_MISSING = object()


def bounded_model_name(value):
    # The requested-model contract from AB also admits readable Unicode aliases.
    return (type(value) is str and 1 <= len(value) <= 160 and "://" not in value
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def _response_id(value):
    # Long unlabelled blobs are ambiguous with bearer material.
    return (type(value) is str and _SAFE_ID.fullmatch(value) is not None
            and (len(value) < 48 or _ID_LABEL.match(value) is not None))


@dataclass
class ResponseIdentity:
    """Keep the first safe value per field and sticky anomaly flags."""

    _key: str = field(repr=False)
    _url: str = field(repr=False)
    _model: str | None = None
    _response_id: str | None = None
    _invalid: bool = False
    _conflict: bool = False

    def _safe(self, value, validator):
        if not validator(value):
            return False
        if (value != value.strip() or "://" in value or _URL_PREFIX.match(value)
                or _CREDENTIAL.match(value)
                or any(unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in value)):
            return False
        folded = value.casefold()
        key = self._key.casefold()
        url = self._url.casefold().rstrip("/")
        return folded != key and (len(key) < 8 or key not in folded) and url not in folded

    def observe(self, payload, *, eligible=True):
        raw_model = payload.get("model", _MISSING)
        safe_model = self._safe(raw_model, bounded_model_name)
        if eligible:
            if raw_model is not _MISSING:
                self._accept("_model", raw_model, safe_model)
            if "id" in payload:
                raw_id = payload["id"]
                self._accept("_response_id", raw_id, self._safe(raw_id, _response_id))
        return raw_model if safe_model else None

    def observe_progress(self, event):
        if event.get("type") in _RESPONSE_PROGRESS and isinstance(event.get("response"), dict):
            self.observe(event["response"])

    def _accept(self, field_name, value, safe):
        if not safe:
            self._invalid = True
            return
        previous = getattr(self, field_name)
        if previous is None:
            setattr(self, field_name, value)
        elif previous != value:
            self._conflict = True

    def result(self):
        if self._conflict:
            return "conflict", None, None
        if self._invalid:
            return "invalid", None, None
        if self._model is None and self._response_id is None:
            return "absent", None, None
        status = "observed" if self._model is not None and self._response_id is not None else "partial"
        return status, self._model, self._response_id
