"""Single-user Linux entry point for the private tunnel."""
import argparse
from contextlib import closing
import hashlib
import json
from contextvars import ContextVar
from functools import partial
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import re
import socketserver
import sqlite3
import sys
import threading
from types import SimpleNamespace

import wire

sys.path.insert(0, str(wire.REMOTE))
import desktop_gateway as dg
import faithful_desktop as fd


current_turn = ContextVar('current_turn')
current_tools = ContextVar('current_tools', default=())
pending_consume = ContextVar('pending_consume', default=None)
summary_restart = ContextVar('summary_restart', default=None)


def exchange_digest(prefix, content, response):
    incoming = wire.advance(prefix, 'user', content)
    return wire.advance(incoming, 'assistant', response['content'])


class PrivateHistory(dg.DesktopHistory):
    def previous(self, scope, prefix, tail, request_id):
        expected, _, interrupted = current_turn.get()
        previous, cached = super().previous(scope, expected, expected if interrupted else None, request_id)
        if cached is not None:
            cached.pop('_compact_summary', None)
        if expected and previous is None and cached is None:
            raise dg.GatewayError('本次请求的历史与远端会话检查点不一致，无法继续原对话。', 409)
        restart = summary_restart.get()
        if previous and restart:
            chat, _, checkpoint = previous
            checksum, message = restart
            with closing(sqlite3.connect(self.path)) as db:
                row = db.execute('SELECT reply FROM turns WHERE chat=? AND scope=? AND expected=?',
                                 (chat, scope, expected)).fetchone()
            if not row:
                raise dg.GatewayError('Missing compaction checkpoint.', 409)
            reply = json.loads(row[0]) if row[0] else {}
            if reply.get('_compact_summary'):
                body = wire.summary_text(''.join(b['text'] for b in reply['content'] if b['type'] == 'text'))
                if not body or hashlib.sha256(body.encode()).hexdigest() != checksum:
                    raise dg.GatewayError('Compaction summary mismatch.', 409)
                # Use only the server's completed reply. Keep the visible client turn
                # unchanged for history proofs, cached retries and tool continuations.
                message['content'] = [dict(type='text', text='Previous conversation summary (context only):\n'
                                          + body + '\n\n'), *message['content']]
                self.consume(SimpleNamespace(client_id=chat, checkpoint=checkpoint))
                return None, None
        return previous, cached

    def consume(self, conversation):
        # The upstream backend calls consume before asking for a process slot.
        pending_consume.set(partial(super().consume, conversation))

    def save(self, conversation, tail, request_id, response):
        prefix, content, _ = current_turn.get()
        conversation.expected = exchange_digest(prefix, content, response)
        if response.get('stop_reason') == 'end_turn' and wire.is_compaction(content):
            response = dict(response, _compact_summary=True)
        # A client can cancel before receiving a reply that already finished here.
        super().save(conversation, wire.advance(prefix, 'user', content), request_id, response)

    def save_interrupted_input(self, conversation):
        prefix, content, _ = current_turn.get()
        conversation.expected = wire.advance(prefix, 'user', content)
        super().save(conversation, '', '', None)


class AdmissionSlots:
    def __init__(self, slots):
        self.slots = slots

    def acquire(self, *args, **kwargs):
        # The result event precedes process exit. Allow the reader to release
        # a just-completed CLI slot before rejecting an immediate continuation.
        if kwargs == {'blocking': False} and not args:
            kwargs = {'timeout': 0.4}
        if not self.slots.acquire(*args, **kwargs):
            return False
        consume = pending_consume.get()
        if consume:
            pending_consume.set(None)
            try:
                consume()
            except Exception:
                self.slots.release()
                raise
        return True

    def release(self):
        self.slots.release()


