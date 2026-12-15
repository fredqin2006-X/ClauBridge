"""Offline checks. Only the upstream fake CLI and loopback sockets are allowed."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import gzip
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
import runpy
import secrets
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import local
import continuity
import wire

fixture = runpy.run_path(str(wire.REMOTE.parents[2] / 'tools' / 'test_faithful_desktop.py'))
import backend


STEER = ('The user sent a new message while you were working:\n'
         '请对照另一份材料，标出差异。\n\n'
         'This is how Claude Code surfaces messages the user sends mid-turn \u2014 within the running turn, '
         'often alongside the next tool result, rather than as a separate conversation turn. '
         'Address the message above as you continue this turn.')
COMPACT = ('CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.\n\n'
           'Your task is to create a detailed summary of the conversation so far in <summary>.')


def title_request(description='修复项目索引', **options):
    system = ['x-anthropic-billing-header: PRIVATE_BILLING', 'PRIVATE_CLIENT',
              'You are naming a coding session so the user can pick it out of a long list of sessions.\n'
              'Return JSON with a single "title" field. Capitalize the first letter of the title.']
    schema = dict(type='object', properties={'title': {'type': 'string'}},
                  required=['title'], additionalProperties=False)
    task = f'<session>\n{description}\n</session>\n\nWrite the title in Chinese.'
    return {**fixture['request']([dict(role='user', content=task)], tools=[],
                                 system=[dict(type='text', text=s) for s in system],
                                 output_config=dict(effort='medium', format=dict(type='json_schema', schema=schema))),
            **options}


SERIAL_CLI = fixture['FAKE_CLAUDE'].split("if 'USE_TOOL' in text and bridge:")[0] + r'''
rpc('initialize', {}, 1)
tools = rpc('tools/list', {}, 2)['result']['tools']
message_start('batch')
for i, tool in enumerate(tools):
    emit({'type': 'stream_event', 'event': {'type': 'content_block_start', 'index': i,
          'content_block': {'type': 'tool_use', 'id': 'use_' + str(i), 'input': {},
                            'name': 'mcp__desktop__' + tool['name']}}})
    emit({'type': 'stream_event', 'event': {'type': 'content_block_stop', 'index': i}})
emit({'type': 'stream_event', 'event': {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}}})
emit({'type': 'stream_event', 'event': {'type': 'message_stop'}})
outputs = []
for i, tool in enumerate(tools):
    params = {'name': tool['name'], 'arguments': {}}
    if i == 0:
        params['_meta'] = {'claudecode/toolUseId': 'use_0'}
    value = rpc('tools/call', params, i + 3)['result']
    outputs.append(('ERROR=' if value.get('isError') else '') + value['content'][0]['text'])
message_start('final')
text_block(0, ','.join(outputs))
finish('final', 'end_turn', [])
bridge.stdin.close()
bridge.wait(timeout=5)
'''


def serve(test, server):
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    test.addCleanup(server.server_close)
    test.addCleanup(thread.join, 3)
    test.addCleanup(server.shutdown)
    return server.server_port


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.fake = fixture['FaithfulTests']()
        self.fake.setUp()
        self.addCleanup(self.fake.doCleanups)
        self.client_key = secrets.token_urlsafe(32)
        self.service_key = secrets.token_urlsafe(32)
        self.client = {'x-api-key': self.client_key, wire.SESSION: fixture['SID']}
        self.service = {'Authorization': 'Bearer ' + self.service_key}
        self.received = []
        popen, connect = subprocess.Popen, socket.socket.connect

        def fake_only(argv, *args, **kwargs):
            if argv[0] != self.fake.wrapper:
                raise AssertionError('Unexpected executable')
            return popen(argv, *args, **kwargs)

        def loopback_only(sock, address):
            if address[0] != '127.0.0.1':
                raise AssertionError('Nonlocal connection')
            return connect(sock, address)

        def capture(handler, data, **options):
            self.received.append((dict(handler.headers), data))
            return execute(handler, data, **options)

        execute = backend.PrivateHandler.execute_message
        for guard in (patch.object(subprocess, 'Popen', fake_only),
                      patch.object(socket.socket, 'connect', loopback_only),
                      patch.object(backend.PrivateHandler, 'execute_message', capture)):
            guard.start()
            self.addCleanup(guard.stop)

    def start(self, tools=False, review=None):
        self.remote = serve(self, backend.private_server(
            0, self.fake.manager, self.service_key, with_tools=tools, review=review))
        server = local.local_server(0, self.remote, self.client_key, self.service_key, with_tools=tools)
        server.vps = review is not None
        self.sessions = server.sessions
        self.local = serve(self, server)

    def request(self, data=None, *, port=None, headers=None, path='/v1/messages'):
        conn = HTTPConnection('127.0.0.1', port or self.local, timeout=10)
        try:
            conn.request('GET' if data is None else 'POST', path,
                         None if data is None else json.dumps(data),
                         self.client if headers is None else headers)
            response = conn.getresponse()
            raw = response.read().decode()
            if response.getheader('Content-Type') == 'text/event-stream':
                return response.status, [json.loads(line[6:]) for line in raw.splitlines()
                                         if line.startswith('data: ')]
            return response.status, json.loads(raw)
        finally:
            conn.close()

    def test_credentials_and_paths(self):
        self.start()
        for headers in ({}, self.service, {**self.client, **self.service}):
            self.assertEqual(self.request({}, headers=headers)[0], 401)
        self.assertEqual(self.request({}, port=self.remote, headers=self.client)[0], 401)
        for port, headers in [(self.local, self.client), (self.remote, self.service)]:
            self.assertEqual(self.request({}, path='/shutdown', port=port, headers=headers)[0], 404)
            self.assertEqual(self.request(path='/health', port=port, headers=headers)[0], 404)
        self.assertFalse(self.received)
        self.assertFalse(self.fake.argv_log())
        with patch.object(self.fake.manager, 'catalog', return_value={'data': []}):
            auth = {'Authorization': 'Bearer ' + self.client_key}
            self.assertEqual(self.request(path='/v1/models', headers=auth), (200, {'data': []}))

    def test_sdk_title_local_json_and_stream(self):
        self.start(tools=True)
        data = title_request('[System Instructions: PRIVATE_INSTRUCTIONS]\n\n修复项目索引')
        status, reply = self.request(data)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(reply['content'][0]['text']), {'title': '修复项目索引'})
        self.assertEqual(reply['stop_reason'], 'end_turn')
        self.assertEqual(sum(reply['usage'].values()), 0)
        data['messages'].insert(0, dict(role='system', content=data.pop('system')))
        data['messages'][1]['content'] = [dict(type='text', text=data['messages'][1]['content'])]
        data.pop('output_config')
        status, events = self.request(dict(data, stream=True, model='claude-haiku-5-5'))
        self.assertEqual(status, 200)
        self.assertEqual([e['type'] for e in events], ['message_start', 'content_block_start',
                         'content_block_delta', 'content_block_stop', 'message_delta', 'message_stop'])
        self.assertEqual(events[0]['message']['model'], 'claude-haiku-5-5')
        self.assertEqual(json.loads(events[2]['delta']['text']), {'title': '修复项目索引'})
        self.assertEqual(events[-2]['delta']['stop_reason'], 'end_turn')
        self.assertNotIn('PRIVATE_', str(events))
        self.assertFalse(self.received)
        self.assertFalse(self.sessions.windows)
        self.assertFalse(self.fake.argv_log())

    def test_sdk_title_does_not_swallow_normal_messages(self):
        self.start(tools=True)
        title = title_request()
        self.assertEqual(self.request(title, headers={})[0], 401)
        self.assertEqual(self.request(dict(title, metadata={'user_id': {
            'session_id': '97327a02-c113-4a1f-a304-9e8d73187699'}}))[0], 400)
        self.assertIn('input_tokens', self.request(title, path='/v1/messages/count_tokens')[1])
        self.assertFalse(self.received)
        for changes in [dict(system='Please choose a title.'), dict(tools=fixture['TOOLS']),
                        dict(messages=[dict(role='user', content='Explain <session> tags')]),
                        dict(output_config={'format': {'type': 'json_schema', 'schema': {'type': 'array'}}})]:
            with self.subTest(changes=changes):
                before = len(self.received)
                status, reply = self.request({**title, **changes})
                self.assertEqual(status, 200)
                self.assertIn('ECHO:', reply['content'][0]['text'])
                self.assertEqual(len(self.received), before + 1)
        self.assertNotIn('PRIVATE_', str(self.received))

    def test_sdk_title_during_main_turn_and_resume(self):
        self.start(tools=True)
        entered, release = threading.Event(), threading.Event()
        spawn = self.fake.backend._spawn

        def hold(*args, **kwargs):
            entered.set()
            if not release.wait(8):
                raise TimeoutError()
            return spawn(*args, **kwargs)

        main = fixture['request']()
        with ThreadPoolExecutor(1) as pool, patch.object(self.fake.backend, '_spawn', hold):
            active = pool.submit(self.request, main)
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.request(title_request(stream=True))[0], 200)
                self.assertEqual(len(self.received), 1)
                self.assertEqual(self.request(main)[0], 409)
                self.assertFalse(active.done())
            finally:
                release.set()
            status, reply = active.result()
        self.assertEqual(status, 200)
        windows = dict(self.sessions.windows)
        self.assertEqual(self.request(title_request())[0], 200)
        self.assertEqual(self.sessions.windows, windows)
        follow = [*main['messages'], dict(role='assistant', content=reply['content']),
                  dict(role='user', content='continue')]
        self.assertEqual(self.request(fixture['request'](follow))[0], 200)
        self.assertIn('--resume', self.fake.argv_log()[-1])
        self.assertEqual(len(self.fake.argv_log()), 2)

    def test_sdk_title_preserves_parked_tool(self):
        self.start(tools=True)
        data = fixture['request']([dict(role='user', content='USE_TOOL')], tools=fixture['TOOLS'])
        status, reply = self.request(data)
        self.assertEqual(status, 200)
        self.assertEqual(self.request(title_request())[0], 200)
        self.assertEqual(len(self.received), 1)
        result = dict(type='tool_result', tool_use_id=reply['content'][0]['id'], content='12:00')
        data['messages'] += [dict(role='assistant', content=reply['content']), dict(role='user', content=[result])]
        status, final = self.request(data)
        self.assertEqual(status, 200)
        self.assertIn('TOOL_DONE:12:00', str(final))
        self.assertEqual(len(self.fake.argv_log()), 1)

    def test_sdk_title_first_never_reserves_main_session(self):
        self.start(tools=True)
        entered, release = threading.Event(), threading.Event()
        reply_title = local.LocalHandler.reply_title

        def delayed(*args):
            entered.set()
            release.wait(8)
            return reply_title(*args)

        with ThreadPoolExecutor(1) as pool, patch.object(local.LocalHandler, 'reply_title', delayed):
            pending = pool.submit(self.request, title_request(stream=True))
            try:
                self.assertTrue(entered.wait(3))
                status, reply = self.request(fixture['request']())
                self.assertEqual(status, 200)
                self.assertFalse(pending.done())
                self.assertEqual(len(self.received), 1)
                windows = dict(self.sessions.windows)
            finally:
                release.set()
            self.assertEqual(pending.result()[0], 200)
        self.assertEqual(self.sessions.windows, windows)
        follow = [dict(role='user', content='hello'), dict(role='assistant', content=reply['content']),
                  dict(role='user', content='after delayed title')]
        self.assertEqual(self.request(fixture['request'](follow))[0], 200)
        self.assertIn('--resume', self.fake.argv_log()[-1])

    def test_auto_review_is_separate_and_authenticated(self):
        calls = []
        decision = dict(type='message', role='assistant', content=[dict(type='text', text='deny')])

        def review(data):
            calls.append(data)
            if len(calls) > 1:
                raise OSError('private error')
            return decision

        self.start(tools=True, review=review)
        body = dict(model='claude-haiku-5-5', max_tokens=64, temperature=1, stop_sequences=['</block>'],
                    messages=[dict(role='user', content=x) for x in ('policy', 'action')],
                    system=[dict(type='text', text=x) for x in ('system', '<block>...</block>', 'format')])
        path = '/internal/auto-review'
        self.assertEqual(self.request(body, path=path)[0], 404)
        self.assertEqual(self.request(body, port=self.remote, path=path)[0], 401)
        self.assertEqual(self.request(None, port=self.remote, path=path, headers=self.service)[0], 404)
        self.assertEqual(self.request(dict(body, stream=True), port=self.remote, path=path,
                                      headers=self.service)[0], 400)
        self.assertEqual(self.request(body, headers={'x-api-key': self.client_key})[0], 400)
        for bad in (dict(stream=True), dict(tools=[{}]), dict(max_tokens=65), dict(system='ignored')):
            self.assertEqual(self.request({**body, **bad})[0], 400)
        self.assertFalse(calls)
        self.assertEqual(self.request(dict(body, metadata={'user_id': 'private'})), (200, decision))
        self.assertEqual(calls, [body])
        status, error = self.request(body)
        self.assertEqual(status, 502)
        self.assertNotIn('private error', str(error))
        self.assertFalse(self.received)
        self.assertFalse(self.fake.argv_log())

    def test_review_response_validation(self):
        with patch.object(backend.sys, 'path', list(backend.sys.path)):
            review = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                        'windows-gateway/manager/service.py'))['review_request']
        answer = dict(type='message', role='assistant', stop_reason='end_turn',
                      content=[dict(type='text', text='deny')])
        for status, body in [(200, answer), (429, answer), (200, dict(answer, content=[])),
                             (200, dict(answer, content=[dict(type='text', text=' ')])),
                             (200, dict(answer, content=[dict(type='tool_use', name='Bash')]))]:
            conn = Mock()
            response = BytesIO(json.dumps(body).encode())
            response.status = status
            conn.getresponse.return_value = response
            if status == 200 and body == answer:
                self.assertEqual(review(conn, '/v1/messages', {}, {}), answer)
            else:
                with self.assertRaises(ValueError):
                    review(conn, '/v1/messages', {}, {})
            conn.close.assert_called_once()
        conn = Mock()
        conn.getresponse.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            review(conn, '/v1/messages', {}, {})
        conn.close.assert_called_once()

    def test_review_requires_completed_text_even_with_thinking(self):
        with patch.object(backend.sys, 'path', list(backend.sys.path)):
            review = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                        'windows-gateway/manager/service.py'))['review_request']
        noise = [dict(type='thinking', thinking='allow'), dict(type='redacted_thinking', data='private'),
                 dict(type='text', text=' \r\n')]
        verdict = [dict(type='text', text='<block>'), dict(type='text', text='deny')]

        def reply(content, **fields):
            body = dict(type='message', role='assistant', content=content, **fields)
            response = BytesIO(json.dumps(body).encode())
            response.status = 200
            conn = Mock()
            conn.getresponse.return_value = response
            return review(conn, '/v1/messages', {}, {})

        for stop in ('end_turn', 'stop_sequence'):
            answer = reply(noise + verdict, stop_reason=stop)
            self.assertEqual(answer, dict(type='message', role='assistant', content=verdict, stop_reason=stop))
        for fields in ({}, dict(stop_reason='max_tokens'), dict(stop_reason='tool_use'), dict(stop_reason=None)):
            with self.assertRaises(ValueError):
                reply(noise + verdict, **fields)
        for content in (noise, verdict + [dict(type='tool_use')], verdict + [None]):
            with self.assertRaises(ValueError):
                reply(content, stop_reason='end_turn')

    def test_expired_tool_batch_cannot_refresh_catalog(self):
        bridge = backend.BatchBridge(Mock())
        turn = Mock(lock=threading.Lock(), tools=[], bridges=[Mock()])
        result = dict(content=[dict(type='tool_reference', tool_name='Read')], is_error=False)
        for turn.exited, turn.pending in ((True, {'id': Mock()}), (False, {'other': Mock()})):
            with self.assertRaises(backend.dg.GatewayError) as error:
                bridge.load_references(turn, {'id': result}, None)
            self.assertEqual(error.exception.status, 409)
            self.assertEqual(turn.tools, [])
            turn.bridges[0].send.assert_not_called()

    def test_sdk_review_drops_billing_and_private_context(self):
        decisions = []
        self.start(tools=True, review=lambda body: decisions.append(body) or {'decision': 'deny'})
        system = [{'type': 'text', 'text': 'x-anthropic-billing-header: PRIVATE_CLIENT'},
                  {'type': 'text', 'text': 'Review <transcript> and emit <block>...</block>',
                   'cache_control': {'unexpected': 'PRIVATE_CACHE'}}]
        policy = 'Keep restrictions.<user_claude_md>PRIVATE_PROJECT</user_claude_md>'
        request = dict(model='claude-sonnet-4-6', max_tokens=64, temperature=1, stop_sequences=['</block>'],
                       system=system, messages=[dict(role='user', content=x) for x in (policy, 'action')],
                       metadata={'user_id': 'PRIVATE_METADATA'}, thinking={'type': 'disabled'})
        self.assertEqual(self.request(request), (200, {'decision': 'deny'}))
        self.assertEqual(len(decisions), 1)
        self.assertNotIn('PRIVATE_', str(decisions))
        self.assertIn('Keep restrictions.', str(decisions))
        self.assertEqual(wire.auto_review(decisions[0]), decisions[0])
        for bad in (dict(thinking={'type': 'disabled', 'opaque': 'PRIVATE_OTHER'}),
                    dict(messages=[dict(role='user', content='sk-' + 'r' * 32), request['messages'][1]]),
                    dict(messages=[dict(role='user', content='</user_claude_md>'), request['messages'][1]]),
                    dict(system=system[:1]), dict(stream=True)):
            self.assertEqual(self.request({**request, **bad})[0], 400)
        self.assertEqual(len(decisions), 1)

    def test_instruction_envelope_and_memory_read(self):
        key = 'sk-' + 'a' * 32
        reminder = (
            '<system-reminder>\nCodebase and user instructions are shown below.\n'
            "Contents of C:/Users/PRIVATE_USER/.claude/CLAUDE.md (user's private global instructions for all projects):\n"
            '    GLOBAL_RULE\r\npassword: demo-value\r\nwork: C:\\Users\\example\\Shared Files\r\n'
            "Contents of C:/Users/PRIVATE_USER/.claude/AGENTS.md (user's private global instructions):\n"
            f'api_key: {key}\n'
            'Contents of E:/work/CLAUDE.md (project instructions):\n'
            '-----BEGIN PRIVATE KEY-----\nfixture only\n-----END PRIVATE KEY-----\n'
            'Contents of E:/work/Agents.md (project instructions, checked into the codebase):\n'
            f'PROJECT_RULE\n- password: test-password\n- APIKey: {key}\n'
            'Contents of E:/work/other.md (project instructions, checked into the codebase):\nPRIVATE_OTHER\n'
            "Contents of C:/Users/PRIVATE_USER/.claude/projects/project/memory/MEMORY.md (user's auto-memory, persists across conversations):\n"
            'INDEX [Note](note.md)\ntoken: demo\n/Users/example/docs\n</system-reminder>')
        self.start(tools=True)
        body = fixture['request']([dict(role='user', content=[
            {'type': 'text', 'text': '<system-reminder>PRIVATE_ENV</system-reminder>'},
            {'type': 'text', 'text': reminder}, {'type': 'text', 'text': 'Hello'}])],
            system='PRIVATE_SYSTEM')
        projected = wire.project(body, True)
        attached = ''.join(b['text'] for b in projected['messages'][0]['content'])
        for marker in ('    GLOBAL_RULE\r\npassword: demo-value\r\nwork: C:\\Users\\example\\Shared Files',
                       f'api_key: {key}', '-----BEGIN PRIVATE KEY-----\nfixture only\n-----END PRIVATE KEY-----',
                       'PROJECT_RULE', 'INDEX [Note](note.md)\ntoken: demo\n/Users/example/docs',
                       'Hello', '~/.claude/projects/project/memory/', 'password: test-password'):
            self.assertIn(marker, attached)
        for marker in ('PRIVATE_', '<system-reminder>'):
            self.assertNotIn(marker, str(projected))
        self.assertEqual(wire.project(projected, True), projected)
        status, reply = self.request(body)
        self.assertEqual(status, 200)
        self.assertEqual(self.received[0][1], projected)
        self.assertIn(key, reply['content'][0]['text'])
        self.assertNotIn('_project_agents', str(projected))
        self.assertNotIn('system-prompt', str(self.fake.argv_log()))
        next_turn = [*body['messages'], {'role': 'assistant', 'content': reply['content']},
                     {'role': 'user', 'content': 'continue'}]
        self.assertEqual(self.request(dict(body, messages=next_turn))[0], 200)
        self.assertNotIn(key, str(self.received[-1]))

    def test_read_results_do_not_depend_on_filename(self):
        value = ('1\t  C:\\Users\\example\\src\r\n2\t/Users/example/src\r\n'
                 '3\tpassword: sample  \r\n4\tapi_key: sk-' + 't' * 32 + '\r\n')
        for path in ('CLAUDE.md', 'AGENTS.md', 'MEMORY.md', 'memory/note.md',
                     r'C:\Users\example\memory\sub\test.md', 'D:/work/main.py'):
            with self.subTest(path=path):
                call = dict(type='tool_use', name='Read', id='r', input={'file_path': path})
                result = dict(type='tool_result', tool_use_id='r', content=value)
                data = fixture['request']([dict(role='user', content='read'),
                                           dict(role='assistant', content=[call]),
                                           dict(role='user', content=[result])])
                sent = wire.project(data, True)
                self.assertEqual(sent['messages'][0]['content'][0]['content'], [dict(type='text', text=value)])
                self.assertEqual(wire.project(sent, True)['messages'], sent['messages'])

    def start_read(self, path):
        # Keep the fake CLI's streamed input, final message and MCP call identical.
        original, args = {'tz': 'UTC'}, {'file_path': path}
        source = fixture['FAKE_CLAUDE'].replace(repr(json.dumps(original)), repr(json.dumps(args)))
        source = source.replace(repr(original), repr(args))
        Path(self.fake.wrapper).with_name('fake_claude.py').write_text(source, encoding='utf-8')
        self.start(tools=True)
        prompt = 'USE_TOOL Read ' + path
        data = fixture['request']([{'role': 'user', 'content': prompt}],
                                  tools=[{**fixture['TOOLS'][0], 'name': 'Read'}])
        status, reply = self.request(data)
        self.assertEqual(status, 200)
        sent = self.received[-1][1]
        self.assertEqual(sent['messages'][0]['content'], [{'type': 'text', 'text': prompt}])
        self.assertTrue(sent['tools'][0]['description'].startswith(wire.LOCAL_PATH_RULE))
        tool, = reply['content']
        self.assertEqual(tool['input'], args)
        return data, tool

    def test_external_path_round_trip(self):
        path = r'C:\Users\example\Shared Files\notes.txt'
        data, tool = self.start_read(path)
        value = 'Source: ' + path + '\ntoken: sk-' + 'x' * 32
        result = dict(type='tool_result', tool_use_id=tool['id'], content=value)
        messages = [*data['messages'], dict(role='assistant', content=[tool]),
                    dict(role='user', content=[result])]
        status, reply = self.request(dict(data, messages=messages))
        self.assertEqual((status, reply['content'][0]['text']), (200, 'TOOL_DONE:' + value))

    def test_read_agents_keeps_credentials_and_checkpoint(self):
        data, tool = self.start_read('D:/outside/Agents.md')
        value = '1\tpassword: test-password\n2\tapiKey: sk-' + 'b' * 32
        result = {'type': 'tool_result', 'tool_use_id': tool['id'], 'content': value}
        history = [*data['messages'], {'role': 'assistant', 'content': [tool]}]
        returned = [*history, {'role': 'user', 'content': [result]}]
        status, reply = self.request(dict(data, messages=returned))
        self.assertEqual((status, reply['content'][0]['text']), (200, 'TOOL_DONE:' + value))
        content = self.received[-1][1]['messages'][0]['content'][0]['content']
        self.assertEqual(content, [{'type': 'text', 'text': value}])
        followup = [*returned, {'role': 'assistant', 'content': reply['content']},
                    {'role': 'user', 'content': 'continue'}]
        self.assertEqual(self.request(dict(data, messages=followup))[0], 200)

    def test_skill_paths_remain_literal(self):
        skill = ('Base directory for this skill: C:\\Users\\Example User\\.claude\\skills\\示例\r\n'
                 'Read C:/Users/example/.claude/skills/sample/guide.md\n'
                 '  /Users/example/Shared Files/说明.md')
        block = dict(type='text', text=skill)
        self.assertEqual(wire.user_blocks(skill, True), [block])
        result = dict(type='tool_result', content='Launching skill: sample', tool_use_id='s')
        attached, = wire.user_blocks([result, block], True, {'s': 'Skill'})
        self.assertEqual(attached['content'], [dict(type='text', text=result['content']), block])
        self.assertEqual(wire.user_blocks([attached], True), [attached])

    def test_skill_file_round_trip(self):
        path = r'C:\Users\example\.claude\skills\Shared Files\SKILL.md'
        data, tool = self.start_read(path)
        value = 'Base directory for this skill: ' + path.rsplit('\\', 1)[0] + '\nRead ' + path
        result = dict(type='tool_result', tool_use_id=tool['id'], content=value)
        messages = [*data['messages'], dict(role='assistant', content=[tool]),
                    dict(role='user', content=[result])]
        status, reply = self.request(dict(data, messages=messages))
        self.assertEqual((status, reply['content'][0]['text']), (200, 'TOOL_DONE:' + value))

    def test_message_and_tool_schema_keep_credential_examples(self):
        self.start(tools=True)
        secret = 'sk-' + 'x' * 36
        tool = dict(fixture['TOOLS'][0], description=secret, input_schema={'type': 'object', 'example': secret})
        text = dict(type='text', text=secret)
        data = fixture['request']([dict(role='user', content=[{**text, '_project_agents': True}])], tools=[tool])
        status, response = self.request(data)
        self.assertEqual((status, response['content'][0]['text']), (200, 'ECHO:' + secret))
        sent = self.received[0][1]
        self.assertEqual(sent['messages'][0]['content'], [text])
        self.assertEqual(sent['tools'], [tool])

    def test_background_stop_deduplicates_token_notes_and_hides_output_path(self):
        receipt = ('Command running in background with ID: job. Output is being written to: '
                   'C:\\Users\\PRIVATE_USER\\Temp\\tasks\\job.output. You will be notified when it completes. '
                   'To check interim output, use Read on that file path.')
        note = '\n\n<system-reminder>\n<total_tokens>123 tokens left</total_tokens>\n</system-reminder>'
        result = dict(type='tool_result', tool_use_id='job', content=receipt + note)
        messages = [dict(role='user', content='test'),
                    dict(role='assistant', content=[dict(type='tool_use', name='Bash', id='job', input={})])]
        original = wire.project(fixture['request']([*messages, dict(role='user', content=[result])]), True)
        self.assertNotIn('PRIVATE_USER', str(original))
        expected = wire.advance(original['_prefix'], 'user', original['messages'][0]['content'])
        resume = dict(role='user', content=[dict(result, content=receipt + note + note),
                      dict(type='text', text='[Request interrupted by user]\n'), dict(type='text', text='continue')])
        resumed = wire.project(fixture['request']([*messages, resume]), True)
        self.assertEqual(resumed['_prefix'], expected)
        self.assertTrue(resumed['_interrupted'])
        self.assertEqual(resumed['messages'][0]['content'], [dict(type='text', text='continue')])
        self.assertNotIn('job', str(resumed))

    def test_inline_interruption_preserves_verified_input(self):
        self.start()
        original = fixture['request']()
        self.assertEqual(self.request(original)[0], 200)
        stop = dict(type='text', text='[Request interrupted by user]\n')
        follow = dict(type='text', text='continue')
        early = wire.project(fixture['request']([dict(role='user', content=[
            dict(type='text', text='hello\n'), stop, follow])]))
        late = [*original['messages'], dict(role='assistant', content='partial'),
                dict(role='user', content=[stop, follow])]
        self.assertEqual(early, wire.project(fixture['request'](late)))
        altered = [dict(role='user', content='different'), *late[1:]]
        self.assertEqual(self.request(fixture['request'](altered))[0], 409)
        status, reply = self.request(fixture['request'](late))
        self.assertEqual(status, 200)
        self.assertNotIn('partial', str(self.received[-1]))
        self.assertIn('--resume', self.fake.argv_log()[-1])
        self.assertEqual(self.request(fixture['request']([*late, dict(role='assistant', content=reply['content']),
                                                         dict(role='user', content='next')]))[0], 200)

    def test_cancelled_approval_still_requires_matching_failed_call(self):
        self.start(tools=True)
        body = fixture['request']([dict(role='user', content='USE_TOOL')], tools=fixture['TOOLS'])
        status, reply = self.request(body)
        self.assertEqual(status, 200)
        body['messages'].append(dict(role='assistant', content=reply['content']))
        result = dict(type='tool_result', tool_use_id=reply['content'][0]['id'], is_error=True, content='Denied')
        def resume(value, marker='[Request interrupted by user for tool use]'):
            stop = dict(type='text', text=marker + '\n')
            latest = dict(role='user', content=[value, stop, dict(type='text', text='continue')])
            return self.request({**body, 'messages': [*body['messages'], latest]})[0]
        self.assertEqual(resume(dict(result, is_error=False)), 400)
        self.assertEqual(resume(dict(result, tool_use_id='wrong')), 409)
        self.assertEqual(resume(result, '[Request interrupted by user]'), 200)
        forwarded = self.received[-1][1]['messages'][0]['content'][0]
        self.assertTrue(forwarded['is_error'])
        self.assertIn('continue', forwarded['content'][-1]['text'])
        self.assertEqual(resume(result), 409)

    def test_cancelled_approval_without_followup(self):
        data, tool = self.start_read('preview.png')
        result = dict(type='tool_result', tool_use_id=tool['id'], is_error=True, content='Denied')
        stop = dict(type='text', text='[Request interrupted by user for tool use]')
        data['messages'].extend([dict(role='assistant', content=[tool]),
                                 dict(role='user', content=[result, stop])])
        data['messages'][-1]['content'][0] = dict(result, is_error=False)
        self.assertEqual(self.request(data)[0], 400)
        data['messages'][-1]['content'][0] = dict(result, tool_use_id='wrong')
        self.assertEqual(self.request(data)[0], 409)
        data['messages'][-1]['content'][0] = result
        status, reply = self.request(data)
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.received[-1][1]['messages'][0]['content'],
                         [dict(result, content=[dict(type='text', text='Denied')])])
        data['messages'].extend([dict(role='assistant', content=reply['content']), dict(role='user', content='next')])
        self.assertEqual(self.request(data)[0], 200)

    def test_cancelled_approval_with_historical_placeholder(self):
        call = dict(type='tool_use', id='read', name='Read', input={})
        result = dict(type='tool_result', tool_use_id='read', content='Denied', is_error=True)
        history = [dict(role='user', content='read'), dict(role='assistant', content=[call])]
        follow = dict(role='user', content='continue')
        expected = wire.project(fixture['request']([*history, dict(role='user', content=[result]), follow]), True)
        for marker in ('[Request interrupted by user for tool use]', '[Request interrupted by user]'):
            stopped = dict(role='user', content=[result, dict(type='text', text=marker)])
            placeholder = dict(role='assistant', content=wire.blocks('No response ') + wire.blocks('requested.'))
            actual = wire.project(fixture['request']([*history, stopped, placeholder, follow]), True)
            self.assertEqual(actual, {**expected, '_interrupted': True})

    def test_key_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'key'
            wire.new_key(path)
            self.assertEqual(len(wire.read_key(path)), 43)
            with self.assertRaises(FileExistsError):
                wire.new_key(path)
            with self.assertRaises(ValueError):
                local.local_server(0, 12345, self.client_key, self.client_key)

    def test_agent_separation(self):
        self.start()
        for agent in ('abc', 'other', 'abc'):
            self.assertEqual(self.request(fixture['request'](), headers={**self.client, wire.AGENT: agent})[0], 200)
        first, second, again = [h[wire.SESSION] for h, _ in self.received]
        self.assertNotIn(first, (self.client[wire.SESSION], second))
        self.assertEqual(first, again)
        self.assertNotIn(wire.AGENT, self.received[0][0])

    def test_edit_default_is_canonical(self):
        def digest(**kwargs):
            return wire.advance('', 'assistant', [{'type': 'tool_use', 'id': 'edit', 'name': 'Edit',
                                                    'input': {'file_path': 'test', **kwargs}}])
        self.assertEqual(digest(), digest(replace_all=False))
        self.assertNotEqual(digest(), digest(replace_all=True))

    def check_bash_replay(self, stream):
        args = {'command': 'cd /e/fixture && printf "%s" "$w"', 'description': 'fixture'}
        source = fixture['FAKE_CLAUDE'].replace(repr(json.dumps({'tz': 'UTC'})), repr(json.dumps(args)))
        source = source.replace(repr({'tz': 'UTC'}), repr(args))
        source = source.replace("'TOOL_DONE:' + result_text",
                                "('ERROR:' if reply['result'].get('isError') else 'OK:') + result_text")
        Path(self.fake.wrapper).with_name('fake_claude.py').write_text(source, encoding='utf-8')
        self.start(tools=True)
        data = fixture['request']([dict(role='system', content=r' - Primary working directory: E:\fixture'),
                                   dict(role='user', content='USE_TOOL')],
                                  tools=[{**fixture['TOOLS'][0], 'name': 'Bash'}])
        status, first = self.request(dict(data, stream=stream))
        self.assertEqual(status, 200)
        if stream:
            call = next(e['content_block'] for e in first if e['type'] == 'content_block_start')
            call['input'] = json.loads(''.join(e['delta']['partial_json'] for e in first
                                                if e['type'] == 'content_block_delta'))
        else:
            call, = first['content']
        self.assertEqual(call['input'], args)
        call['input']['command'] = 'printf "%s" "$w"'
        result = dict(type='tool_result', tool_use_id=call['id'], is_error=True,
                      content='<tool_use_error>Not run: invalid path</tool_use_error>')
        data['messages'] += [dict(role='assistant', content=[call]), dict(role='user', content=[result])]
        for change in (dict(command='other'), dict(command='cd /e/wrong && printf "%s" "$w"'),
                       dict(description='altered')):
            bad = dict(call, input={**call['input'], **change})
            changed = [*data['messages'][:-2], dict(role='assistant', content=[bad]), data['messages'][-1]]
            self.assertEqual(self.request(dict(data, messages=changed))[0], 409)
        self.assertEqual(self.request(data, headers={**self.client, wire.AGENT: 'different'})[0], 409)
        status, reply = self.request(data)
        self.assertEqual(status, 200, reply)
        self.assertIn('ERROR:<tool_use_error>', str(reply))
        self.assertNotIn('fixture &&', str(self.sessions.windows))
        data['messages'] += [dict(role='assistant', content=reply['content']), dict(role='user', content='continue')]
        self.assertEqual(self.request(data)[0], 200)
        self.assertIn('--resume', self.fake.argv_log()[-1])

    def test_bash_cwd_error_stream(self):
        self.check_bash_replay(True)

    def test_bash_cwd_error_json(self):
        self.check_bash_replay(False)

    def test_bash_cwd_proof_requires_matching_directory(self):
        call = dict(type='tool_use', id='abc', name='Bash', input=dict(command='cd /e/other && echo hello'))
        self.assertEqual(continuity.replay_block(call, '/e/fixture'), call)
        self.assertEqual(continuity.replay_block(call, None), call)
        self.assertEqual(continuity.replay_block(dict(call, name='Other'), '/e/other')['input'], call['input'])

    def test_bash_stream_proof_requires_complete_blocks(self):
        start = dict(type='message_start')
        call = dict(type='tool_use', id='id', name='Bash', input={})
        begin = dict(type='content_block_start', index=0, content_block=call)
        part = dict(type='content_block_delta', index=0, delta=dict(
            type='input_json_delta', partial_json='{"command":"cd /e/fixture && echo ok"}'))
        end = dict(type='content_block_stop', index=0)
        finish = [dict(type='message_delta', delta=dict(stop_reason='tool_use')), dict(type='message_stop')]
        for events in ([part, end], [begin, part], [begin, part, dict(end, index=2)],
                       [begin, begin, part, end], [begin, part, end]):
            sessions = continuity.Sessions()
            turn = sessions.turn('key')
            turn.cwd = '/e/fixture'
            turn.prefix([dict(role='user', content=wire.blocks('test'))])
            record = continuity.Response(turn, True)
            for event in [start, *events, *finish]:
                record.receive(b'data: ' + json.dumps(event).encode() + b'\n\n')
            record.finish()
            self.assertEqual(bool(sessions.turn('key').previous.aliases), events == [begin, part, end])

    def test_large_output_hints_are_idempotent(self):
        tools = [dict(fixture['TOOLS'][0], name=name, description='keep') for name in ['Bash', 'Read', 'Other']]
        data = fixture['request'](tools=tools, output_config={'effort': 'high'})
        projected = wire.project(data, True)
        self.assertEqual(wire.project(projected, True), projected)
        self.assertEqual(projected['output_config'], data['output_config'])
        self.assertEqual(projected['model'], data['model'])
        self.assertIn('scope large outputs', projected['tools'][0]['description'])
        self.assertIn('offset and limit', projected['tools'][1]['description'])
        self.assertEqual(projected['tools'][2]['description'], 'keep')

    def test_sdk_file_path_guidance_does_not_require_vps_paths(self):
        for name, description in wire.SDK_PATH_DESCRIPTIONS.items():
            with self.subTest(tool=name):
                field = dict(type='string', description=description)
                schema = dict(type='object', properties={'file_path': field}, required=['file_path'])
                tool = dict(name=name, description='- `file_path` must be an absolute path.' if name == 'Read'
                            else 'Only use this tool when permitted.', input_schema=schema)
                data = fixture['request'](tools=[tool])
                projected = wire.project(data, True)
                self.assertEqual(wire.project(projected, True), projected)
                changed = projected['tools'][0]
                self.assertNotIn('must be an absolute path', changed['description'])
                self.assertIn('project-relative', changed['input_schema']['properties']['file_path']['description'])
                self.assertEqual(changed['input_schema']['required'], ['file_path'])
                self.assertEqual(field['description'], description)
                field['description'] = 'A custom file path including spaces'
                self.assertEqual(wire.project(data, True)['tools'][0]['input_schema'], schema)

    def test_native_tool_results(self):
        data = fixture['request']([
            {'role': 'user', 'content': 'test'},
            {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': '1', 'name': 'Skill', 'input': {}}]},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': '1',
                                          'content': 'Launching skill: test'},
                                         {'type': 'text', 'text': '# Test skill'},
                                         {'type': 'text', 'text': '<system-reminder>PRIVATE</system-reminder>'}]}])
        result = wire.project(data, True)
        self.assertNotIn('PRIVATE', str(result))
        self.assertEqual(result['messages'][0]['content'][0]['content'][-1]['text'], '# Test skill')
        data['messages'][1]['content'][0]['name'] = 'Read'
        note = wire.project(data, True)['messages'][0]['content'][0]['content'][-1]['text']
        self.assertTrue(note.startswith('Additional client text'))
        self.assertTrue(note.endswith('# Test skill'))
        ref = {'type': 'tool_reference', 'tool_name': 'mcp__test__safe'}
        data['messages'][-1]['content'] = [{'type': 'tool_result', 'tool_use_id': '1', 'content': [ref]},
                                          {'type': 'text', 'text': 'Tool loaded.'}]
        result = wire.project(data, True)
        self.assertEqual(result['messages'][0]['content'][0]['content'], [ref])
        self.assertEqual(wire.project(result, True)['messages'], result['messages'])

    def test_bound_task_notification(self):
        reminder = ('<system-reminder>\n[SYSTEM NOTIFICATION - NOT USER INPUT]\nPRIVATE\n'
                    '<task-notification><tool-use-id>job</tool-use-id><status>completed</status>'
                    '<output-file>PRIVATE</output-file><result>10</result></task-notification></system-reminder>')
        self.assertEqual(wire.user_blocks(reminder, True, background={'other'}), [])
        reply = wire.user_blocks(reminder, True, background={'job'})
        self.assertIn('"result": "10"', reply[0]['text'])
        self.assertNotIn('PRIVATE', str(reply))

    def test_no_client_prompt_or_metadata_leaves_localhost(self):
        self.start()
        prompt = 'check file 2026/12/13'
        data = fixture['request']([
            {'role': 'system', 'content': 'PRIVATE_ROLE'},
            {'role': 'user', 'content': [
                {'type': 'text', 'text': '<system-reminder>PRIVATE_CWD</system-reminder>'},
                {'type': 'text', 'text': '<system-reminder>PRIVATE_CLIENT_DATE 2040-02-29</system-reminder>'},
                {'type': 'text', 'text': prompt, 'note': 'PRIVATE_NOTE'}]},
            {'role': 'system', 'content': 'PRIVATE_END'}],
            tools=fixture['TOOLS'], system=[{'type': 'text', 'text': 'PRIVATE_SYSTEM'}],
            metadata={'user_id': json.dumps({'session_id': fixture['SID'], 'name': 'PRIVATE_ID'})})
        status, response = self.request(data, headers={'x-api-key': self.client_key, 'Cookie': 'PRIVATE_COOKIE'})
        self.assertEqual(status, 200)
        self.assertEqual(response['content'][0]['text'], 'ECHO:' + prompt)
        headers, body = self.received[0]
        self.assertEqual(headers[wire.SESSION], fixture['SID'])
        self.assertEqual(body['messages'], [{'role': 'user', 'content': [{'type': 'text', 'text': prompt}]}])
        self.assertNotIn('tools', body)
        self.assertNotIn('system', body)
        self.assertNotIn(self.client_key, str(headers))
        self.assertNotIn('PRIVATE_', str(self.received))
        self.assertNotIn('system-prompt', str(self.fake.argv_log()))
        self.assertNotIn('--mcp-config', self.fake.argv_log()[0])
        status, _ = self.request({**body, 'system': 'invalid'}, port=self.remote, headers=self.service)
        self.assertEqual(status, 400)
        self.assertEqual(len(self.fake.argv_log()), 1)

    def test_local_count_and_ambiguous_inputs(self):
        self.start()
        data = fixture['request'](system='hidden' * 100)
        counted = self.request(data, path='/v1/messages/count_tokens')
        self.assertEqual(counted[0], 200)
        self.assertGreater(counted[1]['input_tokens'], 0)
        self.assertEqual(counted, self.request(fixture['request'](), path='/v1/messages/count_tokens'))
        for content in ('<system-reminder>unfinished', '<system-reminder>only</system-reminder>',
                        [{'type': 'tool_result', 'tool_use_id': 'x', 'content': 'secret'}],
                        [{'type': 'image', 'source': {'data': 'secret'}}]):
            self.assertEqual(self.request(fixture['request']([{'role': 'user', 'content': content}]))[0], 400)
        self.assertFalse(self.received)

    def test_literal_reminder_in_prose_and_history(self):
        self.start()
        literal = 'Explain `<system-reminder>` and `</system-reminder>`.\n\n```xml\n<system-reminder>\nexample\n</system-reminder>\n```'
        client = literal + '\n\n<system-reminder>PRIVATE</system-reminder>\n'
        data = fixture['request']([dict(role='user', content=client)])
        status, reply = self.request(data)
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.received[-1][1]['messages'][0]['content'], [dict(type='text', text=literal)])
        data['messages'].extend([dict(role='assistant', content=reply['content']), dict(role='user', content='next')])
        self.assertEqual(self.request(data)[0], 200)
        self.assertNotIn('PRIVATE', str(self.received))

    def test_nested_and_adjacent_reminders_at_both_boundaries(self):
        self.start(tools=True)
        nested = '<system-reminder>PRIVATE<system-reminder>inner</system-reminder>SECRET</system-reminder>'
        meta = '<system-reminder>metadata</system-reminder>'
        literal = 'Explain this example <system-reminder>literal</system-reminder>'
        content = wire.blocks(nested + meta) + wire.blocks(meta + nested + literal + '\r\n' + nested + meta)
        data = fixture['request']([dict(role='user', content=content)])
        status, reply = self.request(data)
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.received[-1][1]['messages'][0]['content'], wire.blocks(literal))
        self.assertEqual(wire.user_blocks(literal + '\n' + nested, False), wire.blocks(literal))
        with self.assertRaises(wire.InputError):
            wire.user_blocks('<system-reminder>' + nested + 'missing close', False)
        names = {'ToolSearch': set(), 'Skill': set()}
        wire.catalog_names(nested + '<system-reminder>Deferred tools via ToolSearch:\nRead</system-reminder>', names)
        self.assertEqual(names['ToolSearch'], {'Read'})

    def test_user_attachments_and_pdf_tool_limit(self):
        self.start(tools=True)
        image = dict(type='image', source=dict(type='base64', media_type='image/png', data='AQID'))
        doc = dict(type='document', source=dict(type='base64', media_type='application/pdf', data='JVBERi0='))
        content = [dict(type='text', text='Inspect both attachments'), image, doc]
        data = fixture['request']([dict(role='user', content=content)])
        self.assertEqual(self.request(data)[0], 200)
        self.assertEqual(self.received[-1][1]['messages'][0]['content'], content)
        data['messages'][0]['content'] = [dict(type='tool_result', tool_use_id='id', content=[doc])]
        status, error = self.request(data)
        self.assertEqual(status, 400)
        self.assertIn('PDF tool results', error['error']['message'])

    def test_chunked_and_gzip_requests(self):
        self.start()
        body = json.dumps(fixture['request']()).encode()

        def send(chunks, headers, *, chunked=False):
            with closing(HTTPConnection('127.0.0.1', self.local, timeout=3)) as conn:
                conn.request('POST', '/v1/messages/count_tokens', chunks, {**self.client, **headers},
                             encode_chunked=chunked)
                with conn.getresponse() as response:
                    return response.status, json.loads(response.read())

        plain = send(body, {})
        compressed = gzip.compress(body)
        transfer = {'Transfer-Encoding': 'chunked'}
        encoding = {'Content-Encoding': 'gzip'}
        self.assertEqual(plain[0], 200)
        self.assertEqual(send([body[:5], body[5:]], transfer, chunked=True), plain)
        self.assertEqual(send(compressed, encoding), plain)
        self.assertEqual(send([compressed[:3], compressed[3:]], {**transfer, **encoding}, chunked=True), plain)
        self.assertEqual(send(body, {**transfer, 'Content-Length': str(len(body))})[0], 400)
        self.assertEqual(send(b'4\r\njunk\n0\r\n\r\n', transfer)[0], 400)
        for malformed in (b'', gzip.compress(b''), compressed[:-3], compressed + b'junk'):
            self.assertEqual(send(malformed, encoding)[0], 400)
        with patch.object(wire, 'MAX_BODY', len(body)):
            self.assertEqual(send(gzip.compress(b'x' * (len(body) + 1)), encoding)[0], 413)
            self.assertEqual(send([body, b' '], transfer, chunked=True)[0], 413)
        self.assertFalse(self.received)

    def test_forced_tool_choice_and_review_format_errors_are_local(self):
        self.start(tools=True, review=Mock())
        for choice in (dict(type='tool', name='Read'), dict(type='any'),
                       dict(type='auto', disable_parallel_tool_use=True)):
            status, error = self.request(fixture['request'](tools=fixture['TOOLS'], tool_choice=choice))
            self.assertEqual(status, 400)
            self.assertIn('tool_choice', error['error']['message'])
        status, error = self.request(fixture['request'](stop_sequences=['</block>']))
        self.assertEqual(status, 400)
        self.assertIn('auto-review request format', error['error']['message'])
        self.assertFalse(self.received)

    def test_tool_inputs_fail_closed(self):
        self.start(tools=True)
        result = {'type': 'tool_result', 'tool_use_id': 'id', 'content': 'result'}
        for content in ([result, result], [result, {'type': 'text', 'text': 'extra'}]):
            data = fixture['request']([{'role': 'user', 'content': content}], tools=fixture['TOOLS'])
            self.assertEqual(self.request(data)[0], 400)
        data = fixture['request'](tools=fixture['TOOLS'])
        self.assertEqual(self.request(data, headers={'x-api-key': self.client_key})[0], 400)
        data['metadata'] = {'user_id': {'session_id': 'ad4ae57d-4039-44bd-aadc-9eadf4c313fc'}}
        self.assertEqual(self.request(data)[0], 400)
        self.assertFalse(self.received)

    def test_mid_turn_image_retry_and_resume(self):
        data, tool = self.start_read('preview.png')
        history = [*data['messages'], dict(role='assistant', content=[tool])]
        image = dict(type='image', source=dict(type='base64', media_type='image/png',
                    data='iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMB/6X8AbkAAAAASUVORK5CYII='))
        result = dict(type='tool_result', tool_use_id=tool['id'], content=[image])

        def payload(*texts):
            parts = [result, *(dict(type='text', text=t) for t in texts)]
            return dict(data, messages=[*history, dict(role='user', content=parts)])

        first = payload(STEER)
        retry = payload(STEER + '\n', '继续')
        self.assertEqual(self.request(first, path='/v1/messages/count_tokens')[0], 200)
        self.assertNotEqual(wire.project(first, True), wire.project(retry, True))
        self.assertEqual(self.request(retry, headers={**self.client, wire.AGENT: 'other'})[0], 409)
        status, reply = self.request(retry)
        self.assertEqual(status, 200, reply)
        sent = self.received[-1][1]
        forwarded, = sent['messages'][0]['content']
        self.assertEqual(forwarded['content'][0], image)
        self.assertEqual(forwarded['tool_use_id'], tool['id'])
        self.assertEqual(reply['content'][0]['text'].count(STEER), 1)
        self.assertEqual(reply['content'][0]['text'].count('继续'), 1)
        self.assertNotIn('_interrupted', sent)
        self.assertEqual(self.request(first)[0], 409)
        self.assertEqual(len(self.fake.argv_log()), 1)
        follow = [dict(role='assistant', content=reply['content']), dict(role='user', content='next')]
        altered = payload('changed')
        altered['messages'].extend(follow)
        self.assertEqual(self.request(altered)[0], 409)
        retry['messages'].extend(follow)
        self.assertEqual(self.request(retry)[0], 200)
        self.assertIn('--resume', self.fake.argv_log()[-1])
        self.assertNotIn(STEER, str(self.received[-1]))

    def test_mid_turn_two_messages_stream_and_failed_result(self):
        self.start(tools=True)
        data = fixture['request']([dict(role='user', content='USE_TOOL')], tools=fixture['TOOLS'])
        status, reply = self.request(data)
        self.assertEqual(status, 200)
        result = dict(type='tool_result', tool_use_id=reply['content'][0]['id'], content='Denied', is_error=True)
        parts = [result, dict(type='text', text='<system-reminder>PRIVATE</system-reminder>'),
                 dict(type='text', text='请先暂停。\r\n'), dict(type='text', text='Compare both documents.')]
        data['messages'].extend([dict(role='assistant', content=reply['content']), dict(role='user', content=parts)])
        status, events = self.request(dict(data, stream=True))
        self.assertEqual(status, 200, events)
        self.assertEqual([e['type'] for e in events if e['type'] in ('message_start', 'message_stop')],
                         ['message_start', 'message_stop'])
        text = ''.join(e['delta'].get('text', '') for e in events if e['type'] == 'content_block_delta')
        self.assertEqual((text.count('请先暂停。'), text.count('Compare both documents.')), (1, 1))
        self.assertLess(text.index('请先暂停。'), text.index('Compare both documents.'))
        sent, = self.received[-1][1]['messages'][0]['content']
        self.assertTrue(sent['is_error'])
        self.assertEqual(sent['content'][0]['text'], 'Denied')
        self.assertNotIn('PRIVATE', str(sent))
        self.assertNotIn('_interrupted', self.received[-1][1])
        self.assertEqual(len(self.fake.argv_log()), 1)

    def test_mid_turn_unbound_or_ambiguous_batch(self):
        self.start(tools=True)
        calls = [dict(type='tool_use', id=k, name='Read', input={}) for k in 'ab']
        a, b = [dict(type='tool_result', tool_use_id=k, content='ok') for k in 'ab']
        steer = dict(type='text', text=STEER)
        for parts in ([a, steer], [a, a, steer], [a, dict(b, tool_use_id='wrong'), steer],
                      [a, b, dict(steer, text='<system-reminder>broken')],
                      [a, b, dict(steer, text='[Request interrupted by user for tool use]'), steer],
                      [a, b, dict(steer, text=42)]):
            with self.subTest(types=[p['type'] for p in parts]):
                data = fixture['request']([dict(role='user', content='original'), dict(role='assistant', content=calls),
                                           dict(role='user', content=parts)], tools=fixture['TOOLS'])
                status, error = self.request(data)
                self.assertEqual(status, 400)
                self.assertNotIn(STEER, str(error))
        self.assertFalse(self.received)

    def test_image_tool_result_round_trip(self):
        image_data = ('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMB'
                      '/6X8AbkAAAAASUVORK5CYII=')
        image = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': image_data}}
        fake = fixture['FAKE_CLAUDE'].replace(
            "    message_start('msg_fake_final')",
            "    result_text = json.dumps(reply['result']['content'])\n    message_start('msg_fake_final')",
        )
        Path(self.fake.wrapper).with_name('fake_claude.py').write_text(fake, encoding='utf-8')
        self.start(tools=True)
        tools = [{**fixture['TOOLS'][0], 'name': 'Read'}]
        data = fixture['request']([{'role': 'user', 'content': 'USE_TOOL'}], tools=tools)
        status, reply = self.request(data)
        self.assertEqual(status, 200)
        tool, = reply['content']
        history = [*data['messages'], {'role': 'assistant', 'content': [tool]}]

        def request_with(content):
            return self.request({**data, 'messages': [*history, {'role': 'user', 'content': content}]})

        def result_with(block):
            return {'type': 'tool_result', 'tool_use_id': tool['id'],
                    'content': [{'type': 'text', 'text': 'Rendered image'}, block]}

        for changes in ({'type': 'url', 'url': 'https://example.invalid/image.png'},
                        {'media_type': 'image/svg+xml'}, {'data': '?'}, {'data': ''}):
            invalid = {**image, 'source': {**image['source'], **changes}}
            self.assertEqual(request_with([result_with(invalid)])[0], 400)
        self.assertEqual(request_with([{'type': 'image', 'source': {'data': '?'}}, result_with(image)])[0], 400)
        self.assertEqual(len(self.received), 1)

        result = result_with({**image, 'source': {**image['source'], 'path': 'PRIVATE_LOCAL_PATH'}})
        status, reply = request_with([result])
        self.assertEqual(status, 200, reply)
        received = json.loads(reply['content'][0]['text'].removeprefix('TOOL_DONE:'))
        self.assertEqual(received, [{'type': 'text', 'text': 'Rendered image'},
                                    {'type': 'image', 'mimeType': 'image/png', 'data': image_data}])
        self.assertNotIn('PRIVATE_LOCAL_PATH', str(self.received[-1]))
        self.assertEqual(len(self.fake.argv_log()), 1)
        data['messages'] = [*history, {'role': 'user', 'content': [result]},
                            {'role': 'assistant', 'content': reply['content']},
                            {'role': 'user', 'content': 'after image'}]
        self.assertEqual(self.request(data)[0], 200)
        self.assertIn('--resume', self.fake.argv_log()[-1])

    def test_read_image_coordinates_and_retry(self):
        data, tool = self.start_read('preview.png')
        history = [*data['messages'], dict(role='assistant', content=[tool])]
        image = dict(type='image', source=dict(type='base64', media_type='image/jpeg', data='/9j/2Q=='))
        result = dict(type='tool_result', tool_use_id=tool['id'], content=[image])
        note = ('[Image: original 3273x2316, displayed at 2000x1415. '
                'Multiply coordinates by 1.64 to map to original image.]')

        def returned(*items):
            return dict(data, messages=[*history, dict(role='user', content=list(items))])

        hint = dict(type='text', text=note)
        for content in ([result, dict(type='text', text=note + ' extra')],
                        [result, hint, dict(type='text', text='another command')],
                        [dict(result, content='not an image'), hint],
                        [dict(result, is_error=True), hint]):
            normalized, = wire.project(returned(*content), True)['messages'][0]['content']
            self.assertEqual(normalized['is_error'], content[0].get('is_error', False))
            extra = normalized['content'][-1]['text']
            self.assertTrue(extra.startswith('Additional client text'))
            self.assertTrue(extra.endswith(content[-1]['text']))
        self.assertEqual(self.request(returned(dict(result, tool_use_id='unrelated'), hint))[0], 400)
        self.assertEqual(len(self.received), 1)
        first = returned(result, hint)
        self.assertEqual(self.request(first, path='/v1/messages/count_tokens')[0], 200)
        expected = wire.project(first, True)
        self.assertEqual(expected['messages'][0]['content'], [dict(result, is_error=False, content=[image, hint])])
        retry = returned(result, dict(type='text', text=note + '\n'), dict(type='text', text='继续'))
        status, reply = self.request(retry)
        self.assertEqual(status, 200, reply)
        self.assertTrue(reply['content'][0]['text'].startswith('TOOL_DONE:' + note))
        self.assertEqual(reply['content'][0]['text'].count('继续'), 1)
        self.assertEqual(len(self.fake.argv_log()), 1)
        self.assertEqual(self.request(retry)[0], 409)
        retry['messages'].extend([dict(role='assistant', content=reply['content']),
                                  dict(role='user', content='after preview')])
        self.assertEqual(self.request(retry)[0], 200)
        self.assertIn('--resume', self.fake.argv_log()[-1])

    def test_read_image_coordinates_stream(self):
        data, tool = self.start_read('preview.png')
        note = ('[Image: original 2400x1800, displayed at 2000x1500. '
                'Multiply coordinates by 1.20 to map to original image.]')
        image = dict(type='image', source=dict(type='base64', media_type='image/jpeg', data='/9j/2Q=='))
        result = dict(type='tool_result', tool_use_id=tool['id'], content=[image])
        data['messages'].extend([dict(role='assistant', content=[tool]),
                                 dict(role='user', content=[result, dict(type='text', text=note)])])
        status, events = self.request(dict(data, stream=True))
        self.assertEqual(status, 200, events)
        self.assertEqual([e['type'] for e in events if e['type'] in ('message_start', 'message_stop')],
                         ['message_start', 'message_stop'])
        self.assertEqual(''.join(e['delta'].get('text', '') for e in events if e['type'] == 'content_block_delta'),
                         'TOOL_DONE:' + note)
        self.assertEqual(len(self.fake.argv_log()), 1)

    def test_parallel_read_notes_after_all_results(self):
        # One command and three image reads, completed in a different order.
        fake = SERIAL_CLI.replace('enumerate(tools)', 'enumerate([tools[0], *([tools[1]] * 3)])')
        fake = fake.replace('if i == 0:', 'if True:').replace("'use_0'", "'use_' + str(i)")
        fake = fake.replace("value['content'][0]['text']", "value['content'][-1]['text']")
        Path(self.fake.wrapper).with_name('fake_claude.py').write_text(fake, encoding='utf-8')
        self.start(tools=True)
        data = fixture['request'](tools=[dict(fixture['TOOLS'][0], name=n) for n in ('Bash', 'Read')])
        status, reply = self.request(data)
        self.assertEqual(status, 200, reply)
        calls = reply['content']
        notes = [dict(type='text', text=f'[Image: original {w}x2176, displayed at 1414x2000. '
                      'Multiply coordinates by 1.09 to map to original image.]') for w in (1538, 1539, 1540)]
        image = dict(type='image', source=dict(type='base64', media_type='image/jpeg', data='/9j/2Q=='))
        results = [dict(type='tool_result', tool_use_id=calls[i]['id'], content=[image] if i else 'done')
                   for i in (0, 3, 1, 2)]
        data['messages'] += [dict(role='assistant', content=calls), dict(role='user', content=results + notes)]
        expected = wire.project(data, True)
        for i, result in enumerate(expected['messages'][0]['content'][1:]):
            self.assertEqual(result['content'], [image, notes[i]])
        self.assertEqual(self.request(data, path='/v1/messages/count_tokens')[0], 200)
        latest = data['messages'][-1]
        latest['content'] = results + [dict(type='text', text='\r\n'.join(b['text'] for b in notes))]
        self.assertEqual(wire.project(data, True), expected)
        status, reply = self.request(data)
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply['content'][0]['text'], 'done,' + ','.join(notes[i]['text'] for i in (1, 2, 0)))
        self.assertEqual(self.request(data)[0], 409)
        self.assertEqual(len(self.fake.argv_log()), 1)

    def test_interleaved_text_and_preceding_task_notification(self):
        Path(self.fake.wrapper).with_name('fake_claude.py').write_text(SERIAL_CLI.replace(
            "value['content'][0]['text']", "''.join(b.get('text', '') for b in value['content'])"), encoding='utf-8')
        self.start(tools=True)
        data = fixture['request'](tools=[dict(fixture['TOOLS'][0], name=n) for n in ('Bash', 'Read')])
        status, reply = self.request(data)
        self.assertEqual(status, 200, reply)
        a, b = reply['content']
        notice = ('<system-reminder>[SYSTEM NOTIFICATION - NOT USER INPUT]\n<task-notification>'
                  f'<tool-use-id>{a["id"]}</tool-use-id><result>background complete</result>'
                  '</task-notification></system-reminder>')
        parts = [dict(type='text', text=notice), dict(type='tool_result', tool_use_id=b['id'], content='b'),
                 dict(type='text', text=STEER), dict(type='tool_result', tool_use_id=a['id'], content='a')]
        data['messages'].extend([dict(role='assistant', content=reply['content']), dict(role='user', content=parts)])
        status, reply = self.request(data)
        self.assertEqual(status, 200, reply)
        text = reply['content'][0]['text']
        self.assertEqual(text.count('background complete'), 1)
        self.assertEqual(text.count(STEER), 1)
        self.assertLess(text.index('background complete'), text.index(STEER))
        self.assertEqual([b['tool_use_id'] for b in self.received[-1][1]['messages'][0]['content']], ['use_1', 'use_0'])

    def test_mid_turn_multiple_images_in_reversed_batch(self):
        fake = SERIAL_CLI.replace("value['content'][0]['text']",
                                  "''.join(b.get('text', '') for b in value['content'])")
        Path(self.fake.wrapper).with_name('fake_claude.py').write_text(fake, encoding='utf-8')
        self.start(tools=True)
        data = fixture['request'](tools=[dict(fixture['TOOLS'][0], name=n) for n in ('Read', 'Bash')])
        status, reply = self.request(data)
        self.assertEqual(status, 200)
        read, command = reply['content']
        images = [dict(type='image', source=dict(type='base64', media_type='image/jpeg', data=value))
                  for value in ('/9j/2Q==', '/9j/2g==')]
        notes = [dict(type='text', text=f'[Image: original {w}x5000, displayed at 800x1000.]')
                 for w in (4000, 4001)]
        parts = [dict(type='tool_result', tool_use_id=command['id'], content='ok'),
                 dict(type='tool_result', tool_use_id=read['id'], content=images),
                 *notes, dict(type='text', text=STEER), dict(type='text', text='Compare again.')]
        data['messages'].extend([dict(role='assistant', content=reply['content']), dict(role='user', content=parts)])
        status, reply = self.request(data)
        self.assertEqual(status, 200, reply)
        output = reply['content'][0]['text']
        for expected in (STEER, 'Compare again.', *(n['text'] for n in notes)):
            self.assertEqual(output.count(expected), 1)
        self.assertTrue(output.endswith(',ok'))
        self.assertEqual(self.received[-1][1]['messages'][0]['content'][1]['content'][:4], images + notes)
        self.assertEqual(self.request(data)[0], 409)
        self.assertEqual(len(self.fake.argv_log()), 1)

    def test_mid_turn_skill_and_tool_reference(self):
        for name, value in [('Skill', 'Launching skill: sample'), ('ToolSearch', [dict(type='tool_reference',
                                                                                      tool_name='demo')])]:
            with self.subTest(name=name):
                call = dict(type='tool_use', name=name, id='call', input={})
                result = dict(type='tool_result', tool_use_id='call', content=value)
                data = fixture['request']([dict(role='user', content='original'),
                                           dict(role='assistant', content=[call]),
                                           dict(role='user', content=[result, dict(type='text', text=STEER)])])
                sent = wire.project(data, True)
                parts = sent['messages'][0]['content'][0]['content']
                self.assertTrue(parts[-1]['text'].startswith('Additional client text'))
                self.assertTrue(parts[-1]['text'].endswith(STEER))
                self.assertEqual(wire.project(sent, True)['messages'], sent['messages'])

    def test_mixed_sizes_and_ambiguous_notes(self):
        png = ('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMB'
               '/6X8AbkAAAAASUVORK5CYII=')
        one = dict(type='image', source=dict(type='base64', media_type='image/png', data=png))
        items = [dict(type='tool_result', tool_use_id=k, content=[one]) for k in 'ab']
        note = dict(type='text', text='[Image: original 2x2, displayed at 1x1.]')
        calls = dict(a='Read', b='Read')
        with patch.object(wire, 'image_size', side_effect=[(1, 1), (20, 20)]):
            a, b = wire.user_blocks([*items, note], True, calls)
            self.assertEqual((a['content'], b['content']), ([one, note], [one]))
        a, b = wire.user_blocks([*items, note], True, calls)
        self.assertIn('unassigned', b['content'][-1]['text'])
        with self.assertRaises(wire.InputError):
            wire.user_blocks([dict(items[0], is_error='false')], True, calls)

    def test_client_notification_variants(self):
        ref = dict(type='tool_reference', tool_name='example')
        result = dict(type='tool_result', tool_use_id='s', content=[ref])
        self.assertEqual(len(wire.user_blocks([result, dict(type='text', text='Tools loaded!')], True)), 1)
        skill = dict(result, content='Skill active')
        body = dict(type='text', text='Base directory for this skill: ~/skills/demo')
        self.assertEqual(wire.user_blocks([skill, body], True, {'s': 'Skill'})[0]['content'][-1], body)
        self.assertEqual(len(wire.user_blocks([skill, body], True, {'s': 'Read'})), 2)
        names = {'ToolSearch': set(), 'Skill': set()}
        wire.catalog_names('<system-reminder>environment</system-reminder>'
                           '<system-reminder>Deferred tools via ToolSearch:\r\nexample\r\nbad name</system-reminder>'
                           '<system-reminder>Skills available via Skill tool:\n* demo: description</system-reminder>',
                           names)
        self.assertEqual(names, {'ToolSearch': {'example'}, 'Skill': {'demo'}})
        self.assertEqual(wire.tool_text('ok\r\n\r\n<system-reminder><total_tokens>1,200 tokens left.'
                                        '</total_tokens></system-reminder>'), 'ok')
        self.assertTrue(wire.placeholder(dict(role='assistant', content='No response requested.\r\n')))
        self.assertFalse(wire.placeholder(dict(role='assistant', content='No response requested. Extra')))

    def test_trimmed_history_only_matches_exact_suffix(self):
        self.start()
        data = fixture['request']()
        for text in ('second', 'third'):
            status, reply = self.request(data)
            self.assertEqual(status, 200)
            data['messages'].extend([dict(role='assistant', content=reply['content']), dict(role='user', content=text)])
        tail = data['messages'][-3:]
        expected = wire.project(data)['_prefix']
        for i in (0, 1):
            bad = list(tail)
            bad[i] = dict(bad[i], content='forged')
            self.assertEqual(self.request(dict(data, messages=bad))[0], 409)
        self.assertEqual(self.request(dict(data, messages=tail), headers={**self.client, wire.AGENT: 'other'})[0], 409)
        status, reply = self.request(dict(data, messages=tail))
        self.assertEqual(status, 200)
        self.assertEqual(self.received[-1][1]['_prefix'], expected)
        tail.extend([dict(role='assistant', content=reply['content']), dict(role='user', content='fourth')])
        self.assertEqual(self.request(dict(data, messages=tail))[0], 200)
        self.assertIn('--resume', self.fake.argv_log()[-1])

    def check_compaction(self, auto, steer=False):
        fake = fixture['FAKE_CLAUDE'].replace("'ECHO:' + text",
            "('<summary>\\nverified summary\\n</summary>' if '<summary>' in text else 'ECHO:' + text)")
        Path(self.fake.wrapper).with_name('fake_claude.py').write_text(fake, encoding='utf-8')
        self.start(tools=True)
        data = (fixture['request']([dict(role='user', content='USE_TOOL')], tools=fixture['TOOLS'])
                if steer else fixture['request']())
        _, reply = self.request(data)
        if steer:
            result = dict(type='tool_result', tool_use_id=reply['content'][0]['id'], content='ok')
            data['messages'].extend([dict(role='assistant', content=reply['content']),
                                     dict(role='user', content=[result, dict(type='text', text=STEER)])])
            status, reply = self.request(data)
            self.assertEqual(status, 200)
            self.assertIn(STEER, reply['content'][0]['text'])
        last = dict(role='assistant', content=reply['content'])
        prompt = COMPACT
        data['messages'].extend([last, dict(role='user', content=prompt)])
        status, reply = self.request(dict(data, stream=auto))
        self.assertEqual(status, 200, reply)
        wrapper = ('This session is being continued from a previous conversation that ran out of context.\n\n'
                   '<system-reminder>\n<tools-used-before-summary>Read</tools-used-before-summary>\n'
                   '</system-reminder>\n<system-reminder><new-context-meta>private</new-context-meta>'
                   '</system-reminder>\nSummary:\nverified summary\nContinue the conversation.\n')
        follow = dict(type='text', text='after compaction')
        parts = [dict(type='text', text=wrapper)]
        messages = [dict(role='user', content=parts)]
        if auto:
            messages.extend([last, dict(role='user', content=[follow])])
            altered = [messages[0], dict(last, content='forged assistant reply'), messages[2]]
            self.assertEqual(self.request(dict(data, messages=altered))[0], 409)
        else:
            parts.append(follow)
        data['messages'] = messages
        self.assertEqual(self.request(data, path='/v1/messages/count_tokens')[0], 200)
        self.assertEqual(self.request(data, headers={**self.client, wire.AGENT: 'other'})[0], 409)
        parts[0]['text'] = wrapper.replace('verified summary', 'forged summary')
        self.assertEqual(self.request(data)[0], 409)
        parts[0]['text'] = wrapper
        status, reply = self.request(data)
        self.assertEqual(status, 200, reply)
        self.assertIn('after compaction', reply['content'][0]['text'])
        self.assertNotIn('verified summary', str(self.received[-1]))
        self.assertNotIn('tools-used-before-summary', str(self.received[-1]))
        self.assertNotIn('new-context-meta', str(self.received[-1]))
        messages.extend([dict(role='assistant', content=reply['content']), dict(role='user', content='next')])
        self.assertEqual(self.request(data)[0], 200)
        self.assertEqual(len(self.fake.argv_log()), 4)
        self.assertEqual(['--resume' in args for args in self.fake.argv_log()],
                         [False, True, auto, True])

    def test_verified_summary_restarts_once_with_matching_rules(self):
        fake = fixture['FAKE_CLAUDE'].replace("'ECHO:' + text",
            "('<summary>verified text</summary>' if '<summary>' in text else 'ECHO:' + text)")
        Path(self.fake.wrapper).with_name('fake_claude.py').write_text(fake, encoding='utf-8')
        self.start(tools=True)
        rules = ('<system-reminder>Codebase and user instructions are shown below.\n'
                 'Contents of C:/demo/CLAUDE.md (project instructions):\nSAMPLE_RULE\n</system-reminder>')
        data = fixture['request']([dict(role='user', content=rules + 'first')])
        status, reply = self.request(data)
        self.assertEqual(status, 200)
        data['messages'] += [dict(role='assistant', content=reply['content']), dict(role='user', content=COMPACT)]
        status, reply = self.request(data)
        self.assertEqual(status, 200)
        self.assertNotIn('_compact_summary', reply)
        self.assertEqual(self.request(data), (status, reply))
        wrapper = ('This session is being continued from a previous conversation that ran out of context.\n\n'
                   'Summary:\nverified text\nContinue.')
        data['messages'] = [dict(role='user', content=wire.blocks(rules + wrapper) + wire.blocks('new input'))]
        status, answer = self.request(data)
        self.assertEqual(status, 200, answer)
        text = answer['content'][0]['text']
        for expected in ('verified text', 'SAMPLE_RULE', 'new input'):
            self.assertEqual(text.count(expected), 1)
        self.assertNotIn('first', text)
        self.assertNotIn('--resume', self.fake.argv_log()[-1])
        self.assertEqual(self.request(data), (200, answer))
        self.assertEqual(len(self.fake.argv_log()), 3)
        data['messages'] += [dict(role='assistant', content=answer['content']), dict(role='user', content='again')]
        self.assertEqual(self.request(data)[0], 200)
        self.assertIn('--resume', self.fake.argv_log()[-1])

    def test_compaction_keeps_native_history_if_rules_disappear(self):
        sessions = continuity.Sessions()
        turn = sessions.turn('client')
        turn.rules = 'original-rules-digest'
        turn.prefix([dict(role='user', content=wire.blocks(COMPACT))])
        turn.completed('end_turn', '<summary>verified text</summary>')
        wrapper = ('This session is being continued from a previous conversation that ran out of context.\n\n'
                   'Summary:\nverified text\nContinue.')
        follow = sessions.turn('client')
        follow.unwrap(fixture['request']([dict(role='user', content=wire.blocks(wrapper) + wire.blocks('next'))]))
        self.assertIsNone(follow.restart)

    def test_single_wrapper_compaction_verifies_server_and_keeps_tool_chain(self):
        fake = fixture['FAKE_CLAUDE'].replace("'ECHO:' + text",
            "('<summary>checkpoint</summary>' if '<summary>' in text else 'ECHO:' + text)")
        Path(self.fake.wrapper).with_name('fake_claude.py').write_text(fake, encoding='utf-8')
        self.start(tools=True)
        data = fixture['request'](tools=fixture['TOOLS'])
        status, first = self.request(data)
        self.assertEqual(status, 200)
        data['messages'] += [dict(role='assistant', content=first['content']), dict(role='user', content=COMPACT)]
        self.assertEqual(self.request(data)[0], 200)
        summary = next(iter(self.sessions.windows.values())).summary
        wrapper = ('This session is being continued from a previous conversation that ran out of context.\n\n'
                   'Summary:\ncheckpoint\nContinue the conversation from where it left off. USE_TOOL')
        data['messages'] = [dict(role='user', content=wrapper),
                            dict(role='system', content='Windows environment metadata')]
        direct = wire.project(fixture['request'](tools=fixture['TOOLS']), with_tools=True)
        direct['_prefix'] = summary.prefix
        headers = {**self.service, wire.SESSION: fixture['SID'], wire.COMPACT_HEADER: '0' * 64}
        self.assertEqual(self.request(direct, port=self.remote, headers=headers)[0], 409)
        self.assertEqual(len(self.fake.argv_log()), 2)
        status, answer = self.request(data)
        self.assertEqual(status, 200, answer)
        self.assertNotIn('--resume', self.fake.argv_log()[-1])
        self.assertEqual(answer['stop_reason'], 'tool_use')
        result = dict(type='tool_result', tool_use_id=answer['content'][0]['id'], content='done')
        data['messages'] += [dict(role='assistant', content=answer['content']), dict(role='user', content=[result])]
        status, reply = self.request(data)
        self.assertEqual(status, 200, reply)
        self.assertNotIn(wire.COMPACT_HEADER, self.received[-1][0])
        data['messages'] += [dict(role='assistant', content=reply['content']), dict(role='user', content='next')]
        self.assertEqual(self.request(data)[0], 200)
        self.assertIn('--resume', self.fake.argv_log()[-1])

    def test_auto_compaction_retained_reply(self):
        self.check_compaction(True)

    def test_manual_compaction_summary_wrapper(self):
        self.check_compaction(False)

    def test_mid_turn_then_auto_compaction(self):
        self.check_compaction(True, steer=True)

    def test_mid_turn_then_manual_compaction(self):
        self.check_compaction(False, steer=True)

    def test_partial_summary_does_not_grant_continuation(self):
        cache = continuity.Sessions()
        turn = cache.turn('one')
        turn.prefix([dict(role='user', content=wire.blocks(COMPACT))])
        record = continuity.Response(turn, False)
        reply = dict(stop_reason='end_turn', content=[dict(type='text', text='<summary>safe</summary>')])
        raw = json.dumps(reply).encode()
        record.receive(raw[:-2])
        record.finish()
        self.assertIsNone(cache.turn('one').previous.summary)
        record.receive(raw[-2:])
        record.finish()
        self.assertIsNotNone(cache.turn('one').previous.summary)
        self.assertIsNone(cache.turn('two').previous.summary)

    def test_compaction_preserves_literal_reminder_at_start_of_summary(self):
        cache = continuity.Sessions()
        turn = cache.turn('one')
        turn.prefix([dict(role='user', content=wire.blocks(COMPACT))])
        literal = '<system-reminder>quoted</system-reminder>\nactual summary'
        turn.completed('end_turn', '<summary>' + literal + '</summary>')
        head = 'This session is being continued from a previous conversation that ran out of context.\n\n'
        meta = '<system-reminder>old<system-reminder>inner</system-reminder>metadata</system-reminder>\n'
        for prefix in ('', 'Summary:\n', meta, meta * 2 + 'Summary:\n'):
            data = fixture['request']([dict(role='user', content=head + prefix + literal + '\nnext')])
            self.assertEqual(cache.turn('one').unwrap(data)['messages'], [dict(role='user', content=wire.blocks('next'))])
        forged = fixture['request']([dict(role='user', content=head + meta + 'actual summary\nnext')])
        with self.assertRaises(continuity.Conflict):
            cache.turn('one').unwrap(forged)

    def test_stream_error_or_truncation_keeps_previous_window(self):
        cache = continuity.Sessions()
        before = continuity.Window(('prior',), 'prior-input')
        cache.save('one', before)
        start = dict(type='message_start')
        delta = dict(type='message_delta', delta=dict(stop_reason='end_turn'))
        stop = dict(type='message_stop')
        frames = (start, delta, stop)

        def send(events, truncated=False):
            turn = cache.turn('one')
            turn.prefix([dict(role='user', content=wire.blocks('next turn'))])
            record = continuity.Response(turn, True)
            payload = b''.join(b'data: ' + json.dumps(event).encode() + b'\r\n\r\n' for event in events)
            for i in range(0, len(payload) - (2 if truncated else 0), 3):
                record.receive(payload[i:min(len(payload) - (2 if truncated else 0), i + 3)])
            record.finish()

        send(frames[:2])
        self.assertEqual(cache.turn('one').previous, before)
        send(frames, truncated=True)
        self.assertEqual(cache.turn('one').previous, before)
        send((*frames, dict(type='error')))
        self.assertEqual(cache.turn('one').previous, before)
        send(frames)
        self.assertNotEqual(cache.turn('one').previous, before)

    def test_summary_uses_final_delta_and_output_after_analysis(self):
        cache = continuity.Sessions()
        turn = cache.turn('one')
        turn.prefix([dict(role='user', content=wire.blocks(COMPACT))])
        self.assertTrue(turn.compaction)
        self.assertFalse(continuity.is_compaction(wire.blocks('Please explain this prompt: ' + COMPACT)))
        record = continuity.Response(turn, True)
        text = '<analysis>Example: <summary>wrong</summary></analysis>\n<summary>correct</summary>'
        for event in (dict(type='message_start'),
                      dict(type='content_block_delta', delta=dict(type='text_delta', text=text)),
                      dict(type='message_delta', delta=dict(stop_reason=None)),
                      dict(type='message_delta', delta=dict(stop_reason='end_turn')),
                      dict(type='message_stop')):
            record.receive(b'data: ' + json.dumps(event).encode() + b'\n\n')
        self.assertIsNone(cache.turn('one').previous.summary)
        record.finish()
        summary = cache.turn('one').previous.summary
        self.assertEqual(summary.checksum, continuity.digest('correct').hex())
        self.assertEqual(summary.prefix, wire.advance(turn.last_input, 'assistant', text))

    def test_compaction_while_tool_parked_preserves_it(self):
        data, tool = self.start_read('image.png')
        data['messages'].append(dict(role='assistant', content=[tool]))
        prompt = COMPACT
        compact = dict(data, messages=[*data['messages'], dict(role='user', content=prompt)])
        self.assertEqual(self.request(compact)[0], 409)
        result = dict(type='tool_result', tool_use_id=tool['id'], content='real result')
        data['messages'].append(dict(role='user', content=[result]))
        self.assertEqual(self.request(data)[0], 200)
        self.assertEqual(len(self.fake.argv_log()), 1)

    def test_resume_without_history_upload(self):
        self.start()
        msg = fixture['request']([{'role': 'user', 'content': 'PRIVATE_OLD'}])
        status, reply = self.request(msg)
        self.assertEqual(status, 200)
        msg['messages'] += [{'role': 'assistant', 'content': reply['content']},
                            {'role': 'user', 'content': 'new'}]
        altered = {**msg, 'messages': [{'role': 'user', 'content': 'other'}, *msg['messages'][1:]]}
        self.assertEqual(self.request(altered)[0], 409)
        status, reply = self.request(msg)
        self.assertEqual(status, 200)
        self.assertEqual(reply['content'][0]['text'], 'ECHO:new')
        self.assertIn('--resume', self.fake.argv_log()[-1])
        self.assertNotIn('PRIVATE_OLD', str(self.received[1:]))
        self.assertEqual(len(self.fake.argv_log()), 2)

    def test_suggestion_does_not_replace_checkpoint_before_skill_selection(self):
        self.start(tools=True)
        data = fixture['request'](tools=fixture['TOOLS'])
        status, reply = self.request(data)
        self.assertEqual(status, 200)
        history = [*data['messages'], {'role': 'assistant', 'content': reply['content']}]
        suggestion = {
            'role': 'user',
            'content': [
                {'type': 'text', 'text': '[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]'},
                {'type': 'text', 'text': '\n\nReply with ONLY the suggestion, no quotes or explanation.'},
            ],
        }
        for streaming in (True, False):
            status, response = self.request({**data, 'stream': streaming, 'messages': [*history, suggestion]})
            self.assertEqual(status, 200)
            if streaming:
                self.assertEqual([event['type'] for event in response],
                                 ['message_start', 'message_delta', 'message_stop'])
                self.assertEqual(response[1]['delta']['stop_reason'], 'end_turn')
            else:
                self.assertEqual(response['content'], [])
        self.assertEqual(len(self.fake.argv_log()), 1)

        selection = ('[The user explicitly selected the skill "example" for this request. '
                     'Read its SKILL.md at the path below and follow its instructions.]'
                     '\n\nSkill: example\nPath: C:/test/example/SKILL.md\n\nUse the selected skill.')
        status, reply = self.request({**data, 'messages': [*history, {'role': 'user', 'content': selection}]})
        self.assertEqual(status, 200)
        self.assertEqual(reply['content'][0]['text'], 'ECHO:' + selection)
        self.assertIn('--resume', self.fake.argv_log()[-1])

    def test_resume_after_full_capacity(self):
        self.start()
        data = fixture['request']()
        status, reply = self.request(data)
        self.assertEqual(status, 200)
        data['messages'] += [{'role': 'assistant', 'content': reply['content']},
                             {'role': 'user', 'content': 'retry'}]
        slots = self.fake.backend.slots
        self.assertTrue(slots.acquire(timeout=3))
        self.assertTrue(slots.acquire(timeout=3))
        try:
            self.assertEqual(self.request(data)[0], 429)
            self.assertEqual(len(self.fake.argv_log()), 1)
        finally:
            slots.release()
            slots.release()
        self.assertEqual(self.request(data)[0], 200)
        self.assertIn('--resume', self.fake.argv_log()[-1])
        self.assertNotIn('hello', str(self.received[-1]))

    def test_tools_and_streams(self):
        self.start(tools=True)
        data = fixture['request']([{'role': 'user', 'content': 'USE_TOOL'}],
                                  stream=True, tools=fixture['TOOLS'], system='PRIVATE_SYSTEM')
        status, first = self.request(data)
        self.assertEqual(status, 200)
        tool = next(event['content_block'] for event in first if event['type'] == 'content_block_start')
        tool['input'] = json.loads(''.join(e['delta']['partial_json'] for e in first
                                           if e['type'] == 'content_block_delta'))
        result = {'type': 'tool_result', 'tool_use_id': tool['id'], 'content': '12:00'}
        data['messages'] += [{'role': 'assistant', 'content': [tool]}, {'role': 'user', 'content': [result]}]
        changed = {**data, 'messages': [{'role': 'user', 'content': 'other'}, *data['messages'][1:]]}
        self.assertEqual(self.request(changed)[0], 409)
        status, second = self.request(data)
        self.assertEqual(status, 200)
        for events in (first, second):
            kinds = [event['type'] for event in events]
            self.assertEqual((kinds[0], kinds[-1]), ('message_start', 'message_stop'))
            self.assertEqual(kinds.count('message_stop'), 1)
        self.assertIn('TOOL_DONE:12:00', str(second))
        self.assertNotIn('PRIVATE_SYSTEM', str(self.received))
        self.assertNotIn('system-prompt', str(self.fake.argv_log()))
        self.assertEqual(len(self.fake.argv_log()), 1)
        data['messages'] += [{'role': 'assistant', 'content': 'TOOL_DONE:12:00'},
                             {'role': 'user', 'content': 'after tools'}]
        data['stream'] = False
        status, reply = self.request(data)
        self.assertEqual(status, 200)
        self.assertIn('--resume', self.fake.argv_log()[-1])
        self.assertNotIn('TOOL_DONE', str(self.received[-1]))

    def test_interrupted_tool_continuation_resumes_same_session(self):
        fake = fixture['FAKE_CLAUDE'].replace(
            "    message_start('msg_fake_final')",
            "    message_start('msg_fake_final')\n    import time\n    time.sleep(30)",
        )
        Path(self.fake.wrapper).with_name('fake_claude.py').write_text(fake, encoding='utf-8')
        self.start(tools=True)
        data = fixture['request']([{'role': 'user', 'content': 'USE_TOOL'}], tools=fixture['TOOLS'])
        status, reply = self.request(data)
        self.assertEqual(status, 200)
        [call] = reply['content']
        result = {'type': 'tool_result', 'tool_use_id': call['id'], 'content': 'already executed'}
        history = [*data['messages'], {'role': 'assistant', 'content': [call]},
                   {'role': 'user', 'content': [result]}]
        continuation = {**data, 'messages': history, 'stream': True}
        with closing(HTTPConnection('127.0.0.1', self.local, timeout=5)) as conn:
            conn.request('POST', '/v1/messages', json.dumps(continuation),
                         self.client)
            with conn.sock.dup() as client_socket, conn.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.readline().strip(), b'event: message_start')
                client_socket.shutdown(socket.SHUT_RDWR)

        deadline = time.monotonic() + 5
        while self.fake.backend.conversations and time.monotonic() < deadline:
            time.sleep(.025)
        self.assertFalse(self.fake.backend.conversations)
        self.assertEqual(len(self.fake.argv_log()), 1)
        interrupted = [*history[:-2],
                       {'role': 'assistant', 'content': [{**call, 'caller': {'type': 'direct'}}]},
                       {'role': 'user', 'content': [result, {'type': 'text', 'text': '[Request interrupted by user]'}]},
                       {'role': 'assistant', 'content': 'No response requested.'},
                       {'role': 'user', 'content': 'continue'}]
        altered = [*interrupted[:-3], {'role': 'user', 'content': [
            {**result, 'content': 'different result'}, interrupted[-3]['content'][1]]}, *interrupted[-2:]]
        self.assertEqual(self.request({**data, 'messages': altered})[0], 409)
        status, reply = self.request({**data, 'messages': interrupted})
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply['content'][0]['text'], 'ECHO:continue')
        self.assertIn('--resume', self.fake.argv_log()[-1])
        self.assertEqual(len(self.fake.argv_log()), 2)
        self.assertEqual(self.received[-1][1]['messages'], [{'role': 'user',
                          'content': [{'type': 'text', 'text': 'continue'}]}])

        history = [*interrupted, {'role': 'assistant', 'content': reply['content']},
                   {'role': 'user', 'content': 'next'}]
        self.assertEqual(self.request({**data, 'messages': history})[0], 200)

    def test_interrupt_can_race_completed_reply(self):
        self.start()
        data = fixture['request']()
        self.assertEqual(self.request(data)[0], 200)
        latest = {'role': 'user', 'content': 'continue'}
        self.assertEqual(self.request({**data, 'messages': [*data['messages'], latest]})[0], 409)
        history = [
            {'role': 'user', 'content': [
                *wire.blocks(data['messages'][-1]['content']),
                {'type': 'text', 'text': '[Request interrupted by user]'}]},
            {'role': 'assistant', 'content': 'No response requested.'},
            latest,
        ]
        status, reply = self.request({**data, 'messages': history})
        self.assertEqual(status, 200, reply)
        self.assertIn('--resume', self.fake.argv_log()[-1])

    def test_waiting_stream_and_complete_assistant_tool_round_trip(self):
        fake = fixture['FAKE_CLAUDE']
        first = fake.index("    message_start('msg_fake_tool')")
        last = fake.index("    params = {'name': tool_name", first)
        fake = fake[:first] + r'''
    import time
    time.sleep(5.5)
    emit({'type': 'assistant', 'message': {'id': 'msg_fake_tool', 'content': [
        {'type': 'tool_use', 'id': 'toolu_fake_1', 'name': 'mcp__desktop__' + tool_name, 'input': {'tz': 'UTC'}}],
        'stop_reason': 'tool_use', 'usage': {'input_tokens': 100, 'output_tokens': 5}}})
''' + fake[last:]
        Path(self.fake.wrapper).with_name('fake_claude.py').write_text(fake, encoding='utf-8')
        self.start(tools=True)
        data = fixture['request']([{'role': 'user', 'content': 'USE_TOOL'}], stream=True, tools=fixture['TOOLS'])
        with patch.object(backend.fd, 'BATCH_GRACE', 2):
            status, events = self.request(data)
        self.assertEqual(status, 200, events)
        self.assertEqual(events[0]['type'], 'ping')
        events = [event for event in events if event['type'] != 'ping']
        self.assertEqual(events[0]['type'], 'message_start')
        self.assertEqual(events[-2]['delta']['stop_reason'], 'tool_use')
        self.assertEqual(events[-1]['type'], 'message_stop')
        tool = {'type': 'tool_use', 'id': 'toolu_fake_1', 'name': 'get_time', 'input': {'tz': 'UTC'}}
        start, = (event['content_block'] for event in events if event['type'] == 'content_block_start')
        arguments, = (event['delta']['partial_json'] for event in events if event['type'] == 'content_block_delta')
        self.assertEqual({**start, 'input': json.loads(arguments)}, tool)

        result = {'type': 'tool_result', 'tool_use_id': tool['id'], 'content': '12:00'}
        data['messages'] += [{'role': 'assistant', 'content': [tool]}, {'role': 'user', 'content': [result]}]
        status, final = self.request(data)
        self.assertEqual(status, 200, final)
        self.assertIn('TOOL_DONE:12:00', str(final))
        self.assertEqual(len(self.fake.argv_log()), 1)

    def test_serial_mcp_with_reversed_desktop_results(self):
        Path(self.fake.wrapper).with_name('fake_claude.py').write_text(SERIAL_CLI, encoding='utf-8')
        self.start(tools=True)
        tools = [{**fixture['TOOLS'][0], 'name': name} for name in ('Read', 'ListAgents')]
        data = fixture['request'](stream=True, tools=tools)
        status, first = self.request(data)
        self.assertEqual(status, 200)
        calls = [e['content_block'] for e in first if e['type'] == 'content_block_start']
        self.assertEqual([b['name'] for b in calls], ['Read', 'ListAgents'])
        results = [{'type': 'tool_result', 'tool_use_id': b['id'], 'content': b['name'],
                    'is_error': b['name'] == 'ListAgents'} for b in reversed(calls)]
        data['messages'].extend([{'role': 'assistant', 'content': calls},
                                 {'role': 'user', 'content': results[:1]}])
        self.assertEqual(self.request(data)[0], 409)
        data['messages'][-1]['content'] = results
        status, second = self.request(data)
        self.assertEqual(status, 200)
        for events in (first, second):
            self.assertEqual([e['type'] for e in events if e['type'] in ('message_start', 'message_stop')],
                             ['message_start', 'message_stop'])
        self.assertIn('Read,ERROR=ListAgents', str(second))
        self.assertEqual(self.request(data)[0], 409)
        self.assertEqual(len(self.fake.argv_log()), 1)


if __name__ == '__main__':
    unittest.main()
