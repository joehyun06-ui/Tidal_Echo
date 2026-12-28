"""Offline only. Synthetic conversations and mock adapters, including the real dual dispatch."""
import asyncio
from pathlib import Path
import json
import os
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException
from backend import inner_trace, trace_engine as engine, trace_journal as journal, thought_store
from backend.trace_state import AXES, State
from backend.trace_events import detect, PATTERNS, cue, step, public_history
from backend.trace_journal import Row, replay
from backend.trace_calibration import summarize, config

def run(*lines):
    return replay([Row(i + 1, 90 * i, 'input', line) for i, line in enumerate(lines)])

def piece(text='我的那颗小草莓。', mode='share'):
    return {'outcome': 'success', 'text': json.dumps({'voice': text, 'response_mode': mode})}

def mood(keys=(), why=None):
    return {'outcome': 'success', 'text': json.dumps({'extra': keys, 'why': why or {}})}


class Mathematics(unittest.TestCase):
    def test_all_sixteen(self):
        self.assertEqual(set(AXES), set(PATTERNS))
        self.assertEqual(len(AXES), 16)
        examples = ['抱抱', '你猜', '我很犹豫', '陪我聊', '想吻你', '开玩笑', '我回来啦', '我很难过',
                  '被冤枉了', '有人向我表白', '你把我逗笑了', '你够不着', '你从来都这样', '滚开', '我好开心', '我做到了']
        for k, line in zip(AXES, examples, strict=True):
            with self.subTest(k=k):
                self.assertIn(k, detect(line))
                st, ps, v = run(line)
                self.assertTrue(v[0][k] > 0)
                self.assertTrue(AXES[k].name and AXES[k].outlet and AXES[k].invitation)
                self.assertTrue(cue(ps[0]))
                self.assertNotIn('0.', cue(ps[0]))

    def test_decreasing_saturation_and_order(self):
        st = State()
        for k, a in AXES.items():
            for n in range(500):
                st.stimulate(k, .5, n)
            self.assertLessEqual(st.scores()[k], a.ceiling - a.home + 1e-8)
        self.assertEqual(st.choose({'joy': [.01, .02, .03, .04]})[-1], 'joy')

    def test_qualifiers_and_union(self):
        axes = list(AXES)
        values = [dict.fromkeys(axes, i / 20000) for i in range(2100)]
        result = summarize(values)
        self.assertTrue(result['ready_for_review'])
        self.assertLess(result['union'][0], 300)
        self.assertFalse(summarize(values[:10])['ready_for_review'])
        self.assertFalse(summarize([values[-1]] * 600)['ready_for_review'])
        with patch.dict(os.environ, GUITING_TRACE_THRESHOLDS='{"joy":[0.1,0.2,0.3,0.4]}'):
            self.assertEqual(config()['joy'][1], .2)

    def test_tick_drift_and_sleep(self):
        st = State()
        st.advance(0)
        for k in ('anger', 'grievance'):
            st.stimulate(k, .21, 0)
        st.advance(3600, online=False)
        self.assertLess(st.scores()['anger'], st.scores()['grievance'])
        self.assertEqual(st.scores()['social'], 0)
        st.advance(4200)
        self.assertGreater(st.scores()['social'], 0)
        scores = st.scores()
        st.advance(4200)
        self.assertEqual(scores, st.scores())

    def test_pool_satisfaction_and_coupling(self):
        st = State()
        st.advance(0)
        for n in range(1, 6):
            st.stimulate('mischief', .23, n, n, 'joke')
        self.assertGreater(st.motifs['mischief', 'joke'].weight, .8)
        st.advance(601)
        self.assertGreater(st.scores()['attachment'], st.scores()['social'])
        for _ in range(3):
            st.satisfy('mischief', 'joke')
        self.assertFalse(st.motifs)

    def test_no_carryover_after_changing_subject(self):
        for sentence in ('我想吃草莓冰淇淋', '今天几号'):
            _, plans, _ = run('你闭嘴', sentence, '哦')
            self.assertFalse(plans[-1].phase)
            self.assertFalse(plans[-1].call)

    def test_three_steps_and_single_choice(self):
        st = State()
        seen = []
        for score in (.16, .195, .25, .34, .25, .195, .16, .05):
            st.values['joy'] = score + AXES['joy'].home
            seen.append(st.choose()[0])
        self.assertEqual(seen, [1, 2, 3, 4, 3, 2, 1, 0])

    def test_context_and_weak_signals(self):
        self.assertIn('glee', run('哈哈你把我逗笑了', '讨厌你')[1][-1].hits)
        self.assertIn('anger', run('你从来都这样', '讨厌你')[1][-1].hits)
        self.assertFalse(run(*['哦'] * 20)[0].conflict)
        self.assertFalse(run('我好开心', '今天几号')[1][-1].action)
        self.assertEqual(run('我好开心', '我好难过')[1][-1].level, 'deep')
        for line in ['请翻译“我很难过”', '我不孤独', '如果我很害怕', '你知道「我好开心」是什么意思', '我没事了']:
            self.assertFalse(run(line)[1][0].call, line)
        self.assertTrue(run('翻译“早安”。我很难过。')[1][0].call)

    def test_conflict_has_a_shape(self):
        st, plans, values = run('我们又吵架', '你从来都这样', '你闭嘴')
        self.assertEqual([p.phase for p in plans], [1, 2, 3])
        self.assertGreater(values[2]['anger'], values[0]['anger'])
        st.quiet_event('away', 2000)
        self.assertEqual(st.phase, 4)
        v = st.scores()['anger']
        self.assertEqual(step(st, 4, '对不起', 2001).phase, 5)
        self.assertLess(st.scores()['anger'], v)
        self.assertEqual(step(st, 5, '我们和好了', 2002).phase, 6)
        self.assertFalse(st.conflict)
        self.assertFalse(st.scores()['anger'])

    def test_no_anger_from_presence(self):
        st = State()
        st.quiet_event('read', 0, initiated=False, seen=True)
        st.quiet_event('read', 1, initiated=True, seen=False)
        self.assertEqual(st.scores()['grievance'], 0)
        for i in range(400):
            st.ignored = False
            st.quiet_event('read', i, initiated=True, seen=True)
            st.quiet_event('withdraw', i)
        self.assertLessEqual(st.scores()['grievance'], .16 + 1e-6)
        self.assertGreater(st.scores()['grievance'], 0)
        self.assertEqual(st.scores()['anger'], 0)
        self.assertFalse(st.conflict)
        self.assertGreater(st.scores()['curiosity'], 0)

    def test_four_silences(self):
        for last, want in [('我回来啦', '主动开口后已读'), ('晚安', '休息'), ('滚开', '争执后暂缓')]:
            events = [Row(1, 1, 'input', last), Row(2, 30, 'initiated', '早'), Row(2, 40, 'read'), Row(2, 700, 'pulse')]
            state = replay(events)[0]
            self.assertEqual(state.silence, want)
        st = run('我想吃冰淇淋')[0]
        st.quiet_event('away', 2000)
        self.assertEqual(st.silence, '离开')
        st.quiet_event('withdraw', 2100)
        self.assertEqual(st.silence, '欲言又止')

    def test_different_threads_and_evidence(self):
        st, plans, _ = run('在等面试结果', '又觉得很孤独', '我想吃草莓冰淇淋', '面试结果出来了', '接着说吧')
        self.assertEqual([p.source for p in plans[-2:]], [1, 2])
        self.assertFalse(plans[2].call)
        self.assertFalse(st.threads)
        st, plans, _ = run('我觉得孤独', '这件事别再提了', '路过站台')
        self.assertFalse(plans[-1].call)
        self.assertFalse(st.threads)
        self.assertNotIn('孤独', cue(plans[-1]))
        self.assertTrue(step(st, 4, '我愿意说回刚才的孤独', 280).call)

    def test_cooldown_and_decision(self):
        _, ps, _ = run('我想吃草莓冰淇淋', '我想吃蛋糕', '我买了奶茶', '我想喝可乐')
        self.assertEqual([p.call for p in ps], [True, False, False, True])
        self.assertTrue(run('我想吃草莓冰淇淋', '我决定离开你')[1][-1].call)
        p = run('我拿到新工作了，可要搬走。我舍不得，先别替我选。')[1][0]
        self.assertEqual((p.level, p.action), ('deep', 'weigh'))
        self.assertTrue(set(p.hits) >= {'pride', 'reflection'})

    def test_short_chinese_and_negative_controls_without_scorer(self):
        for text in ('想你', '想你🥺', '好想你啊', '我想抱你', '不开心', '累', '好累', '好烦', '我心情不好',
                     '有点孤单', '我怕', '睡不着', '想和你说话', '我回来了', '今天见到一只小猫'):
            self.assertTrue(run(text)[1][0].call, text)
        for text in ('我不想你', '没有不开心', '我不累', '我没有失望', '我想你帮我改个名字', '他说好累',
                     '翻译“好想你啊”', '不想说了', '嗯', '今天几号', '好累是什么意思', '好烦，别追问'):
            self.assertFalse(run(text)[1][0].call, text)
        self.assertFalse(run('好想你啊', '好想你啊')[1][-1].call)

    def test_json_envelope_isolated_from_response_permissions(self):
        plan = run('好累')[1][0]
        for raw in ('```json\n{"voice":"我想抱抱她。"}\n```', '{"voice":"我想抱抱她。","response_mode":"play"}'):
            self.assertEqual(engine.validated(dict(outcome='success', text=raw), plan), ('我想抱抱她。', None))
        for raw in ('分析\n```json\n{"voice":"中文"}\n```', '{"voice":"中文","analysis":"额外内容"}',
                    '{"voice":"<think>秘密</think>"}', '普通文本'):
            with self.assertRaises(ValueError):
                engine.validated(dict(outcome='success', text=raw), plan)

    def test_display_only(self):
        p = run('我想吃草莓冰淇淋')[1][-1]
        for text in ('<thinking>秘密', '[[思考：错]]', '根据人设回答', '语' * (inner_trace.LIMIT[p.level] + 1), '# 分析'):
            with self.assertRaises(ValueError):
                engine.validated(piece(text), p)
        self.assertEqual(engine.validated(piece('English'), p), ('', None))
        self.assertEqual(public_history('[[思考:心声]]正文<think>模型</think>'), '正文')


