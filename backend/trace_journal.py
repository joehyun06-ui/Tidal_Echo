"""Branch-local replay of visible events. No model outputs, drafts or trace prose are journaled."""
import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
import sqlite3
import time

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from .thought_store import connect
from . import trace_preferences
from .trace_state import State
from .trace_events import step, after_reply, public_history


def enabled():
    return os.getenv('GUITING_INNER_TRACE', '1') != '0' and os.getenv('GUITING_TRACE_ENGINE') == 'full'


def install_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS trace_observations(
        mid INTEGER PRIMARY KEY,sid TEXT NOT NULL,stamp REAL NOT NULL,digest TEXT NOT NULL,
        extra TEXT NOT NULL,sensing TEXT NOT NULL,writing TEXT NOT NULL,level TEXT NOT NULL,
        elapsed_ms INTEGER NOT NULL,snapshot TEXT NOT NULL)""")
    db.execute('CREATE INDEX IF NOT EXISTS trace_scope ON trace_observations(sid,mid)')
    db.execute("""CREATE TABLE IF NOT EXISTS trace_activity(
        mid INTEGER NOT NULL,sid TEXT NOT NULL,kind TEXT NOT NULL,bucket INTEGER NOT NULL,
        stamp REAL NOT NULL, PRIMARY KEY(mid,sid,kind,bucket))""")
    db.execute('CREATE INDEX IF NOT EXISTS trace_time ON trace_activity(sid,stamp)')
    for action, guard in [('DELETE', ''), ('UPDATE OF text,kind,meta', """WHEN OLD.text IS NOT NEW.text OR OLD.kind IS NOT NEW.kind OR
         json_extract(NEW.meta,'$.web_deleted') IS NOT NULL OR
         json_extract(NEW.meta,'$.api_session') IS NOT json_extract(OLD.meta,'$.api_session')""")]:
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS trace_clear_{action.split()[0]}
            AFTER {action} ON messages {guard} BEGIN
            DELETE FROM trace_observations WHERE mid>=OLD.id AND sid=json_extract(OLD.meta,'$.api_session');
            DELETE FROM trace_activity WHERE mid=OLD.id;
            END""")


def seconds(value):
    try:
        if isinstance(value, (int, float)) or str(value).replace('.', '', 1).isdigit():
            return float(value)
        date = datetime.fromisoformat(str(value))
        return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0.


@dataclass
class Row:
    mid: int
    time: float
    kind: str
    text: str = ''
    failed: bool = False
    extra: tuple = ()
    digest: str = ''
    writing: str | None = None
    cadence: str = "natural"


def load(path, sid, mid, *, at=None):
    with connect(path) as db:
        install_tables(db)
        db.execute('BEGIN')
        rows = db.execute("""SELECT id,ts,direction,kind,substr(text,1,4000) AS text,
            json_extract(meta,'$.reply_to') AS parent, (json_extract(meta,'$.autonomous')=1 AND json_extract(meta,'$.source')='autonomous_wake') AS initiated
            FROM messages WHERE id<=? AND json_extract(meta,'$.api_session')=?
            AND json_extract(meta,'$.web_deleted') IS NULL
            AND json_extract(meta,'$.private') IS NULL AND json_extract(meta,'$.whisper') IS NULL
            AND json_extract(meta,'$.sensitive') IS NULL AND json_extract(meta,'$.ephemeral') IS NULL
            AND (json_extract(meta,'$.channel')='web'
                OR (json_extract(meta,'$.source')='web_fork' AND json_extract(meta,'$.version_copy')=1)
                OR (direction='out' AND json_extract(meta,'$.source')='autonomous_wake' AND json_extract(meta,'$.autonomous')=1))
            AND ((direction='in' AND kind IN ('user','voice')) OR
                 (direction='out' AND kind='reply' AND coalesce(json_extract(meta,'$.finish_reason'),'completed')='completed'))
            ORDER BY id DESC LIMIT 256""", (mid, sid)).fetchall()
        if not rows or rows[0]['id'] != mid or (at is None and rows[0]['direction'] != 'in'):
            return []
        known = {r['id'] for r in rows}
        floor = rows[-1]['id']
        observations = {r['mid']: r for r in db.execute(
            'SELECT mid,digest,extra,writing FROM trace_observations WHERE sid=? AND mid BETWEEN ? AND ?', (sid, floor, mid))}
        failed = set()
        for table in ('web_mcp_actions', 'web_mcp_codex_actions'):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                failed.update(r[0] for r in db.execute(f"""SELECT message_id FROM {table} WHERE session_id=?
                    AND message_id BETWEEN ? AND ? AND status IN ('failed','unknown')""", (sid, floor, mid)))
        events = []
        for r in reversed(rows):
            item = observations.get(r['id'])
            own = r['direction'] == 'in'
            if not own and r['parent'] and (not str(r['parent']).isdecimal() or int(r['parent']) not in known):
                continue
            kind = 'input' if own else 'initiated' if r['initiated'] and not r['parent'] else 'reply'
            events.append(Row(r['id'], seconds(r['ts']), kind, r['text'] if own else public_history(r['text']),
                              not own and int(r['parent'] or 0) in failed,
                              tuple(json.loads(item['extra'])) if item else (), item['digest'] if item else '',
                              item['writing'] if item else 'unrecorded'))
        if at is None:
            events[-1].cadence = trace_preferences.current(db)["mode"]
        for r in db.execute("""SELECT mid,stamp,kind FROM trace_activity WHERE sid=? AND mid>=? AND mid<?
                AND stamp<=? ORDER BY stamp DESC LIMIT 512""", (sid, floor, mid + int(at is not None), at or events[-1].time)):
            if r['mid'] in known:
                events.append(Row(r['mid'], r['stamp'], r['kind']))
        ordered = sorted(events, key=lambda e:(e.time, e.mid))
    return ordered if ordered and (at is not None or ordered[-1].mid == mid) else []


