"""Explicit legacy ingress fence for the Codex session model writer."""

from dataclasses import dataclass
from typing import ClassVar

from fastapi.responses import JSONResponse

_STATE = "gm02_native_model_ingress_fence"


@dataclass(frozen=True)
class NativeModelIngressFence:
    version: ClassVar[str] = "native-candidate-cutover-v1"
    enabled: bool = False

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise TypeError("explicit boolean native ingress fence required")


def install(app, fence):
    if type(fence) is not NativeModelIngressFence:
        raise TypeError("explicit NativeModelIngressFence required")
    setattr(app.state, _STATE, fence)


def rejection(request):
    fence = getattr(request.app.state, _STATE, None)
    if fence is not None and fence.enabled:
        return JSONResponse({"ok": False, "error": "gm02_candidate_required"}, status_code=409,
                            headers={"Cache-Control": "no-store"})