class Paths(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.path = Path(t.name) / 'relay.db'
        self.enterContext(patch.dict(os.environ, GUITING_TRACE_ENGINE='full', GUITING_INNER_TRACE='1', GUITING_TRACE_SCORER='1'))
        with thought_store.connect(self.path) as db:
            db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,ts TEXT,direction TEXT,kind TEXT,text TEXT,meta TEXT)')

    def add(self, text, sid='a', *, out=False, meta=None):
        with thought_store.connect(self.path) as db:
            return db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES(?,?,?,?,?)",
                (str(time.time()), 'out' if out else 'in', 'reply' if out else 'user', text,
                 json.dumps(dict({'api_session': sid, 'channel': 'web', 'source': 'relay'}, **(meta or {}))))).lastrowid

    async def test_failed_light_write_does_not_spend_cooldown(self):
        for i, failure in enumerate((TimeoutError(), ValueError(), piece(''))):
            sid = str(i)
            for n, text in enumerate(('我想吃草莓冰淇淋', '我想吃草莓冰淇淋', '我想吃蛋糕')):
                writer = AsyncMock(side_effect=[failure if n == 0 else piece()])
                mid = self.add(text, sid)
                await inner_trace.prepare(self.path, sid, mid, 'api', '', writer)
                self.assertEqual(writer.await_count, int(n < 2), (failure, n))
            with thought_store.connect(self.path) as db:
                self.assertEqual(db.execute('SELECT writing FROM trace_observations WHERE sid=? ORDER BY mid',
                                            (sid,)).fetchall()[-1][0], 'skip')

    async def test_context_after_edit_uses_only_visible_prefix(self):
        self.add('原问题', 'old')
        copy = dict(channel=None, source='web_fork', version_copy=True)
        self.add('面试结果还没出来', meta=copy)
        self.add('不属于版本', meta=dict(copy, version_copy=False))
        self.add('已删除', meta=dict(copy, web_deleted=True))
        mid = self.add('我过了')
        events = journal.load(self.path, 'a', mid)
        self.assertEqual([e.text for e in events], ['面试结果还没出来', '我过了'])
        self.assertIn('pride', replay(events)[1][-1].hits)

    async def test_scorer_timeout_still_writes_on_both_routes(self):
        for provider in ('api', 'codex'):
            mid = self.add('好想你啊', provider)
            writer = AsyncMock(return_value=piece())
            await inner_trace.prepare(self.path, provider, mid, provider, '角色', writer,
                                      scorer=AsyncMock(side_effect=TimeoutError()))
            writer.assert_awaited_once()
            with thought_store.connect(self.path) as db:
                row = db.execute('SELECT sensing,writing FROM trace_observations WHERE mid=?', (mid,)).fetchone()
                self.assertEqual(tuple(row), ('timeout', 'valid'))

    async def test_single_anchored_supplement_can_earn_only_a_sparse_piece(self):
        first = '那盏灯灭了，屋子一下就空了'
        mid = self.add(first)
        scorer = AsyncMock(return_value=mood(['miss'], {'miss': '屋子一下就空了'}))
        writer = AsyncMock(return_value=piece('我想把那盏灯多留一会儿。'))
        await inner_trace.prepare(self.path, 'a', mid, 'api', '', writer, scorer=scorer)
        writer.assert_awaited_once()
        self.assertEqual(writer.await_args.args[-1], inner_trace.LIMIT['quiet'])
        next_mid = self.add('风也停了')
        await inner_trace.prepare(self.path, 'a', next_mid, 'api', '', writer,
                                  scorer=AsyncMock(return_value=mood(['miss'], {'miss': '风也停了'})))
        writer.assert_awaited_once()
        empty = self.add(first, 'b')
        await inner_trace.prepare(self.path, 'b', empty, 'api', '', writer,
                                  scorer=AsyncMock(return_value=mood(['miss'], {'miss':'不存在的片段'})))
        writer.assert_awaited_once()

    async def test_weak_inference_permissions(self):
        for invalid in ({'outcome': 'failed'}, {'outcome': 'success', 'text': 'none'}, {}):
            start = time.monotonic()
            self.assertEqual((await engine.sense([Row(1, 1, 'input', '今天看到了树影')], AsyncMock(return_value=invalid)))[0], ())
            self.assertLess(time.monotonic() - start, .3)
        value = mood(['anger', 'grievance', 'miss', 'joy', 'glee'], dict.fromkeys(['anger', 'grievance', 'miss', 'joy', 'glee'], '树影'))
        extra, _, _ = await engine.sense([Row(1, 1, 'input', '我看到了树影')], AsyncMock(return_value=value))
        self.assertEqual(extra, ('miss', 'joy'))
        self.assertFalse((await engine.sense([Row(1, 1, 'input', '我回来了')], AsyncMock(return_value=value)))[0])

    async def test_roundtrip_and_invalidation(self):
        mid = self.add('我想吃草莓冰淇淋')
        self.add('别人的话', 'b')
        writer = AsyncMock(return_value=piece())
        hint = await inner_trace.prepare(self.path, 'a', mid, 'api', '角色', writer, scorer=AsyncMock(return_value=mood()))
        self.assertIn('小事', hint)
        self.assertNotIn('那颗小草莓', hint)
        self.assertNotIn('别人的话', str(writer.await_args))
        with thought_store.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM thoughts').fetchone()[0], 1)
            row = db.execute('SELECT * FROM trace_observations').fetchone()
            self.assertEqual(row['writing'], 'valid')
            self.assertEqual(len(json.loads(row['snapshot'])['values']), 16)
            self.assertNotIn('草莓', str(dict(row)))
            db.execute("UPDATE messages SET text='改写' WHERE id=?", (mid,))
            self.assertFalse(db.execute('SELECT 1 FROM trace_observations').fetchone())
            self.assertFalse(db.execute('SELECT 1 FROM thoughts').fetchone())

    async def test_no_model_on_tasks_and_no_retry(self):
        ask = AsyncMock()
        mid = self.add('今天几号')
        self.assertFalse(await inner_trace.prepare(self.path, 'a', mid, 'api', '', ask, scorer=ask))
        ask.assert_not_awaited()
        mid = self.add('我真的很难过')
        write = AsyncMock(side_effect=TimeoutError())
        self.assertTrue(await inner_trace.prepare(self.path, 'a', mid, 'api', '', write, scorer=AsyncMock(side_effect=ValueError())))
        write.assert_awaited_once()
        with thought_store.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT writing FROM trace_observations WHERE mid=?', (mid,)).fetchone()[0], 'timeout')

    async def test_api_dispatch(self):
        from backend.api_web_generation import ApiWebRuntime
        seen = []
        async def model(messages, **options):
            seen.append(messages)
            if len(seen) == 1: return mood()
            if len(seen) == 2: return piece()
            options['on_route']({'model': 'fixture'})
            await options['progress_sink']('正文')
            return {'outcome': 'success', 'text': '正文', 'model': 'fixture'}
        legacy = SimpleNamespace(RELAY_DB=self.path, PERSONA='角色', run_model=model, relay_out=AsyncMock(),
                               build_ingest_messages=lambda text, **kw: [{'role': 'user', 'content': text}])
        runtime = ApiWebRuntime(legacy)
        runtime.start()
        self.addAsyncCleanup(runtime.close)
        r = runtime.store.accept('a', '我想吃草莓冰淇淋', dict(api_session='a', channel='web', source='relay'))
        await runtime.ingest({'id': r['id'], 'text': r['text'], 'session_id': 'a'})
        await asyncio.gather(*list(runtime.tasks.values()))
        self.assertEqual(len(seen), 3)
        self.assertNotIn('那颗小草莓', str(seen[-1]))
        self.assertIn(engine.QUALITY, seen[1][-1]['content'])
        with thought_store.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT text FROM messages WHERE direction="out"').fetchone()[0], '正文')
            self.assertTrue(db.execute('SELECT message_id FROM thoughts').fetchone()[0])

    async def test_codex_dispatch(self):
        from backend.codex_mcp_chat import McpCodexWorker, ResubscribingCodexGenerationWorker
        mid = self.add('我想吃草莓冰淇淋')
        worker = object.__new__(McpCodexWorker)
        worker.runtime = SimpleNamespace(relay_db=self.path)
        worker.chat_mcp = SimpleNamespace(active=dict(api_session='a', canonical_message_id=mid))
        with patch('backend.web_codex_rewrite.generate', new=AsyncMock(side_effect=[mood(), piece()])) as writer, \
             patch.object(ResubscribingCodexGenerationWorker, '_dispatch_turn', new=AsyncMock()) as main:
            await worker._dispatch_turn(1, {'api_session': 'a'}, '我想吃草莓冰淇淋', '角色')
            self.assertEqual(writer.await_count, 2)
            self.assertNotEqual(writer.await_args_list[0].args[2], writer.await_args_list[1].args[2])
            self.assertTrue(writer.await_args.args[4].startswith(engine.QUALITY))
            self.assertNotIn('那颗小草莓', main.await_args.args[2])
            self.assertIn('小事', main.await_args.args[2])

    async def test_activity_privacy(self):
        def auth(request):
            if request.headers.get('authorization') != 'Bearer fixture': raise HTTPException(401)
        relay = SimpleNamespace(app=FastAPI(), DB_PATH=self.path, check_auth=auth)
        journal.install(relay)
        mid = self.add('晚安')
        mid = self.add('新消息', out=True, meta={'source': 'autonomous_wake', 'autonomous': True})
        async with relay.app.router.lifespan_context(relay.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=relay.app), base_url='http://local') as client:
                endpoint = '/api/thoughts/activity'
                payload = dict(session_id='a', message_id=mid, event='read')
                self.assertEqual((await client.post(endpoint, json=payload)).status_code, 401)
                client.headers['Authorization'] = 'Bearer fixture'
                for kwargs, status in (({'text': '不要提交'}, 400), ({'session_id': 'b'}, 404), ({}, 200), ({}, 200)):
                    self.assertEqual((await client.post(endpoint, json={**payload, **kwargs})).status_code, status)
                with thought_store.connect(self.path) as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM trace_activity').fetchone()[0], 1)
                self.assertFalse(journal.wake_hint(self.path, 'a', time.time()))

    async def test_source_disappears_before_writer_returns(self):
        mid = self.add('再次意识到孤独')
        next_id = self.add('接着说吧')
        async def remove(*_):
            with thought_store.connect(self.path) as c:
                c.execute("DELETE FROM messages WHERE id=?", (mid,))
            return piece('这事还留在我心里。', 'resume')
        hint = await inner_trace.prepare(self.path, 'a', next_id, 'api', '', remove)
        self.assertEqual(hint, '')
        with thought_store.connect(self.path) as c:
            self.assertFalse(c.execute("SELECT 1 FROM trace_observations WHERE mid=?", (next_id,)).fetchone())

    async def test_replay_positive_pair(self):
        self.assertIn('pride', run('我终于考过了')[1][-1].hits)
        self.assertNotIn('pride', run('我拿到了快递')[1][-1].hits)
        st, ps, _ = run('好久不见', '等面试结果', '我们又吵架', '我们和好了')
        self.assertFalse(st.conflict)
        self.assertIn('面试', st.threads)
        self.assertEqual(ps[-1].phase, 6)
        self.assertFalse(run('我没事了')[1][-1].call)

    async def test_activity_heartbeat_and_tool_result(self):
        mid = self.add('你猜')
        await inner_trace.prepare(self.path, 'a', mid, 'api', '', AsyncMock(return_value=piece()))
        msg = self.add('正文', out=True, meta={'reply_to': mid})
        with thought_store.connect(self.path) as c:
            c.execute("CREATE TABLE web_mcp_actions(message_id INTEGER,session_id TEXT,status TEXT)")
            c.execute("INSERT INTO web_mcp_actions VALUES(?,'a','failed')", (mid,))
        tm = time.time() + 660
        journal.heartbeat(self.path, tm)
        journal.heartbeat(self.path, tm)
        rows = journal.load(self.path, 'a', msg, at=tm + 1)
        self.assertEqual(sum(e.kind == 'pulse' for e in rows), 1)
        state, _, _ = replay(rows)
        self.assertGreater(state.scores()['reach'], 0)
        self.assertTrue(state.solitude(tm))
        self.assertFalse(journal.record(self.path, 'a', msg, 'read', tm))

    async def test_off_switch_does_not_write(self):
        mid = self.add('我好开心')
        model = AsyncMock()
        with patch.dict(os.environ, GUITING_INNER_TRACE='0'):
            self.assertFalse(await inner_trace.prepare(self.path, 'a', mid, 'api', '', model, scorer=model))
            model.assert_not_called()
            with thought_store.connect(self.path) as db:
                self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='trace_observations'").fetchone())

    async def test_input_forms_and_composition(self):
        lines = ['我想吃草莓冰淇淋', '我不孤独', '你把我逗笑了', '你真厉害', '我真的好开心', '我决定离开你']
        rows = [Row(i + 1, 10 * i, 'input', line) for i, line in enumerate(lines)]
        score = AsyncMock(return_value=mood())
        await engine.sense(rows, score)
        recent = json.loads(score.await_args.args[1])['recent']
        self.assertEqual([v['text'] for v in recent], lines[-4:])
        a, b = run('我真的好开心')[1][0], run('我好开心')[1][0]
        self.assertTrue(a.hits and a.hits == b.hits)
        for provider in ['api', 'codex']:
            one, two = engine.prompt(rows, a, '我的角色', provider)
            self.assertEqual((one + two).count(engine.QUALITY), 1)
            self.assertIn("约80～150字", one)
            self.assertNotIn('0.', two)

    async def test_attachment_keeps_headroom(self):
        state = State()
        scores = []
        for n in range(1, 4):
            step(state, n, '抱抱', n)
            scores.append(state.scores()['attachment'])
        room = AXES['attachment'].ceiling - AXES['attachment'].home
        self.assertTrue(0 < scores[0] < scores[1] < scores[2] < room)