class BatchBridge:
    """The native client may wait for each MCP reply before sending the next RPC."""
    def __init__(self, native):
        self.changed = threading.Condition()
        self.original_complete = native._batch_complete
        self.original_handle = native.handle_mcp
        self.original_submit = native.submit_results
        native._batch_complete = self.park
        native.handle_mcp = self.handle
        native.submit_results = self.submit

    @staticmethod
    def match(batch, call):
        key = call.tool_use_id
        if not key:
            matches = [k for k, (name, args) in batch.waiting.items()
                       if name == call.name and args == call.args]
            key = matches[0] if len(matches) == 1 else None
        if key not in batch.waiting or batch.waiting[key][0] != call.name:
            raise dg.GatewayError('Unexpected or ambiguous MCP call in tool batch.', 502)
        del batch.waiting[key]
        batch.ready[key] = call

    def park(self, turn, expected):
        if len(expected) == 1:
            return self.original_complete(turn, expected)
        waiting = {b['id']: (fd.bare_tool_name(b['name']), b.get('input', {})) for b in expected}
        names = {tool['name'] for tool in turn.tools}
        if len(waiting) != len(expected) or any(not key or v[0] not in names for key, v in waiting.items()):
            raise dg.GatewayError('Invalid streamed tool batch.', 502)
        with self.changed, turn.lock:
            batch = SimpleNamespace(waiting=waiting, ready={}, failed=False,
                                    names={k: v[0] for k, v in waiting.items()})
            for call in turn.pending.values():
                self.match(batch, call)
            # Keep the full ID set stable for the upstream session and result checks.
            turn.pending = dict.fromkeys(b['id'] for b in expected)
            turn.private_batch = batch
            return True

    def handle(self, conn, msg):
        if msg.get('method') == 'initialize' and msg.get('id') is not None:
            version = (msg.get('params') or {}).get('protocolVersion') or '2025-06-18'
            return conn.send({'jsonrpc': '2.0', 'id': msg['id'], 'result': {
                'protocolVersion': version, 'capabilities': {'tools': {'listChanged': True}},
                'serverInfo': {'name': 'safecode-desktop', 'version': '1'}}})
        if msg.get('method') == 'tools/list':
            result = self.original_handle(conn, msg)
            with self.changed:
                conn.turn.catalog_sent = True
                self.changed.notify_all()
            return result
        if msg.get('method') != 'tools/call' or msg.get('id') is None:
            return self.original_handle(conn, msg)
        with self.changed:
            turn = conn.turn
            batch = getattr(turn, 'private_batch', None)
            if batch is None or turn.exited:
                return self.original_handle(conn, msg)
            params = msg.get('params') or {}
            meta = params.get('_meta') or {}
            try:
                self.match(batch, fd.ParkedCall(msg['id'], conn, params.get('name'),
                                                params.get('arguments', {}), meta.get('claudecode/toolUseId')))
            except (dg.GatewayError, AttributeError, TypeError):
                batch.failed = True
            self.changed.notify_all()
            if not batch.failed:
                return
        conn.send({'jsonrpc': '2.0', 'id': msg['id'],
                   'error': {'code': -32602, 'message': 'Unexpected MCP call in tool batch'}})

    def load_references(self, turn, supplied, batch):
        catalog = {t['name']: t for t in current_tools.get()}
        with turn.lock:
            if turn.exited or turn.pending.keys() != supplied.keys():
                raise dg.GatewayError('工具批次已过期或回填的工具编号不匹配。', 409)
            known = {t['name'] for t in turn.tools}
            names = batch.names if batch else {k: call.name for k, call in turn.pending.items()}
        added = {}
        converted = dict(supplied)
        for key, result in supplied.items():
            refs = [b['tool_name'] for b in result['content'] if b['type'] == 'tool_reference']
            if not refs:
                continue
            name = names.get(key)
            if name != 'ToolSearch' or result['is_error'] or any(ref not in catalog for ref in refs):
                raise dg.GatewayError('Unexpected tool reference.', 400)
            for ref in refs:
                if ref not in known:
                    tool = catalog[ref]
                    added[ref] = {'name': ref, 'description': tool.get('description', ''),
                                  'inputSchema': tool['input_schema']}
            content = [b for b in result['content'] if b['type'] == 'text']
            content.append({'type': 'text', 'text': 'Tools loaded: ' + ', '.join(fd.MCP_PREFIX + r for r in refs)})
            converted[key] = {**result, 'content': content}
        if added:
            with turn.lock:
                turn.catalog_sent = False
                turn.tools = [*turn.tools, *added.values()]
                bridges = list(turn.bridges)
            for conn in bridges:
                conn.send({'jsonrpc': '2.0', 'method': 'notifications/tools/list_changed'})
            with self.changed:
                if not self.changed.wait_for(lambda: turn.catalog_sent, 5):
                    raise dg.GatewayError('Native CLI did not refresh its tool list.', 502)
        return converted

    def submit(self, turn, supplied):
        batch = getattr(turn, 'private_batch', None)
        supplied = self.load_references(turn, supplied, batch)
        if batch is None:
            return self.original_submit(turn, supplied)
        while True:
            with self.changed:
                self.changed.wait_for(lambda: batch.ready or batch.failed or turn.exited, fd.BATCH_GRACE)
                if not batch.ready or batch.failed or turn.exited:
                    raise dg.GatewayError('Incomplete or invalid native MCP batch.', 502)
                ready, batch.ready = batch.ready, {}
                last = not batch.waiting
                if last:
                    with turn.lock:
                        turn.private_batch = None
                        turn.pending.clear()
            # Never hold the condition during I/O. A reply can unblock another RPC immediately.
            self.original_submit(SimpleNamespace(lock=turn.lock, pending=ready), supplied)
            if last:
                return


