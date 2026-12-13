"""Short-lived, extractive Web history cards. Operate on the already scoped
API messages only. No new reads, writes, model calls or cross-window recall.
"""
from __future__ import annotations

import re

# A soft *text character* target. Never charge base64 bytes as text tokens.
HISTORY_CHARS = 32_000
KEEP_RECENT = 4
EDGE = 80
MATCH = 144
MARKER = "\n【中间有省略】\n"


def _anchors(query):
    """Prioritize literal names and quoted phrases, then short CJK runs."""
    query = query[:512]
    values = re.findall(r'[「“《"]([^」”》"\n]{2,48})[」”》"]|([a-zA-Z0-9_-]{4,48})', query)
    keys = [a or b for a, b in values]
    for run in re.findall(r"[\u3400-\u9fff]{4,}", query):
        keys.extend(run[i:i + 4] for i in range(len(run) - 3))
    return tuple(dict.fromkeys(keys))[:24]


def _excerpt(text, keys):
    # Retain the original speaker and chronological order. All visible spans
    # are verbatim; a match can bring back one otherwise omitted middle span.
    spans = [text[:EDGE]]
    for key in keys:
        index = text.find(key, EDGE, len(text) - EDGE)
        if index >= 0:
            start = max(EDGE, min(index - 48, len(text) - EDGE - MATCH))
            spans.append(text[start:start + MATCH])
            break
    spans.append(text[-EDGE:])
    return MARKER.join(spans)


def roll_history(messages, count, query):
    """Replace only older, oversized plain text. Never touch a handoff or image."""
    if count <= KEEP_RECENT or len(messages) < count + 2 or messages[0].get("role") != "system":
        return 0
    history = messages[1:count + 1]
    if any(item.get("role") not in ("user", "assistant") for item in history):
        return 0
    size = sum(len(m["content"]) for m in history if isinstance(m["content"], str))
    if size <= HISTORY_CHARS:
        return 0
    keys = _anchors(query)
    changed = 0
    for i, message in enumerate(history[:-KEEP_RECENT], 1):
        text = message["content"]
        if not isinstance(text, str) or len(text) <= 2 * EDGE + MATCH + 2 * len(MARKER):
            continue
        shorter = _excerpt(text, keys)
        messages[i] = {**message, "content": shorter}
        size -= len(text) - len(shorter)
        changed += 1
        if size <= HISTORY_CHARS:
            break
    return changed
