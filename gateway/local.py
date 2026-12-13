"""Windows loopback relay. The outbound port is the local end of a private tunnel."""
import argparse
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import select
import socket
import sys
import threading

import wire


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

    def handle_api(self):
        if not wire.authenticated(self.headers, self.server.local_key, allow_api_key=True):
            return self.error(401, 'Invalid local credential')
        path = self.path.partition('?')[0]
        headers = {'Authorization': 'Bearer ' + self.server.service_key}
        payload = None
        streaming = False
        if self.command == 'POST' and path in ('/v1/messages', '/v1/messages/count_tokens'):
            try:
                lengths = self.headers.get_all('Content-Length', [])
                if len(lengths) != 1 or 'Transfer-Encoding' in self.headers or 'Content-Encoding' in self.headers:
                    raise ValueError()
                length = int(lengths[0])
                if not 0 < length <= wire.MAX_BODY:
                    return self.error(413, 'Request outside size limit')
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError()
                data = json.loads(raw)
                counting = path.endswith('/count_tokens')
                review = wire.auto_review(data) if not counting and getattr(self.server, 'vps', False) else None
                request = review or wire.project(data, self.server.with_tools, counting=counting)
                if counting:
                    from faithful_desktop import estimate_tokens
                    return self.reply(200, {'input_tokens': estimate_tokens(request)})
                sid = wire.session_id(self.headers, data)
                if review:
                    if not sid:
                        raise ValueError('Session UUID required for review')
                    path = '/internal/auto-review'
                elif sid:
                    headers[wire.SESSION] = sid
                elif request['_prefix'] or request.get('tools'):
                    return self.error(400, 'Session UUID required for history or tools')
                beta = 'context-1m-2025-08-07'
                if beta in {s.strip() for s in self.headers.get('anthropic-beta', '').split(',')}:
                    headers['anthropic-beta'] = beta
                headers['Content-Type'] = 'application/json'
                payload = json.dumps(request, ensure_ascii=False, allow_nan=False).encode()
                streaming = request.get('stream', False)
            except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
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
                self.send_response(response.status)
                self.send_header('Content-Type', response.getheader('Content-Type', 'application/json'))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Connection', 'close')
                self.end_headers()
                while chunk := response.read1(65536):
                    self.wfile.write(chunk)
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
