"""Run only the bundled drawing program with a small, validated scene."""
import json
import os
from pathlib import Path
import subprocess
import sys

from .pencil_scene import STYLES, validate
from .web_worlds import Error, check

HERE = Path(__file__).resolve().parent
LIMIT = 1024 * 1024


def render(scene_bytes, style, seed, *, timeout=24):
    # Strictly fixed command, no shell, inherited credentials, model code,
    # file/URL parameters or access to the original photo.
    request = json.dumps({"style":style, "seed":seed, "scene":json.loads(scene_bytes)},
                         separators=(",", ":"), ensure_ascii=False).encode()
    env = {"LANG": "C.UTF-8"}
    if sys.platform == "linux":
        env["LD_LIBRARY_PATH"] = str(Path(sys.base_prefix) / "lib")
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(HERE / "pencil_render.py")],
            env=env, cwd=HERE, input=request, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=timeout, check=True,
        )
    except subprocess.SubprocessError:
        raise Error("drawing_failed", 503) from None
    data = result.stdout
    check(2000 < len(data) <= LIMIT and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"),
          "drawing_failed", 503)
    return data


def preflight():
    """Check both brushes and the CJK font on the deployed host, without a chat or files."""
    try:
        sample = validate({"style": "both", "caption": "月",
                           "layers": [{"kind": "moon", "x": 50, "y": 45, "size": 18}]})
        wax, ink = (render(sample, style, 1, timeout=6) for style in STYLES)
        check(wax != ink, "brushes_identical", 503)
    except (OSError, ValueError, subprocess.SubprocessError):
        # Optional feature. A drawing problem must never stop ordinary chat.
        print("pencil_case status=unavailable", flush=True)
        return False
    print("pencil_case status=ready brushes=crayon,penwash", flush=True)
    return True
