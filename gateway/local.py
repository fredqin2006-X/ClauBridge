"""Windows loopback relay. The outbound port is the local end of a private tunnel."""
import argparse
import gzip
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import re
import secrets
import select
import socket
import sys
import threading
import zlib

import continuity
import wire


class BodyTooLarge(ValueError):
    pass


def limit_effort(request, get_cap):
    effort = (request.get('output_config') or {}).get('effort')
    levels = ('low', 'medium', 'high', 'xhigh', 'max')
    if not get_cap or effort not in levels or request['messages'][0]['content'][0]['type'] == 'tool_result':
        return
    cap = get_cap()
    if cap in levels and levels.index(effort) > levels.index(cap):
        request['output_config']['effort'] = cap


def sdk_title(data):
    """Match the SDK's naming envelope before projection strips its system prompt."""
    if (data.get('tools') or 'tool_choice' in data or data.get('stop_sequences')
            or not isinstance(data.get('model'), str) or not data['model']
            or type(data.get('stream', False)) is not bool
            or type(data.get('max_tokens')) is not int or data['max_tokens'] <= 0):
        return None
    messages = data.get('messages')
    if not isinstance(messages, list) or not 1 <= len(messages) <= 2:
        return None
    if len(messages) == 2 and messages[0].get('role') != 'system':
        return None
    if messages[-1].get('role') != 'user':
        return None
    system = messages[0]['content'] if len(messages) == 2 else data.get('system')
    if not isinstance(system, (str, list)):
        return None
    if not any(b.get('type') == 'text' and isinstance(b.get('text'), str)
               and 'You are naming a coding session so the user can pick it out' in b['text']
               and 'Return JSON with a single "title" field.' in b['text'] for b in wire.blocks(system)):
        return None
    output = (data.get('output_config') or {}).get('format')
    if output is not None:
        schema = output.get('schema') or {}
        if (output.get('type') != 'json_schema' or schema.get('type') != 'object'
                or schema.get('properties') != {'title': {'type': 'string'}} or schema.get('required') != ['title']):
            return None
    parts = wire.blocks(messages[-1]['content'])
    if any(b.get('type') != 'text' for b in parts):
        return None
    text = ''.join(b['text'] for b in parts).replace('\r\n', '\n')
    body, end, instruction = text.rpartition('\n</session>\n\n')
    if not end or not body.startswith('<session>\n') or not instruction.startswith('Write the title in '):
        return None
    body, _ = wire.leading_reminders(body.removeprefix('<session>\n').strip())
    body = body.strip()
    if body.startswith('[System Instructions:'):
        body = body.partition(']\n')[2]
    body = re.sub(r'^\s*\[Current file: [^\n]*\]\s*', '', body)
    title = ' '.join(''.join(c if c.isprintable() else ' ' for c in body).split())
    if not title or wire.REVIEW_CREDENTIAL.search(title[:128]):
        return 'New session'
    return title if len(title) <= 64 else title[:63] + '\u2026'


