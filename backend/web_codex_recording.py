"""Submit a complete recording to an explicitly selected Codex session."""
import asyncio
import base64
from contextlib import closing
import hashlib
import json
import os
import re
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import quote
import uuid

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from . import codex_generation_store as store
from . import web_session_context as context
from .codex_canary_controller import CodexCanaryControllerError
from .codex_generation_progress import safe_id
from .web_codex_fork import _pin, _tables
from .web_session_fork import ForkError
from .web_codex_voice import attachment_hash, recording_digest


def _identity(sid, rid):
    try:
        if not safe_id(sid) or str(uuid.UUID(rid, version=4)) != rid:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(400, 'voice_request_invalid') from None


def _filename(rid, fingerprint, extension):
    token = hashlib.sha256((rid + fingerprint).encode()).digest()[:10]
    return 'voice-' + base64.urlsafe_b64encode(token).decode().rstrip('=') + '.' + extension


def _check_target(authority, runtime, sid):
    row = authority.row_for_session(sid)
    if not row or row.get('provider') != 'codex':
        raise HTTPException(409, 'voice_session_unavailable')
    if not runtime.generation_enabled or not runtime.controller.is_pinned(sid):
        raise HTTPException(409, 'voice_session_unavailable')


def _retained_recording(db, sid, attachment, text, directory):
    _tables(db)
    receipt = db.execute("SELECT native FROM web_codex_forks WHERE target=? AND phase='copied'", (sid,)).fetchone()
    recording = json.loads(receipt['native']).get('recording') if receipt else None
    if not recording or recording['attachment_hash'] != attachment_hash(attachment):
        raise ForkError('voice_draft_changed')
    if 'transcript_hash' in recording and recording['transcript_hash'] != hashlib.sha256(text.encode()).hexdigest():
        raise ForkError('voice_draft_changed')
    if recording_digest([attachment], directory) != recording['sha256']:
        raise ForkError('rewrite_voice_recording_unavailable')
    return recording['sha256']


def _stage_recording(directory, body):
    stage = body.get('stage')
    if not isinstance(stage, str) or not re.fullmatch(r'recording-[a-z0-9_]+\.(webm|m4a|ogg|wav)', stage):
        raise HTTPException(400, 'voice_request_invalid')
    final = directory / _filename(body['request_id'], body['fingerprint'], Path(stage).suffix[1:])
    if Path(body['attachment']['url']).name != final.name:
        raise HTTPException(400, 'voice_request_invalid')
    try:
        os.link(directory / stage, final)
        return final
    except FileExistsError:
        return None