class PrivateHandler(dg.Handler):
    timeout = 30
    message_open = False

    def authorized(self):
        return wire.authenticated(self.headers, self.server.service_key)

    def do_GET(self):
        if self.path != '/v1/models':
            return self.reply(404, {'error': {'message': 'Unknown endpoint'}})
        super().do_GET()

    def do_POST(self):
        if self.path == '/internal/auto-review' and self.server.review:
            if not self.authorized():
                return self.reply(401, {'error': {'message': 'Unauthorized'}})
            try:
                lengths = self.headers.get_all('Content-Length', [])
                if len(lengths) != 1 or 'Transfer-Encoding' in self.headers or not 0 < int(lengths[0]) <= 2**20:
                    raise ValueError()
                raw = self.rfile.read(int(lengths[0]))
                data = json.loads(raw)
                if len(raw) != int(lengths[0]) or not isinstance(data, dict) or wire.auto_review(data) != data:
                    raise ValueError()
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                return self.message_error(None, 400, 'invalid_request_error', 'Invalid auto review')
            try:
                response = self.server.review(data)
            except (ValueError, OSError, TypeError, KeyError, AttributeError, RecursionError):
                return self.message_error(None, 502, 'api_error', 'Auto review unavailable')
            return self.reply(200, response)
        if self.path != dg.MESSAGES_PATH:
            return self.reply(404, {'error': {'message': 'Unknown endpoint'}})
        if len(self.headers.get_all('Content-Length', [])) != 1:
            return self.message_error(None, 400, 'invalid_request_error', 'Expected one content length')
        super().do_POST()

    def send_sse(self, event, payload):
        # A parked MCP call can leave the previous native stop in the CLI queue.
        if event == 'message_stop' and not self.message_open:
            return
        if event in ('message_start', 'message_stop'):
            self.message_open = event == 'message_start'
        super().send_sse(event, payload)

    def execute_message(self, data, **options):
        prefix = data['_prefix']
        if not isinstance(prefix, str) or (prefix and not re.fullmatch('[0-9a-f]{64}', prefix)):
            raise dg.GatewayError('Invalid history digest.', 400)
        # Reject alternate clients attempting to supply a system prompt or full history.
        clean = wire.project(data, with_tools=self.server.with_tools)
        clean['_prefix'] = prefix
        interrupted = data.get('_interrupted', False)
        if interrupted is True and prefix:
            clean['_interrupted'] = True
        if clean != data:
            raise dg.GatewayError('Expected one normalized user turn.', 400)
        scope = dg.conversation_scope(clean, options.get('session_header'))
        content = clean['messages'][0]['content']
        returning_tools = content[0]['type'] == 'tool_result'
        if not scope and (prefix or clean.get('tools') or returning_tools):
            raise dg.GatewayError('Missing session UUID.', 400)
        summaries = self.headers.get_all(wire.COMPACT_HEADER, [])
        if summaries and (len(summaries) != 1 or not re.fullmatch('[0-9a-f]{64}', summaries[0])
                          or not prefix or returning_tools or interrupted):
            raise dg.GatewayError('Invalid compaction checkpoint.', 400)
        faithful = self.manager.faithful
        # The upstream suggestion detector needs the full conversation, which the relay has hashed.
        if prefix and all(b['type'] == 'text' for b in content):
            text = ' '.join(''.join(b['text'] for b in content).lower().split())
            if (text.startswith('[suggestion mode:') and ']' in text and
                    re.search(r'\breply with only the suggestion\b[^.!?]{0,80}[.!]?\Z', text)):
                return faithful.local_reply(clean['model'], '')
        if returning_tools:
            # Upstream matches tool IDs alone. Bind the result to the actual exchange too.
            with faithful.lock:
                if not prefix or not any(
                    c.scope == scope and c.pending and getattr(c, 'private_digest', None) == prefix
                    for c in faithful.conversations
                ):
                    raise dg.GatewayError('工具回填与当前等待中的会话历史不匹配，或工具已过期。', 409)
        token = current_turn.set((prefix, content, interrupted))
        definitions = current_tools.set(clean.get('tools', []))
        checkpoint = pending_consume.set(None)
        restart = summary_restart.set((summaries[0], clean['messages'][0]) if summaries else None)
        try:
            if interrupted:
                # A new Windows turn can beat the SSH disconnect and checkpoint write.
                with self.server.finished:
                    self.server.finished.wait_for(lambda: not self.active(scope), timeout=4)
            response = super().execute_message(clean, **options)
            if response['stop_reason'] == 'tool_use':
                digest = exchange_digest(prefix, content, response)
                with faithful.lock:
                    for c in faithful.conversations:
                        if c.scope == scope and c.pending:
                            c.private_digest = digest
                if self.message_open:
                    self.send_sse('message_stop', {'type': 'message_stop'})
            return response
        finally:
            with self.server.finished:
                self.server.finished.notify_all()
            current_tools.reset(definitions)
            pending_consume.reset(checkpoint)
            summary_restart.reset(restart)
            current_turn.reset(token)

    def active(self, scope):
        faithful = self.manager.faithful
        with faithful.lock:
            return any(c.scope == scope and c.handling for c in faithful.conversations)


