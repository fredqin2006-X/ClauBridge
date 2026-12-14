"""Offline checks. Only the upstream fake CLI and loopback sockets are allowed."""
from contextlib import closing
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
import wire

fixture = runpy.run_path(str(wire.REMOTE.parents[2] / 'tools' / 'test_faithful_desktop.py'))
import backend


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
        answer = dict(type='message', role='assistant', content=[dict(type='text', text='deny')])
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
        with self.assertRaises(ValueError):
            wire.project(data, True)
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
        self.assertEqual(request_with([result_with(image), {'type': 'text', 'text': 'continue'}])[0], 400)
        self.assertEqual(len(self.received), 1)

        result = result_with({**image, 'source': {**image['source'], 'path': 'PRIVATE_LOCAL_PATH'}})
        status, reply = request_with([result])
        self.assertEqual(status, 200)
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