class LocalHandler(BaseHTTPRequestHandler):
    timeout = 30

    def log_message(self, *args):
        pass

    def reply(self, status, value):
        payload = json.dumps(value).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def error(self, status, message):
        kind = {401: 'authentication_error', 404: 'not_found_error',
                400: 'invalid_request_error'}.get(status, 'api_error')
        self.reply(status, {'type': 'error', 'error': {'type': kind, 'message': message}})

    def reply_title(self, data, title):
        text = json.dumps({'title': title}, ensure_ascii=False)
        message = dict(id='msg_' + secrets.token_hex(12), type='message', role='assistant',
                       model=data['model'], content=[], stop_reason=None, stop_sequence=None,
                       usage=dict(input_tokens=0, output_tokens=0))
        if not data.get('stream'):
            return self.reply(200, dict(message, content=[dict(type='text', text=text)], stop_reason='end_turn'))
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()

        def send(kind, **fields):
            payload = json.dumps(dict(type=kind, **fields))
            self.wfile.write(f'event: {kind}\ndata: {payload}\n\n'.encode())

        send('message_start', message=message)
        send('content_block_start', index=0, content_block=dict(type='text', text=''))
        send('content_block_delta', index=0, delta=dict(type='text_delta', text=text))
        send('content_block_stop', index=0)
        send('message_delta', delta=dict(stop_reason='end_turn', stop_sequence=None), usage=message['usage'])
        send('message_stop')

    def watch_disconnect(self, upstream, finished):
        try:
            while not finished.is_set():
                if select.select([self.connection], [], [], .1)[0]:
                    # The request body is consumed and this HTTP/1.0 connection is single use.
                    if self.connection.recv(1, socket.MSG_PEEK):
                        return
                    break
        except OSError:
            pass
        if not finished.is_set():
            try:
                upstream.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def read_body(self):
        lengths = self.headers.get_all('Content-Length', [])
        transfer = [item.strip().lower() for item in self.headers.get_all('Transfer-Encoding', [])]
        encoding = [item.strip().lower() for item in self.headers.get_all('Content-Encoding', [])]
        if encoding not in ([], ['identity'], ['gzip']):
            raise wire.InputError('Unsupported Content-Encoding')
        if transfer == ['chunked'] and not lengths and self.request_version == 'HTTP/1.1':
            raw = self.read_chunks()
        elif not transfer and len(lengths) == 1 and re.fullmatch(r'[0-9]{1,20}', lengths[0]):
            size = int(lengths[0])
            if size > wire.MAX_BODY:
                raise BodyTooLarge()
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError()
        else:
            raise wire.InputError('Expected one Content-Length or chunked transfer encoding')
        if encoding == ['gzip']:
            with gzip.GzipFile(fileobj=BytesIO(raw)) as source:
                raw = source.read(wire.MAX_BODY + 1)
            if len(raw) > wire.MAX_BODY:
                raise BodyTooLarge()
        return raw

    def read_chunks(self):
        chunks = bytearray()
        framing = 0
        while True:
            line = self.rfile.readline(1025)
            framing += len(line) + 2
            if framing > 1024 * 1024:
                raise BodyTooLarge()
            size = re.fullmatch(rb'([a-fA-F0-9]{1,16})\r\n', line)
            if not size:
                raise wire.InputError('Invalid or unsupported chunk header')
            length = int(size[1], 16)
            if length + len(chunks) > wire.MAX_BODY:
                raise BodyTooLarge()
            if length == 0:
                if self.rfile.read(2) != b'\r\n':
                    raise wire.InputError('Request trailers are unsupported')
                return chunks
            chunk = self.rfile.read(length)
            if len(chunk) != length or self.rfile.read(2) != b'\r\n':
                raise wire.InputError('Incomplete chunked request')
            chunks.extend(chunk)

    def handle_api(self):
        if not wire.authenticated(self.headers, self.server.local_key, allow_api_key=True):
            return self.error(401, 'Invalid local credential')
        path = self.path.partition('?')[0]
        headers = {'Authorization': 'Bearer ' + self.server.service_key}
        payload = None
        streaming = False
        turn = None
        if self.command == 'POST' and path in ('/v1/messages', '/v1/messages/count_tokens'):
            try:
                data = json.loads(self.read_body())
                counting = path.endswith('/count_tokens')
                review = wire.auto_review(data) if not counting and getattr(self.server, 'vps', False) else None
                if not counting and not review and data.get('stop_sequences') == ['</block>']:
                    raise wire.InputError('Unsupported auto-review request format')
                sid = None if counting else wire.session_id(self.headers, data)
                if not counting and not review:
                    title = sdk_title(data)
                    if title is not None:
                        return self.reply_title(data, title)
                if not review and (sid or counting):
                    client = getattr(self, 'client_scope', b'')
                    key = continuity.digest(self.server.service_key + ':' + client.hex() + ':' + sid) if sid else None
                    turn = self.server.sessions.turn(key)
                    data = turn.unwrap(data, counting)
                request = review or wire.project(data, self.server.with_tools, counting=counting, continuity=turn)
                if counting:
                    from faithful_desktop import estimate_tokens
                    return self.reply(200, {'input_tokens': estimate_tokens(request)})
                if not review:
                    limit_effort(request, getattr(self.server, 'effort_cap', None))
                if review:
                    if not sid:
                        raise ValueError('Session UUID required for review')
                    path = '/internal/auto-review'
                elif sid:
                    headers[wire.SESSION] = sid
                    if turn.restart and request['_prefix'] == turn.previous.summary.prefix:
                        headers[wire.COMPACT_HEADER] = turn.restart
                elif request['_prefix'] or request.get('tools'):
                    return self.error(400, 'Session UUID required for history or tools')
                beta = 'context-1m-2025-08-07'
                if beta in {s.strip() for s in self.headers.get('anthropic-beta', '').split(',')}:
                    headers['anthropic-beta'] = beta
                headers['Content-Type'] = 'application/json'
                payload = json.dumps(request, ensure_ascii=False, allow_nan=False).encode()
                streaming = request.get('stream', False)
            except BodyTooLarge:
                return self.error(413, 'Request outside size limit')
            except continuity.Conflict as exc:
                return self.error(409, str(exc))
            except wire.InputError as exc:
                return self.error(400, str(exc))
            except (KeyError, TypeError, ValueError, AttributeError, RecursionError, EOFError, OSError, zlib.error):
                return self.error(400, 'Invalid or unsupported input for the configured mode')
        elif self.command != 'GET' or path != '/v1/models':
            return self.error(404, 'Unknown endpoint')

        sent = False
        finished = threading.Event() if streaming else None
        watcher = upstream = None
        connection = HTTPConnection('127.0.0.1', self.server.tunnel_port, timeout=10)
        try:
            connection.request(self.command, path, body=payload, headers=headers)
            connection.sock.settimeout(630)
            if streaming:
                upstream = connection.sock.dup()
                watcher = threading.Thread(target=self.watch_disconnect, args=(upstream, finished), daemon=True)
                watcher.start()
            with connection.getresponse() as response:
                sent = True
                record = continuity.Response(turn, streaming) if turn and response.status == 200 else None
                self.send_response(response.status)
                self.send_header('Content-Type', response.getheader('Content-Type', 'application/json'))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Connection', 'close')
                self.end_headers()
                while chunk := response.read1(65536):
                    self.wfile.write(chunk)
                    if record:
                        record.receive(chunk)
                if record and response.length in (None, 0):
                    record.finish()
        except (OSError, HTTPException):
            if not sent:
                self.error(502, 'Private backend unavailable')
        finally:
            if watcher is not None:
                finished.set()
                watcher.join()
            if upstream is not None:
                upstream.close()
            connection.close()

    do_GET = do_POST = handle_api


