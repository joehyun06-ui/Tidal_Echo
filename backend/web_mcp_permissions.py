"""Reviewed tool definitions and action limits shared by API and Codex chats."""
import hashlib
import json
import re
from urllib.parse import urlsplit

ACTIONS = ('read', 'write', 'delete', 'other')
_SECRET = re.compile(r'(?i)(?:\bbearer\s+\S+|\b(?:sk-|ghp_|xox[baprs]-)[a-z0-9_-]{8,}|-----BEGIN [A-Z ]*PRIVATE KEY|\beyJ[\w-]+\.[\w-]+\.[\w-]+|(?:api[-_]?key|token|authorization|passwd|password|client[-_]?secret|cookie)\s*["\']?\s*[=:]\s*\S+)')
_SECRET_KEY = re.compile(r'(?i)^(?:x[-_])?(?:api[-_]?key|authorization|proxy[-_]authorization|cookie|set[-_]cookie|(?:(?:access|refresh|id|auth|bearer)[-_]?)?token|secret|private[-_]?key|client[-_]?secret|password|passwd)$')
_DELETE = re.compile(r'(?:^|[^a-z])(?:del|delete|drop|purge|remove|destroy|erase|truncate|revoke|wipe)(?:$|[^a-z])|删除|清空|移除|销毁|撤销')
_WRITE = re.compile(r'(?:^|[^a-z])(?:add|append|create|edit|update|write|put|patch|post|set|save|send|move|copy|rename|publish|upload|insert|replace|upsert|commit|share|submit|execute|run)(?:$|[^a-z])|写入|更新|发布|创建|添加|发送|修改')
_READ = re.compile(r'(?:^|[^a-z])(?:get|read|fetch|list|lookup|find|query|search|show|view|describe|count|stats|check|inspect)(?:$|[^a-z])|读取|查看|查询|搜索')


def sensitive(value):
    if isinstance(value, str):
        return bool(_SECRET.search(value))
    if isinstance(value, list):
        return any(sensitive(v) for v in value)
    if isinstance(value, dict):
        return any(_SECRET_KEY.fullmatch(k) or sensitive(k) or sensitive(v) for k, v in value.items())
    return False


def credential_literal(value):
    args = value.get('args') or []
    return (sensitive([value.get('name'), value.get('serverId'), value.get('url'), value.get('command'), args,
                       value.get('options', {}).get('enabled_tools'), value.get('options', {}).get('disabled_tools'),
                       value.get('options', {}).get('cwd')]) or
            any(_SECRET_KEY.fullmatch(v.lstrip('-')) and v.startswith('-') for v in args))


def valid(policy):
    if not isinstance(policy, dict) or set(policy) != {'blocked', 'tools'}:
        return False
    blocked, rules = policy['blocked'], policy['tools']
    if (not isinstance(blocked, list) or any(v not in ACTIONS for v in blocked)
            or len(set(blocked)) != len(blocked) or not isinstance(rules, list) or len(rules) > 100):
        return False
    seen = set()
    for rule in rules:
        if (not isinstance(rule, dict) or set(rule) != {'name', 'action', 'digest', 'enabled'}
                or rule['action'] not in ACTIONS or type(rule['enabled']) is not bool
                or not safe_name(rule['name']) or rule['name'] in seen
                or not isinstance(rule['digest'], str) or not re.fullmatch('[a-f0-9]{64}', rule['digest'])):
            return False
        seen.add(rule['name'])
    return True


def safe_name(name):
    return (isinstance(name, str) and 0 < len(name) <= 160 and name.strip() == name
            and name.isprintable() and not sensitive(name))


def digest(plugin, tool):
    identity = [plugin.get(k) for k in ('id', 'serverId', 'transport', 'url', 'command', 'args')]
    identity.extend(plugin['options'].get(k) for k in ('cwd', 'env_vars', 'env_http_headers', 'bearer_token_env_var'))
    raw = json.dumps([identity, tool], sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def hint(tool):
    name = re.sub('([a-z])([A-Z])', r'\1_\2', tool['name']).lower()
    annotations = tool.get('annotations') or {}
    if _DELETE.search(name) or annotations.get('destructiveHint') is True:
        return 'delete'
    if _WRITE.search(name) or annotations.get('readOnlyHint') is False:
        return 'write'
    if _READ.search(name) or annotations.get('readOnlyHint') is True:
        return 'read'
    return 'other'


def operations(value):
    """Never let an explicit nested operation make a reviewed tool less restrictive."""
    if isinstance(value, list):
        for v in value:
            yield from operations(v)
    elif isinstance(value, dict):
        for key, v in value.items():
            if key.lower() in ('op', 'action', 'method', 'operation', 'command', 'verb', 'mode'):
                if isinstance(v, str):
                    yield hint({'name': v[:512]})
                elif isinstance(v, list):
                    for item in v:
                        if isinstance(item, str):
                            yield hint({'name': item[:512]})
            yield from operations(v)


def included(plugin, name):
    options = plugin['options']
    return (name not in options.get('disabled_tools', []) and
            ('enabled_tools' not in options or name in options['enabled_tools']))


def category(plugin, tool, arguments=None):
    """None means unavailable. Hints never enable tools or replace per-call approval."""
    name = tool['name']
    if not safe_name(name) or not included(plugin, name):
        return None
    action = hint(tool)
    policy = plugin.get('permissions')
    if policy is not None:
        rule = next((item for item in policy['tools'] if item['name'] == name), None)
        if not rule or not rule['enabled'] or rule['digest'] != digest(plugin, tool):
            return None
        if action == 'delete' and rule['action'] != 'delete':
            return None
        if action == 'write' and rule['action'] not in ('write', 'delete'):
            return None
        if rule['action'] in policy['blocked'] or action in ('write', 'delete') and action in policy['blocked']:
            return None
        action = rule['action']
    for op in operations(arguments):
        if policy is not None and op in policy['blocked']:
            return None
        if op in ('write', 'delete'):
            if policy is not None and op != action:
                return None
            if op == 'delete' or action != 'delete':
                action = op
    return action


def target(plugin):
    if plugin['transport'] == 'stdio':
        return 'STDIO · guiting-text'
    parsed = urlsplit(plugin['url'])
    return parsed.scheme + '://' + parsed.netloc
