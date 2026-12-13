"""Bundled, offline MCP stdio server with one text-only read operation."""
import json
import sys

TOOL = {
    'name': 'text_stats', 'description': '统计一段文字的字符数、非空白字符数和行数。',
    'annotations': {'readOnlyHint': True, 'destructiveHint': False},
    'inputSchema': {'type': 'object', 'properties': {'text': {'type': 'string', 'maxLength': 12000}},
                    'required': ['text'], 'additionalProperties': False},
}


def handle(message):
    method, params = message['method'], message.get('params') or {}
    if method == 'initialize':
        return {'protocolVersion': '2025-11-25', 'capabilities': {'tools': {}},
                'serverInfo': {'name': 'guiting-text', 'version': '1'}}
    if method == 'tools/list':
        return {'tools': [TOOL]}
    if method == 'tools/call' and params.get('name') == TOOL['name']:
        text = params['arguments']['text']
        if isinstance(text, str) and len(text) <= 12000:
            values = dict(characters=len(text), non_whitespace=sum(not c.isspace() for c in text),
                          lines=len(text.splitlines()))
            return {'content': [{'type': 'text', 'text': json.dumps(values)}]}
    raise ValueError


if __name__ == '__main__':
    for line in sys.stdin.buffer:
        request = json.loads(line)
        if 'id' not in request:
            continue
        reply = {'id': request['id'], 'jsonrpc': '2.0'}
        try:
            reply['result'] = handle(request)
        except (KeyError, TypeError, ValueError):
            reply['error'] = {'code': -32602, 'message': 'Invalid request'}
        print(json.dumps(reply), flush=True)
