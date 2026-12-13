"""V105: isolated inventory, real bundled subprocess and scripted HTTPS+SSE."""
import asyncio
import io
import json
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from backend import web_mcp_chat as chat, web_mcp_credentials as credentials
from backend import web_mcp_inspection as wire, web_mcp_permissions as policy
from backend import web_mcp_settings as settings, web_mcp_transports as transports
from backend.tests.test_web_mcp_chat import Fixture, PLUGIN, TOOL

LOCAL = {k: v for k, v in PLUGIN.items() if k != 'url'}
LOCAL.update(transport='stdio', command='guiting-text', args=[])
SSE = {**PLUGIN, 'transport': 'sse'}


def rule(tool=TOOL, action='read', enabled=True):
    return dict(name=tool['name'], digest=policy.digest(PLUGIN, tool), action=action, enabled=enabled)


def restricted(*rules, blocked=('write', 'delete', 'other')):
    return {**PLUGIN, 'permissions': dict(tools=list(rules), blocked=list(blocked))}


class Permissions(Fixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.initialize()

    def select(self, plugin, revision=1):
        settings.save(self.path, dict(revision=revision, plugins=[plugin]))
        self.store.save('chat', dict(revision=1, config_revision=revision+1, plugin_ids=['reader']))

    def test_invalid_rules_secret_arguments_and_old_writer(self):
        for invalid in [dict(digest='X'*64), dict(enabled=1), dict(action='all'), dict(extra=True)]:
            with self.assertRaises(settings.SettingsError):
                settings.validate_plugin(restricted({**rule(), **invalid}))
        for plugin in [restricted(rule(), rule()), restricted(blocked=['all']),
                       {**LOCAL, 'args': ['--token', 'sensitive']}, {**LOCAL, 'command': 'run --password=secret'}]:
            with self.assertRaises(settings.SettingsError):
                settings.save(self.path, dict(revision=1, plugins=[plugin]))
        self.select(restricted(rule()))
        with self.assertRaisesRegex(settings.SettingsError, 'revision_conflict'):
            settings.save(self.path, dict(revision=2, plugins=[PLUGIN]))
        self.assertEqual(settings.save(self.path, dict(revision=2, plugins=[]))['plugins'], [])

    def test_review_is_bound_to_server_and_tool(self):
        plugin = restricted(rule())
        self.assertEqual(policy.category(plugin, TOOL), 'read')
        for change in [dict(name='another'), dict(description='changed'), dict(annotations={'readOnlyHint': False}),
                       dict(inputSchema={'type': 'object'})]:
            self.assertIsNone(policy.category(plugin, {**TOOL, **change}))
        for change in [dict(url='https://example.org/'), dict(options={'enabled_tools': []}),
                       dict(options={'disabled_tools': ['lookup']}), dict(transport='sse')]:
            self.assertIsNone(policy.category({**plugin, **change}, TOOL))
        self.assertIsNone(policy.category(restricted(rule(enabled=False)), TOOL))

    def test_category_cannot_weaken_dangerous_operations(self):
        for name, action in [('deleteNote', 'delete'), ('get_and_remove', 'delete'), ('save_note', 'write'),
                             ('更新', 'write'), ('lookup', 'read'), ('custom', 'other')]:
            tool = {**TOOL, 'name': name}
            self.assertEqual(policy.hint(tool), action)
            reviewed = restricted(rule(tool, action), blocked=[action])
            self.assertIsNone(policy.category(reviewed, tool))
            if action in ('write', 'delete'):
                self.assertIsNone(policy.category(restricted(rule(tool), blocked=[]), tool))
                self.assertEqual(policy.category(restricted(rule(tool, action), blocked=[]), tool), action)
        self.assertEqual(policy.hint({**TOOL, 'annotations': {'destructiveHint': True, 'readOnlyHint': True}}), 'delete')
        for args in [{'nested': [{'action': 'remove'}]}, {'METHOD': 'PATCH'}, {'op': ['read', 'delete']}]:
            self.assertIsNone(policy.category(restricted(rule()), TOOL, args))
        self.assertEqual(policy.category(PLUGIN, TOOL, {'operation': 'delete'}), 'delete')

    def test_catalog_and_proposal_both_enforce_policy(self):
        plugin = restricted(rule())
        self.select(plugin)
        with patch.object(wire, 'discover', return_value={'tools': [TOOL, {**TOOL, 'name': 'save'}], 'truncated': False}):
            context = chat.prepare(self.path, 'chat', self.mid)
            self.assertEqual(len(context.definitions()), 1)
        self.value.update(plugin=plugin, selection_revision=2, config_revision=2)
        for change in [dict(arguments={'batch': [{'method': 'DELETE'}]}), dict(tool={**TOOL, 'name': 'new'})]:
            with self.assertRaisesRegex(chat.McpError, 'tool_not_permitted'):
                self.store.propose('chat', self.mid, {**self.value, **change})
        aid = self.propose()
        settings.save(self.path, dict(revision=2, plugins=[restricted(rule(enabled=False))]))
        with self.assertRaises(settings.SettingsError):
            self.decide(aid)

    def test_no_tools_selected_does_not_connect_or_prevent_plain_chat(self):
        self.select(restricted(rule(enabled=False)))
        with patch.object(wire, 'exchange') as exchange:
            self.assertIsNone(chat.prepare(self.path, 'chat', self.mid))
            exchange.assert_not_called()

    def test_unapproved_changes_and_secrets_never_enter_history(self):
        credentials.write(self.path, 'reader', dict(revision=1, credential_revision=0, bearer_token='synthetic-fixture'))
        self.value['credential_revision'] = 1
        for args in [{'x': [{'apiKey': 'abc'}]}, {'query': 'Bearer abc'}, {'query': 'synthetic-fixture'}]:
            with self.assertRaisesRegex(chat.McpError, 'tool_arguments_invalid'):
                self.store.propose('chat', self.mid, {**self.value, 'arguments': args})
        self.assertEqual(self.store.actions('chat')['actions'], [])
        aid = self.propose()
        self.decide(aid)
        with self.assertRaisesRegex(chat.McpError, 'tool_request_changed'):
            self.store.claim(aid, {**self.value, 'arguments': {'query': 'substitution'}})
        self.store.claim(aid, self.value)
        self.assertNotIn('fixture', self.store.state(aid)['payload'])
        self.store.mark(aid, 'completed', 'sensitive-result')
        self.assertIsNone(self.store.state(aid)['result'])

    def test_legacy_history_response_is_minimal(self):
        aid = self.propose()
        self.decide(aid, 'deny')
        with self.store.db() as conn:
            conn.execute('UPDATE web_mcp_actions SET payload=?,result=? WHERE id=?',
                         (chat.packed(self.value), 'sensitive-result', aid))
        history = self.store.actions('chat')['actions'][0]
        self.assertEqual((history['url'], history['arguments'], history['result']), ('', {}, None))
        self.assertNotIn('fixture', json.dumps(history))

    def test_only_registered_profile_and_only_on_explicit_request(self):
        with patch.object(transports.subprocess, 'Popen') as popen:
            settings.save(self.path, dict(revision=1, plugins=[LOCAL]))
            for change in [dict(command='sh'), dict(args=['-c', 'arbitrary']), dict(options={'cwd': '/'}),
                           dict(options={'env_vars': ['PATH']})]:
                plugin = {**LOCAL, **change}
                self.assertFalse(chat.eligible(plugin))
                with self.assertRaisesRegex(wire.InspectionError, 'stdio_not_registered'):
                    wire.exchange(plugin)
            popen.assert_not_called()

    async def test_real_stdio_inspect_review_approve_and_minimize(self):
        settings.save(self.path, dict(revision=1, plugins=[LOCAL]))
        inspected = wire.inspect(self.path, 'reader', {'revision': 2})
        self.assertEqual(inspected['status'], 'reachable')
        tool, = inspected['tools']
        self.assertTrue(tool['supported'])
        self.assertNotIn('inputSchema', tool)
        self.assertEqual(tool['suggested_action'], 'read')
        reviewed = dict(name=tool['name'], action='read', digest=tool['digest'], enabled=True)
        self.select({**LOCAL, 'permissions': dict(blocked=['write', 'delete', 'other'], tools=[reviewed])}, 2)
        context = chat.prepare(self.path, 'chat', self.mid)
        value = {'text': '合成 字符\n第2行'}
        task = asyncio.create_task(context.invoke(context.definitions()[0]['name'], value))
        await asyncio.sleep(.03)
        row, = self.store.actions('chat')['actions']
        self.assertEqual((row['action'], row['arguments'], row['status']), ('read', value, 'pending'))
        self.assertFalse(task.done())
        self.decide(row['id'])
        result = json.loads(await task)
        self.assertEqual(json.loads(result['content']), dict(characters=9, non_whitespace=7, lines=2))
        history, = self.store.actions('chat')['actions']
        self.assertEqual((history['status'], history['arguments'], history['result']), ('completed', {}, None))
        self.assertNotIn('合成 字符', self.store.state(row['id'])['payload'])
        self.assertNotIn('non_whitespace', json.dumps(history))


class Reply(io.BytesIO):
    def __init__(self, data=b'', status=202):
        super().__init__(data)
        self.status = status

    def getheader(self, *_):
        return 'text/event-stream; charset=utf-8'


class Legacy(Fixture, unittest.TestCase):
    def setUp(self):
        self.initialize()
        self.requests = []
        self.resolve = patch.object(wire, 'resolve', return_value=(urlsplit(SSE['url']), '8.8.8.8')).start()
        self.pinned = patch.object(wire, 'PinnedHTTPS', side_effect=self.connection).start()
        self.addCleanup(patch.stopall)
        self.post_status = 202
        self.stream = Reply(b'event: endpoint\ndata: /messages/?sessionId=opaque\n\n', 200)

    def connection(self, host, address, timeout):
        self.assertEqual((host, address), ('example.com', '8.8.8.8'))
        conn = Mock()
        conn.request.side_effect = lambda method, path, **kw: self.requests.append((method, path, kw))
        conn.getresponse.side_effect = lambda: self.stream if len(self.requests) == 1 else Reply(status=self.post_status)
        return conn

    def replies(self, complete=True):
        events = [b': ready\r\n\r\nevent: endpoint\r\ndata: /messages/?sessionId=opaque\r\n\r\n']
        for i, result in [(1, {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}}),
                          (3, {'tools': [TOOL]}), (4, {'content': []})]:
            if i == 4 and not complete:
                break
            events.append(b'event: message\ndata: '+json.dumps(dict(jsonrpc='2.0', id=i, result=result)).encode()+b'\n\n')
        self.stream = Reply(b''.join(events), 200)

    def test_legacy_encrypted_credentials_pinned_session_one_call(self):
        self.replies()
        settings.save(self.path, dict(revision=1, plugins=[SSE]))
        secret = 'sse-synthetic-test'
        saved = credentials.write(self.path, 'reader', dict(revision=2, credential_revision=0, bearer_token=secret))
        self.assertNotIn(secret, json.dumps(saved))
        auth, _ = credentials.load_for_request(self.path, SSE, 2)
        claim = Mock()
        response = wire.exchange(SSE, **auth, include_schemas=True, call=(TOOL, {'query': 'synthetic'}), before_call=claim)
        self.assertEqual(response, {'content': []})
        claim.assert_called_once()
        self.resolve.assert_called_once()
        self.assertTrue(self.stream.closed)
        self.assertEqual([json.loads(kw['body'])['method'] for _, _, kw in self.requests[1:]],
                         ['initialize', 'notifications/initialized', 'tools/list', 'tools/call'])
        for method, path, kw in self.requests:
            self.assertEqual(path, '/mcp' if method == 'GET' else '/messages/?sessionId=opaque')
            self.assertEqual(kw['headers']['Authorization'], 'Bearer '+secret)

    def test_untrusted_or_malformed_endpoint_never_receives_post(self):
        for uri in ['https://elsewhere.example/', 'https://user@example.com/m', '//evil.test/', 'http://example.com',
                    'https://example.com:8000/', '/abc#def', '/\\bad', '/a b', '/a\tb']:
            self.requests = []
            self.stream = Reply(('event: endpoint\ndata: '+uri+'\n\n').encode(), 200)
            with self.subTest(uri=uri), self.assertRaisesRegex(wire.InspectionError, 'invalid_endpoint'):
                wire.exchange(SSE)
            self.assertEqual(len(self.requests), 1)
            self.assertTrue(self.stream.closed)

    def test_no_redirect_following_or_retry_after_dispatch(self):
        self.post_status = 307
        with self.assertRaisesRegex(wire.InspectionError, 'redirect_not_allowed'):
            wire.exchange(SSE)
        self.assertEqual(len(self.requests), 2)
        self.requests = []
        self.post_status = 202
        self.replies(complete=False)
        claim = Mock()
        with self.assertRaises(wire.InspectionError):
            wire.exchange(SSE, include_schemas=True, call=(TOOL, {}), before_call=claim)
        claim.assert_called_once()
        self.assertEqual(len(self.requests), 5)
        self.assertTrue(self.stream.closed)

    def test_stream_size_and_deadline(self):
        self.stream = Reply(b':'*(wire.LIMIT + 1), 200)
        with self.assertRaisesRegex(wire.InspectionError, 'response_too_large'):
            wire.exchange(SSE)
        with self.assertRaisesRegex(wire.InspectionError, 'timeout'):
            transports.read_endpoint(Reply(), Mock(), time.monotonic()-1, urlsplit(SSE['url']))
