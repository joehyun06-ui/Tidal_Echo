"""Native automatic completion remains deferred behind the upstream capability ceiling."""

from collections.abc import Mapping
from enum import StrEnum
from typing import NoReturn


BLOCKED_BY_UPSTREAM_CAPABILITY = "BLOCKED_BY_UPSTREAM_CAPABILITY"
ERROR_CATEGORY = "codex_completion_blocked_by_upstream_capability"


class VersionQualification(StrEnum):
    NOT_QUALIFIED = "NOT_QUALIFIED"
    QUALIFIED_FOR_REVALIDATION = "QUALIFIED_FOR_REVALIDATION"


# AKV ran C1 against each exact version. The default also covers unknown builds.
_VERSION_QUALIFICATIONS = {
    "0.160.0": VersionQualification.NOT_QUALIFIED,
    "0.161.0": VersionQualification.NOT_QUALIFIED,
    "0.171.0": VersionQualification.NOT_QUALIFIED,
    "0.173.0": VersionQualification.NOT_QUALIFIED,
}


def version_qualification(version: str | None) -> VersionQualification:
    return _VERSION_QUALIFICATIONS.get(version, VersionQualification.NOT_QUALIFIED)


class NativeAutomaticCompletionBlocked(RuntimeError):
    def __init__(self, qualification: VersionQualification):
        super().__init__(ERROR_CATEGORY)
        self.category = ERROR_CATEGORY
        self.qualification = qualification


def require_native_automatic_completion(version: str | None = None) -> NoReturn:
    """Qualification permits revalidation only. The current writer gate stays closed."""
    raise NativeAutomaticCompletionBlocked(version_qualification(version))


def is_native_completion_metadata(meta: object) -> bool:
    if not isinstance(meta, Mapping):
        return False
    return (
        meta.get("provider") == "codex"
        or meta.get("source") == "codex_generation"
        or "codex_callback_identity" in meta
        or "client_message_id" in meta
        or any(isinstance(meta.get(key), str) and meta[key].startswith("codex-gen-")
               for key in ("generation_id", "stream_id"))
    )
