"""Paid DeepSeek smoke checks. Uses synthetic inputs and one temporary Windows file."""
import argparse
from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
import tempfile
import time
import uuid

from nas import NAS, wire


def check(condition, detail):
    if not condition:
        raise AssertionError(detail)


def decode_stream(body):
    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith(b'data: ')]
    kinds = [item['type'] for item in events if item['type'] != 'ping']
    check(kinds and kinds[0] == 'message_start' and kinds[-1] == 'message_stop', kinds)
    check(kinds.count('message_start') == kinds.count('message_stop') == 1, kinds)
    check(kinds.count('message_delta') == 1 and 'error' not in kinds, kinds)
    blocks, args = {}, {}
    for event in events:
        kind = event['type']
        index = event.get('index')
        if kind == 'content_block_start':
            blocks[index] = event['content_block']
        if kind == 'content_block_delta':
            delta = event['delta']
            if delta['type'] == 'text_delta':
                blocks[index]['text'] += delta['text']
            elif delta['type'] == 'input_json_delta':
                args[index] = args.get(index, '') + delta['partial_json']
        if kind == 'message_delta':
            reason = event['delta']['stop_reason']
    for index, value in args.items():
        blocks[index]['input'] = json.loads(value or '{}')
    return {'content': list(blocks.values()), 'stop_reason': reason}


class Session:
    def __init__(self, port, key):
        self.port = port
        self.headers = {'x-api-key': key, wire.SESSION: str(uuid.uuid4())}
        self.data = {'model': 'claude-sonnet-4-6', 'max_tokens': 1024,
                     'system': 'SCFD_PRIVATE_CANARY', 'messages': []}

    def request(self, label, data, expected=200, path='/v1/messages', headers=None):
        conn = HTTPConnection('127.0.0.1', self.port, timeout=130)
        start = time.monotonic()
        try:
            conn.request('GET' if data is None else 'POST', path,
                         None if data is None else json.dumps(data),
                         self.headers if headers is None else headers)
            response = conn.getresponse()
            elapsed = time.monotonic() - start
            raw = response.read()
            stream = response.getheader('Content-Type', '').startswith('text/event-stream')
            print(f'{label} HTTP {response.status} headers={elapsed:.2f}s '
                  f'total={time.monotonic()-start:.2f}s SSE={stream}', flush=True)
            check(response.status == expected, f'{label} status {response.status}, expected {expected}')
            if expected == 200 and path == '/v1/messages':
                check(stream == bool(data.get('stream')), 'Wrong response type')
            return decode_stream(raw) if stream else json.loads(raw)
        finally:
            conn.close()

    def user(self, content):
        self.data['messages'].append({'role': 'user', 'content': content})

    def send(self, label, reason='end_turn'):
        reply = self.request(label, self.data)
        check(reply['stop_reason'] == reason, f"{label} stop={reply['stop_reason']}")
        self.data['messages'].append({'role': 'assistant', 'content': reply['content']})
        return reply['content']

    def expect(self, label, value):
        blocks = self.send(label)
        text = ''.join(b['text'] for b in blocks if b['type'] == 'text')
        check(text.strip() == value, label + ' returned unexpected text')


def open_tool(port, key):
    tools = Session(port, key)
    tools.data.update(stream=True, tools=[
        {'name': 'read_test_code', 'description': 'Read the unique code in the Windows test file.',
         'input_schema': {'type': 'object', 'properties': {}, 'additionalProperties': False}}])
    tools.user('Call read_test_code exactly once with no arguments. '
               'After it returns, reply only with the exact code it returned.')
    blocks = tools.send('tool request', 'tool_use')
    calls = [b for b in blocks if b['type'] == 'tool_use']
    check(len(calls) == 1 and calls[0]['name'] == 'read_test_code' and calls[0]['input'] == {},
          'Unexpected tool or arguments')
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'test-code.txt'
        token = 'FILE' + secrets.token_hex(6).upper()
        path.write_text(token, encoding='ascii')
        tools.user([{'type': 'tool_result', 'tool_use_id': calls[0]['id'],
                     'content': path.read_text(encoding='ascii')}])
    return tools, token


def smoke(nas, port, key, restart, capacity):
    session = Session(port, key)
    session.request('no credential', {}, 401, headers={})
    session.request('admin endpoint', {}, 404, '/shutdown')
    catalog = session.request('models', None, path='/v1/models')
    check([row['id'] for row in catalog['data']] == [session.data['model']], 'Incorrect model list')
    token = 'TEST' + secrets.token_hex(5).upper()
    session.user('<system-reminder>SCFD_PRIVATE_CANARY</system-reminder>'
                 f'Remember the code {token} for my next message. Reply only STORED.')
    count = session.request('local count', session.data, path='/v1/messages/count_tokens')
    check(count['input_tokens'] > 0, 'Missing token estimate')
    session.expect('text', 'STORED')
    if restart:
        nas.compose('restart', 'worker')
        nas.compose('up', '-d', '--no-recreate', '--pull', 'never', '--wait')
        print('Worker restarted', flush=True)
    session.user('Reply with just the code I gave you in my previous message.')
    altered = [{'role': 'user', 'content': 'changed'}, *session.data['messages'][1:]]
    session.request('history mismatch', {**session.data, 'messages': altered}, 409)
    session.data['stream'] = True
    tools, file_token = open_tool(port, key)
    if capacity:
        second, other_token = open_tool(port, key)
        session.request('capacity full', session.data, 429)
        second.expect('release one slot', other_token)
        # The CLI relinquishes the slot on process exit, shortly after its last SSE.
        time.sleep(1)
    session.expect('resume', token)
    wrong = {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'wrong', 'content': 'x'}]}
    tools.request('tool ID mismatch', {**tools.data, 'messages': [*tools.data['messages'][:-1], wrong]}, 409)
    tools.expect('tool result', file_token)
    tools.user('Without calling any tool, repeat the code from your last response. Only the code.')
    tools.expect('resume after tool', file_token)
    print('PASS text, filtering, session continuity, tools and stream boundaries')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--restart', action='store_true', help='Restart the test worker between text turns')
    parser.add_argument('--capacity', action='store_true', help='Occupy both test slots and retry after HTTP 429')
    args = parser.parse_args()
    with NAS() as nas, nas.gateway() as (port, key):
        smoke(nas, port, key, args.restart, args.capacity)
