"""Offline replay. Input JSONL is an explicit, local, time-ordered set of approved fixtures.
Run python -m backend.trace_calibration < fixture.jsonl. Output contains no text.
"""
import json
import math
import os
import sys
from .trace_state import AXES


def config():
    raw = os.getenv('GUITING_TRACE_THRESHOLDS', '')
    if not raw:
        return None
    try:
        table = json.loads(raw)
        if not isinstance(table, dict) or not set(table) <= set(AXES):
            return None
        for key, lines in table.items():
            if (not isinstance(lines, list) or len(lines) != 4 or
                    not all(type(v) in (float, int) and 0 < v <= 1 for v in lines) or
                    any(x >= y for x, y in zip(lines, lines[1:]))):
                return None
        return table
    except ValueError:
        return None


def summarize(vectors):
    """Report union, not the sum of individual threshold hits. Never auto-apply."""
    table = {}
    issues = {}
    for key, axis in AXES.items():
        samples = [v[key] for v in vectors]
        if len(samples) < 20 or sum(v > 0 for v in samples) < 20:
            issues[key] = 'insufficient'
            continue
        samples.sort()
        lines = [round(samples[min(len(samples) - 1, int((len(samples) - 1) * p))], 6)
               for p in (.88, .986, .9945, .9985)]
        if (any(x >= y for x, y in zip(lines, lines[1:])) or not lines[0] or
                samples[len(samples) * 3 // 4] >= axis.ceiling - axis.home - 1e-5):
            issues[key] = 'flat_or_saturated'
            continue
        table[key] = lines
    union = [sum(any(v[k] >= lines[i] for k, lines in table.items()) for v in vectors) for i in range(4)]
    return {'events': len(vectors), 'thresholds': table, 'issues': issues, 'union': union,
            'ready_for_review':bool(table) and not issues and .005 < union[0] / len(vectors) < .35}


def main():
    from .trace_journal import Row, replay
    rooms = {}
    vectors = []
    for num, line in enumerate(sys.stdin, 1):
        r = json.loads(line)
        bucket = rooms.setdefault(str(r['session']), [])
        stamp = float(r['time'])
        if (not math.isfinite(stamp) or not 0 <= stamp < 4102444800 or
                bucket and stamp < bucket[-1].time or r['kind'] not in ('input', 'reply', 'initiated', 'pulse', 'read', 'withdraw')):
            raise SystemExit(f'Invalid event at line {num}')
        bucket.append(Row(int(r.get('id', num)), stamp, r['kind'], str(r.get('text', ''))[:4000]))
    for rows in rooms.values():
        vectors.extend(replay(rows)[2])
    print(json.dumps(summarize(vectors), sort_keys=True))


if __name__ == '__main__':
    main()
