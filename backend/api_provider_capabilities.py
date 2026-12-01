"""Server-owned contracts for exact upstream inference endpoints."""

from dataclasses import dataclass, field
from datetime import date
import re
from typing import Literal
from urllib.parse import urlsplit


_PROTOCOL_PATH = {"chat": "/chat/completions", "responses": "/responses"}
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_BASE_PATH = re.compile(r"(?:/[A-Za-z0-9._~-]+)*")
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}")
_NON_DEDUPE_HEADERS = frozenset({
    "authorization", "content-type", "request-id", "x-request-id",
    "x-client-request-id", "cf-ray", "traceparent", "tracestate",
})
_PLACEHOLDERS = frozenset({"unknown", "unverified", "tbd", "n/a"})


def _normalize_base(value: str) -> str:
    if (type(value) is not str or not value or len(value) > 2048
            or any(not 33 <= ord(char) <= 126 for char in value)
            or any(char in value for char in "?#\\*")):
        raise ValueError("invalid inference base endpoint")
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
    except ValueError:
        raise ValueError("invalid inference base endpoint") from None
    path = url.path.rstrip("/")
    if (url.scheme != "https" or not host or len(host) > 253 or url.username is not None
            or url.netloc.endswith(":") or "[" in url.netloc or port == 0
            or any(not _DNS_LABEL.fullmatch(label) for label in host.split("."))
            or not _BASE_PATH.fullmatch(path)
            or any(segment in {".", ".."} for segment in path.split("/"))):
        raise ValueError("invalid inference base endpoint")
    authority = host if port in (None, 443) else f"{host}:{port}"
    return f"https://{authority}{path}"


def _require_text(value: str) -> None:
    if (type(value) is not str or not value.strip() or len(value) > 1024
            or value.strip().casefold() in _PLACEHOLDERS
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("incomplete inference idempotency contract")


@dataclass(frozen=True, slots=True)
class ProviderInferenceCapability:
    """An explicit, reviewed idempotency contract supplied by trusted code.

    Validation checks completeness and endpoint form. The caller owns the
    authoritative evidence review and its binding to the exact endpoint.
    """

    provider_id: str
    base_endpoint: str
    protocol: Literal["chat", "responses"]
    endpoint_path: str
    method: Literal["POST"]
    revision: str
    evidence_source: Literal["provider_documentation", "provider_agreement"]
    evidence_reference: str
    checked_at: date
    header_name: str
    key_format: str
    key_min_length: int
    key_max_length: int
    scope: str
    retention_seconds: int
    same_request_replay: str
    changed_body_behavior: str
    in_flight_behavior: str
    lost_response_retry: str
    response_conflict_semantics: str
    streaming_applicable: bool
    idempotency_status: Literal["verified"] = field(default="verified", init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_endpoint", _normalize_base(self.base_endpoint))
        if (type(self.protocol) is not str or self.protocol not in _PROTOCOL_PATH
                or type(self.endpoint_path) is not str or self.endpoint_path != _PROTOCOL_PATH[self.protocol]
                or type(self.method) is not str or self.method != "POST"):
            raise ValueError("invalid inference endpoint contract")
        if (type(self.evidence_source) is not str
                or self.evidence_source not in ("provider_documentation", "provider_agreement")
                or type(self.checked_at) is not date):
            raise ValueError("missing authoritative inference contract evidence")
        for value in (
            self.provider_id, self.revision, self.evidence_reference, self.key_format, self.scope,
            self.same_request_replay, self.changed_body_behavior, self.in_flight_behavior,
            self.lost_response_retry, self.response_conflict_semantics,
        ):
            _require_text(value)
        if (type(self.header_name) is not str or not _HEADER_NAME.fullmatch(self.header_name)
                or self.header_name.lower() in _NON_DEDUPE_HEADERS):
            raise ValueError("invalid inference idempotency header")
        if (type(self.key_min_length) is not int or type(self.key_max_length) is not int
                or not 1 <= self.key_min_length <= self.key_max_length
                or type(self.retention_seconds) is not int or self.retention_seconds <= 0
                or type(self.streaming_applicable) is not bool):
            raise ValueError("invalid inference idempotency limits")


@dataclass(frozen=True, slots=True)
class InferenceCapabilityStatus:
    idempotency: Literal["unverified", "verified"]
    safe_retry_uncertain: Literal[False] = field(default=False, init=False)


# No current route has a reviewed authoritative inference contract.
_TRUSTED_CONTRACTS: tuple[ProviderInferenceCapability, ...] = ()
_UNVERIFIED = InferenceCapabilityStatus("unverified")
_VERIFIED = InferenceCapabilityStatus("verified")


def provider_inference_capability(
    base_endpoint: str,
    protocol: str,
    *,
    streaming: bool,
    trusted_contracts: tuple[ProviderInferenceCapability, ...] = _TRUSTED_CONTRACTS,
) -> InferenceCapabilityStatus:
    """Inspect trusted static contracts without changing request or retry behavior."""
    if type(protocol) is not str or protocol not in _PROTOCOL_PATH or type(streaming) is not bool:
        return _UNVERIFIED
    try:
        base = _normalize_base(base_endpoint)
    except ValueError:
        return _UNVERIFIED
    matches = [
        contract for contract in trusted_contracts
        if type(contract) is ProviderInferenceCapability
        and (contract.base_endpoint, contract.protocol, contract.endpoint_path, contract.method)
        == (base, protocol, _PROTOCOL_PATH[protocol], "POST")
    ]
    if len(matches) == 1 and (not streaming or matches[0].streaming_applicable):
        return _VERIFIED
    return _UNVERIFIED