def fingerprint(lines):
    return hashlib.sha256(json.dumps([(e.mid, e.text) for e in lines[-4:]], ensure_ascii=False).encode()).hexdigest()


def replay(events, observed=None, thresholds=None):
    state = State()
    context = []
    distance = 999
    plans = []
    scores = []
    last_human = last_initiated = None
    prior_input = ''
    seen = False
    for item in events:
        now = item.time
        if item.kind == 'input':
            if last_human is not None and now - last_human >= 1800 and not state.silence:
                state.advance(now - .01, online=False)
                state.quiet_event('away', now)
            if seen and last_initiated and now - seen >= 600:
                state.quiet_event('read', now, initiated=True, seen=True)
            distance += 1
            previous = [line.text for line in context[-4:]]
            context.append(item)
            supplement = observed if item is events[-1] and observed is not None else (
                item.extra if item.digest and item.digest == fingerprint(context) else ())
            p = step(state, item.mid, item.text, now, previous, supplement, last_light=distance, thresholds=thresholds, prior_input=prior_input)
            # A missed piece is not a displayed piece. A later user turn may
            # qualify on its own, without ever retrying the original call.
            prior_input = '' if item.writing in ('timeout', 'empty', 'invalid') else item.text
            if p.call and p.level == 'quiet' and item.writing in (None, 'valid'):
                distance = 0
            plans.append(p)
            scores.append(state.scores())
            last_human = now
            last_initiated = None
            seen = False
        elif item.kind in ('reply', 'initiated'):
            context.append(item)
            state.advance(now, online=False)
            after_reply(state, item.text, now, failed_tool=item.failed)
            if item.kind == 'initiated':
                last_initiated = item.mid
        elif item.kind == 'pulse':
            state.advance(now)
            if last_human is not None and now - last_human >= 1800 and not state.silence:
                state.quiet_event('away', now)
            if seen and last_initiated and now - seen >= 600:
                state.quiet_event('read', now, initiated=True, seen=True)
        elif item.kind == 'read' and last_initiated == item.mid:
            seen = now
        elif item.kind == 'withdraw':
            state.quiet_event('withdraw', now)
    return state, plans, scores