def private_server(port, manager, service_key, *, with_tools=False, unix_socket=None, review=None):
    if not service_key or manager.faithful is None or manager.cloudcli is not None:
        raise ValueError('Expected a private faithful backend and a service credential')
    manager.history = PrivateHistory(manager.history.path)
    manager.faithful.slots = AdmissionSlots(manager.faithful.slots)
    BatchBridge(manager.faithful)
    if unix_socket:
        server = socketserver.ThreadingUnixStreamServer(str(unix_socket), PrivateHandler)
        server.daemon_threads = True
    else:
        server = ThreadingHTTPServer(('127.0.0.1', port), PrivateHandler)
    server.manager = manager
    server.finished = threading.Condition()
    server.service_key = service_key
    server.with_tools = with_tools
    server.review = review if with_tools else None
    return server


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--service-key-file', required=True)
    parser.add_argument('--with-tools', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    service_key = wire.read_key(args.service_key_file)
    state = args.state / ('tools' if args.with_tools else 'text')
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    manager = dg.Manager(state, {'desktop_backend': 'faithful', 'cloudcli': None,
                                 'instance': 'private'})
    try:
        with private_server(args.port, manager, service_key, with_tools=args.with_tools) as listener:
            listener.serve_forever()
    finally:
        manager.close()