def _receive(legacy, integration, runtime, sid, body, operation):
    rid, fingerprint = body['request_id'], body['fingerprint']
    _identity(sid, rid)
    _check_target(integration.session_authority, runtime, sid)
    with closing(sqlite3.connect(legacy.RELAY_DB, timeout=20)) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS web_codex_recording_ids
            ON messages(json_extract(meta,'$.voice_request_id')) WHERE json_extract(meta,'$.voice_request_id') IS NOT NULL""")
        prior = db.execute("""SELECT id,text,meta FROM messages WHERE json_extract(meta,'$.voice_request_id')=?
            AND json_extract(meta,'$.voice_request_id') IS NOT NULL""", (rid,)).fetchone()
        if prior:
            meta = json.loads(prior['meta'])
            if (meta.get('api_session') != sid or meta.get('voice_fingerprint') != fingerprint
                    or meta.get('web_deleted') is not None):
                raise HTTPException(409, 'voice_request_conflict')
            mid, text = prior['id'], prior['text']
            with closing(store.connect(runtime.config.store_path)) as jobs:
                job = jobs.execute("SELECT generation_id FROM codex_generation_jobs WHERE api_session=? AND canonical_message_id=?",
                                   (sid, mid)).fetchone()
            if job:
                return dict(ok=True, id=mid, api_session=sid, generation_id=job['generation_id'], duplicate=True)
        _pin(runtime.config.store_path, sid)
        if not prior and operation == 'check':
            return {'ready': True}
        created_file = None
        if not prior:
            text = body['text']
            if not isinstance(text, str) or not text.strip() or len(text) > 12000:
                raise HTTPException(422, 'voice_transcript_required')
            directory = Path(runtime.upload_dir)
            reuse = operation == 'reuse'
            digest = _retained_recording(db, sid, body['attachment'], text, directory) if reuse else body['sha256']
            meta = dict(api_session=sid, channel='web', source='relay', provider='codex', user='human',
                        voice=True, codex_recording=True, transcribed=True, transcript_source='retained' if reuse else body['source'],
                        recording_sha256=digest, attachments=[body['attachment']], client_request_id=rid,
                        voice_request_id=rid, voice_fingerprint=fingerprint)
            meta[context.META_KEY] = context.snapshot(legacy.RELAY_DB, sid, body.get('timezone'),
                                                      text=text, defer_documents=True)
            try:
                if not reuse:
                    created_file = _stage_recording(directory, body)
                    if recording_digest(meta['attachments'], directory) != digest:
                        raise HTTPException(409, 'voice_recording_changed')
                with db:
                    if reuse:
                        # Check and insert in the same transaction, including across loop restarts.
                        db.execute("BEGIN IMMEDIATE")
                        if db.execute("""SELECT 1 FROM messages WHERE direction='in' AND kind IN ('user','voice')
                                AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.branch_origin') IS NULL
                                LIMIT 1""", (sid,)).fetchone():
                            raise ForkError('voice_draft_used')
                    from .web_model_routing import attach, release_recording
                    if not db.in_transaction:
                        db.execute("BEGIN IMMEDIATE")
                    meta = attach(db, sid, text, meta, "codex")
                    mid = db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,'in','user',?,?)",
                        (store.now_iso(), text, json.dumps(meta, ensure_ascii=False))).lastrowid
            except (HTTPException, ForkError, sqlite3.Error):
                if created_file:
                    created_file.unlink(missing_ok=True)
                raise
        # The canonical message and its generation live in separate databases.
        # A replay after a process exit reuses this same message and deterministic job.
        try:
            accepted = runtime.controller.admit_if_pinned(canonical_message_id=mid, api_session=sid, ingress_text=text,
                continuity_status=integration._continuity_status(msg_id=mid, text=text))
            if not accepted:
                raise HTTPException(409, 'voice_session_unavailable')
        except (CodexCanaryControllerError, store.CodexGenerationStoreError, HTTPException):
            # Only remove an unpublished insert after a known admission rejection.
            # Storage/transport failures retain the canonical ID for reconciliation.
            if not prior:
                with closing(store.connect(runtime.config.store_path)) as jobs:
                    exists = jobs.execute("SELECT 1 FROM codex_generation_jobs WHERE canonical_message_id=?", (mid,)).fetchone()
                if not exists:
                    with db:
                        if db.execute("DELETE FROM messages WHERE id=?", (mid,)).rowcount:
                            release_recording(db, sid, meta)
                    if created_file:
                        created_file.unlink(missing_ok=True)
            raise
        return dict(ok=True, id=mid, api_session=sid, generation_id=accepted['generation_id'], duplicate=bool(prior))


def install_loop(app, legacy, integration, runtime):
    def receive(session_id, body, operation):
        with integration._session_lock:
            return _receive(legacy, integration, runtime, session_id, body, operation)

    @app.post('/loop/sessions/{session_id}/voice/{operation}')
    async def recorded_question(session_id: str, operation: str, request: Request):
        legacy.check_internal_auth(request)
        if operation not in ('check','send','reuse'):
            raise HTTPException(404)
        body = await legacy.read_internal_json(request)
        try:
            return await asyncio.to_thread(receive, session_id, body, operation)
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, 'voice_request_invalid') from None
        except (ForkError, CodexCanaryControllerError, store.CodexGenerationStoreError) as exc:
            return JSONResponse({'error': exc.category}, status_code=409)


def _format(data, mime):
    media = mime.split(';', 1)[0].lower().strip()
    if media == 'audio/webm' and data.startswith(b'\x1aE\xdf\xa3'):
        return 'webm'
    if media in ('audio/mp4','audio/x-m4a','audio/m4a') and data[4:8] == b'ftyp':
        return 'm4a'
    if media == 'audio/ogg' and data.startswith(b'OggS'):
        return 'ogg'
    if media in ('audio/wav','audio/x-wav','audio/wave') and data.startswith(b'RIFF') and data[8:12] == b'WAVE':
        return 'wav'
    raise HTTPException(415, 'voice_format_unsupported')


def install_relay(relay):
    async def publish(result):
        if result.get('ok') and not result.get('duplicate'):
            with relay.db() as db:
                rows = relay.rows_to_messages(db.execute('SELECT * FROM messages WHERE id=?',(result['id'],)).fetchall())
            if rows:
                await relay.broadcast(relay.app_subs, relay.app_payload(rows[0]))
        return result

    @relay.app.post('/app/sessions/{session_id}/voice/reuse')
    async def reuse_recording(session_id: str, request: Request):
        relay.check_auth(request)
        if relay.brain_target() != 'loop':
            raise HTTPException(409, 'voice_session_unavailable')
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 98304:
                raise HTTPException(413, 'voice_request_invalid')
            raw.extend(chunk)
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            raise HTTPException(400, 'voice_request_invalid') from None
        if (not isinstance(body, dict) or set(body) != {'request_id', 'attachment', 'text', 'timezone'}
                or not isinstance(body['attachment'], dict) or not isinstance(body['timezone'], str) or len(body['timezone']) > 80
                or not isinstance(body['text'], str) or not body['text'].strip() or len(body['text']) > 12000):
            raise HTTPException(400, 'voice_request_invalid')
        _identity(session_id, body['request_id'])
        identity = ['reuse', session_id, attachment_hash(body['attachment']), body['text']]
        body['fingerprint'] = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        path = f'/loop/sessions/{quote(session_id, safe="")}/voice/reuse'
        result = await asyncio.to_thread(relay.loop_json, path, method='POST', body=body)
        return await publish({**result, 'queued': True})

    @relay.app.post('/app/sessions/{session_id}/voice')
    async def recorded_question(session_id: str, request: Request):
        relay.check_auth(request)
        if relay.brain_target() != 'loop':
            raise HTTPException(409, 'voice_session_unavailable')
        limit = min(relay.VOICE_MAX_BYTES, relay.MAX_UPLOAD_BYTES)
        # Bound even chunked multipart bodies before the parser spools them.
        async def bounded_stream():
            total = 0
            async for chunk in request.stream():
                total += len(chunk)
                if total > limit + 65536:
                    raise MultiPartException('voice_too_large')
                yield chunk
        try:
            form = await MultiPartParser(request.headers, bounded_stream(), max_files=1, max_fields=3,
                                         max_part_size=49152).parse()
        except MultiPartException as exc:
            if exc.message == 'voice_too_large':
                raise HTTPException(413, 'voice_too_large') from None
            raise HTTPException(400, 'voice_request_invalid') from None
        try:
            audio, rid = form.get('audio'), form.get('request_id')
            _identity(session_id, rid)
            if not isinstance(audio, UploadFile) or not audio.size or audio.size > limit:
                raise HTTPException(413 if isinstance(audio, UploadFile) and audio.size else 400, 'voice_size_invalid')
            data = await audio.read()
            mime = (audio.content_type or '').split(';', 1)[0].strip().lower()
            ext = _format(data, mime)
            supplied = form.get('transcript', '')
            if not isinstance(supplied, str) or len(supplied) > 12000:
                raise HTTPException(400, 'voice_transcript_invalid')
            supplied = supplied.strip()
            digest = hashlib.sha256(data).hexdigest()
            fingerprint = hashlib.sha256(json.dumps([session_id, digest, mime, supplied],ensure_ascii=False).encode()).hexdigest()
            base = f'/loop/sessions/{quote(session_id, safe="")}/voice/'
            command = dict(request_id=rid, fingerprint=fingerprint)
            check = await asyncio.to_thread(relay.loop_json, base+'check', method='POST', body=command)
            if check.get('ready') is not True:
                return check
            filename = _filename(rid, fingerprint, ext)
            directory = Path(relay.UPLOAD_DIR)
            with tempfile.NamedTemporaryFile(dir=directory, prefix='recording-', suffix='.'+ext) as tmp:
                tmp.write(data)
                tmp.flush()
                text = supplied or await asyncio.to_thread(relay.transcribe_with_command, Path(tmp.name), mime)
                if not text or len(text) > 12000:
                    raise HTTPException(422, 'voice_transcript_required')
                attachment = dict(kind='audio', mime=mime, name='录音.'+ext, size=len(data),
                                  url=f'{relay.PUBLIC_PREFIX}/uploads/{filename}')
                result = await asyncio.to_thread(relay.loop_json, base+'send', method='POST',
                    body={**command, 'text':text, 'source':'user' if supplied else 'local_asr', 'attachment':attachment,
                          'sha256':digest, 'timezone':form.get('timezone'), 'stage':Path(tmp.name).name})
            return await publish(result)
        finally:
            await form.close()
