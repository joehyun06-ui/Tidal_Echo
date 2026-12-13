"""Trusted server configuration only. Import just the simulated libido drive."""
from datetime import datetime, timezone
import json
import os
from urllib.parse import urlsplit

import httpx


def configured():
    return bool(os.environ.get("GUITING_XINCHAO_ORIGIN") and os.environ.get("GUITING_XINCHAO_TOKEN"))


def snapshot():
    if not configured():
        return None
    try:
        url = urlsplit(os.environ["GUITING_XINCHAO_ORIGIN"])
        if (not url.hostname or url.username is not None or url.password is not None
                or url.query or url.fragment or url.path not in ("", "/")
                or not (url.scheme == "https" or url.scheme == "http" and url.hostname in ("127.0.0.1", "::1"))):
            return None
        headers = {"Authorization": "Bearer " + os.environ["GUITING_XINCHAO_TOKEN"],
                   "Accept-Encoding": "identity"}
        with httpx.stream("GET", url._replace(path="/v1/dashboard/snapshot").geturl(),
                          headers=headers, timeout=4, follow_redirects=False, trust_env=False) as r:
            if r.status_code != 200:
                return None
            raw = bytearray()
            for chunk in r.iter_bytes():
                if len(raw) + len(chunk) > 131072:
                    return None
                raw.extend(chunk)
        data = json.loads(raw)
        if data["system"] != "xinchao-dynamic-mind" or data["schemaVersion"] != 1:
            return None
        date = datetime.fromisoformat(data["generatedAt"].replace("Z", "+00:00"))
        if not date.tzinfo or abs((datetime.now(timezone.utc)-date).total_seconds()) > 300:
            return None
        value, = [d["value"] for d in data["drives"] if d["key"] == "libido"]
        if type(value) in (float, int) and 0 <= value <= 1:
            return int(date.timestamp() * 1000), round(value * 10, 3)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, AttributeError,
            OSError, OverflowError, RecursionError):
        pass
    return None