def save(path, sid, events, state, plan, extra, sense, writing, elapsed, *, prepared=False):
    item = events[-1]
    context = [e for e in events if e.kind in ('input', 'reply', 'initiated')]
    snapshot = {'cadence':item.cadence, 'sensing':sense, 'prepared':prepared,
              'scores': state.scores(), 'values': state.values, 'residuals': state.residuals,
              'phase':state.phase, 'tier':plan.tier, 'reason':plan.reason, 'called':plan.call,
              'threads':len(state.threads), 'offered':bool(plan.action), 'context_chars':sum(len(e.text) for e in context[-4:])}
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("""SELECT substr(text,1,4000) FROM messages WHERE id=? AND direction='in'
            AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.web_deleted') IS NULL
            AND json_extract(meta,'$.private') IS NULL AND json_extract(meta,'$.whisper') IS NULL
            AND json_extract(meta,'$.sensitive') IS NULL AND json_extract(meta,'$.ephemeral') IS NULL""", (item.mid, sid)).fetchone()
        if not row or row[0] != item.text:
            return False
        # A prior line can be removed while an isolated writer is in flight.
        for e in context[-4:] + [r for r in context[:-4] if r.mid == plan.source]:
            stored = db.execute("""SELECT substr(text,1,4000) FROM messages WHERE id=? AND
                json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.web_deleted') IS NULL
                AND json_extract(meta,'$.private') IS NULL AND json_extract(meta,'$.whisper') IS NULL
                AND json_extract(meta,'$.sensitive') IS NULL AND json_extract(meta,'$.ephemeral') IS NULL""", (e.mid, sid)).fetchone()
            if not stored or (stored[0] if e.kind == 'input' else public_history(stored[0])) != e.text:
                return False
        db.execute("""INSERT OR REPLACE INTO trace_observations VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (item.mid, sid, item.time, fingerprint(context), json.dumps(extra), sense, writing, plan.level,
             int(elapsed * 1000), json.dumps(snapshot)))
        return True


def record(path, sid, mid, kind, now):
    if kind not in ('withdraw', 'read', 'pulse'):
        return False
    with connect(path) as db:
        install_tables(db)
        db.execute('BEGIN IMMEDIATE')
        r = db.execute("""SELECT id,direction,(json_extract(meta,'$.autonomous')=1 AND json_extract(meta,'$.source')='autonomous_wake') AS initiated,
            json_extract(meta,'$.reply_to') AS parent FROM messages WHERE json_extract(meta,'$.api_session')=?
            AND (json_extract(meta,'$.channel')='web' OR (direction='out' AND json_extract(meta,'$.source')='autonomous_wake' AND json_extract(meta,'$.autonomous')=1)) AND json_extract(meta,'$.web_deleted') IS NULL
            AND kind IN ('user','voice','reply') ORDER BY id DESC LIMIT 1""", (sid,)).fetchone()
        if not r or r['id'] != mid or (kind == 'read' and (not r['initiated'] or r['parent'] or r['direction'] != 'out')):
            return False
        db.execute('INSERT OR IGNORE INTO trace_activity VALUES (?,?,?,?,?)',
                   (mid, sid, kind, 0 if kind == 'read' else int(now // 600), now))
        return True


def wake_hint(path, sid, now):
    """Optional context for an already-authorized wake. No dispatch or schedule changes."""
    if not enabled() or not sid:
        return ''
    with connect(path) as db:
        row = db.execute("""SELECT max(id) FROM messages WHERE json_extract(meta,'$.api_session')=?
            AND kind IN ('reply','voice','user') AND json_extract(meta,'$.web_deleted') IS NULL""", (sid,)).fetchone()
    if not row or not row[0]:
        return ''
    items = load(path, sid, row[0], at=now)
    state, plans, _ = replay(items)
    state.advance(now, online=False)
    if not plans:
        return ''
    candidate = state.solitude(now)
    if not candidate:
        return ''
    return '独处时的一点感受。' + candidate[1] + '。是否联系和何时联系仍服从已有规则，不催促回复。'


def heartbeat(path, now):
    """Mark only actual wake-ups. Never simulate online growth for server downtime."""
    with connect(path) as db:
        install_tables(db)
        db.execute('DELETE FROM trace_activity WHERE stamp<?', (now - 86400,))
        db.execute('DELETE FROM trace_observations WHERE stamp<?', (now - 7 * 86400,))
        latest = db.execute("""SELECT sid,(SELECT max(m.id) FROM messages m WHERE
            json_extract(m.meta,'$.api_session')=o.sid AND m.kind IN ('user','reply','voice')
            AND json_extract(m.meta,'$.web_deleted') IS NULL) AS mid
            FROM trace_observations o WHERE stamp>? GROUP BY sid ORDER BY max(stamp) DESC LIMIT 24""", (now - 86400,)).fetchall()
    for sid, mid in latest:
        if mid:
            record(path, sid, mid, 'pulse', now)


def install(relay):
    if not enabled():
        return
    trace_preferences.install(relay)
    relay._TRACE_ACTIVITY = True

    async def loop():
        while True:
            await asyncio.sleep(600 - time.time() % 600)
            with suppress(sqlite3.Error):
                await asyncio.to_thread(heartbeat, relay.DB_PATH, time.time())

    lifespan = relay.app.router.lifespan_context
    @asynccontextmanager
    async def scoped(app):
        async with lifespan(app) as resources:
            task = asyncio.create_task(loop())
            try:
                yield resources
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
    relay.app.router.lifespan_context = scoped

    @relay.app.post('/api/thoughts/activity')
    async def activity(request: Request):
        relay.check_auth(request)
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > 512:
                raise HTTPException(413, 'activity_too_large')
            data.extend(chunk)
        try:
            value = json.loads(data)
            if (not isinstance(value, dict) or set(value) != {'session_id', 'message_id', 'event'} or
                not isinstance(value['session_id'], str) or not 0 < len(value['session_id']) <= 160 or
                type(value['message_id']) is not int or not 0 < value['message_id'] < 2**63 or
                value['event'] not in ('read', 'withdraw')):
                raise ValueError()
        except ValueError:
            raise HTTPException(400, 'invalid_activity') from None
        if not await asyncio.to_thread(record, relay.DB_PATH, value['session_id'], value['message_id'], value['event'], time.time()):
            raise HTTPException(404, 'activity_unavailable')
        return JSONResponse({'ok': True}, headers={'Cache-Control': 'private, no-store'})