def local_server(port, tunnel_port, local_key, service_key, *, with_tools=False):
    if not local_key or not service_key or local_key == service_key:
        raise ValueError('Two distinct credentials are required')
    if port == tunnel_port:
        raise ValueError('The tunnel must use a separate port')
    if str(wire.REMOTE) not in sys.path:
        sys.path.insert(0, str(wire.REMOTE))
    server = ThreadingHTTPServer(('127.0.0.1', port), LocalHandler)
    server.local_key = local_key
    server.sessions = continuity.Sessions()
    server.service_key = service_key
    server.tunnel_port = tunnel_port
    server.with_tools = with_tools
    return server


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('new-key').add_argument('file')
    start = commands.add_parser('serve')
    start.add_argument('--port', type=int, required=True)
    start.add_argument('--tunnel-port', type=int, required=True)
    start.add_argument('--local-key-file', required=True)
    start.add_argument('--service-key-file', required=True)
    start.add_argument('--with-tools', action='store_true')
    args = parser.parse_args()
    if args.action == 'new-key':
        wire.new_key(args.file)
    else:
        with local_server(args.port, args.tunnel_port, wire.read_key(args.local_key_file),
                          wire.read_key(args.service_key_file), with_tools=args.with_tools) as listener:
            listener.serve_forever()
