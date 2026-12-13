"""The only Internet-facing client. Accept local socket requests for DeepSeek only."""
from http.client import HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socketserver


def qualify(block, names):
    if block.get('type') == 'tool_use' and block.get('name') in names:
        block['name'] = names[block['name']]
        return True
    return False


def provider_body(response, tools):
    # DeepSeek sometimes emits the bare built-in name mentioned in the prompt.
    # Only resolve aliases actually offered by this request's desktop MCP server.
    prefix = 'mcp__desktop__'
    offered = {tool['name'] for tool in tools if isinstance(tool.get('name'), str)}
    names = {}
    for name in offered:
        if name.startswith(prefix):
            bare = name[len(prefix):]
            for alias in (bare, 'mcp__desktop_' + bare):
                if alias not in offered:
                    names[alias] = name if names.get(alias, name) == name else None
    names = {alias: name for alias, name in names.items() if name}
    if response.status != 200 or not names:
        while chunk := response.read1(65536):
            yield chunk
    elif response.getheader('Content-Type', '').startswith('text/event-stream'):
        for line in response:
            if line.startswith(b'data:') and b'content_block_start' in line:
                event = json.loads(line[5:])
                if event.get('type') == 'content_block_start' and qualify(event['content_block'], names):
                    line = b'data: ' + json.dumps(event, ensure_ascii=False).encode() + b'\n'
            yield line
    else:
        body = json.loads(response.read())
        for block in body.get('content', []):
            qualify(block, names)
        yield json.dumps(body, ensure_ascii=False).encode()


class DeepSeek(BaseHTTPRequestHandler):
    timeout = 30

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path.partition('?')[0] != '/v1/messages':
            return self.send_error(404)
        lengths = self.headers.get_all('Content-Length', [])
        if len(lengths) != 1 or not lengths[0].isdigit() or 'Transfer-Encoding' in self.headers:
            return self.send_error(400)
        if not 0 < int(lengths[0]) <= 16 * 1024 * 1024:
            return self.send_error(413)
        raw = self.rfile.read(int(lengths[0]))
        try:
            data = json.loads(raw)
            if data.get('model') != 'claude-sonnet-4-6':
                return self.send_error(400, 'Unexpected model')
        except (ValueError, AttributeError):
            return self.send_error(400)
        if b'SCFD_PRIVATE_CANARY' in raw:
            print('rejected local prompt marker')
            return self.send_error(400)
        client = HTTPSConnection('api.deepseek.com', 443, timeout=95)
        started = False
        try:
            client.request('POST', '/anthropic/v1/messages', raw, {
                'Authorization': 'Bearer ' + self.server.key,
                'Content-Type': 'application/json',
                'anthropic-version': '2023-06-01',
            })
            with client.getresponse() as res:
                print('DeepSeek', res.status, 'messages', len(data.get('messages', [])),
                      'system', bool(data.get('system')), 'tools', len(data.get('tools', [])),
                      'stream', bool(data.get('stream')))
                self.send_response(res.status)
                self.send_header('Content-Type', res.getheader('Content-Type', 'application/json'))
                self.send_header('Connection', 'close')
                self.end_headers()
                started = True
                for chunk in provider_body(res, data.get('tools', [])):
                    self.wfile.write(chunk)
        except (OSError, HTTPException) as exc:
            print('connection failed', type(exc).__name__)
            if not started:
                self.send_error(502)
        finally:
            client.close()


if __name__ == '__main__':
    os.umask(0o077)
    path = Path('/run/provider/api.sock')
    path.unlink(missing_ok=True)
    with socketserver.ThreadingUnixStreamServer(str(path), DeepSeek) as server:
        server.key = Path('/run/key').read_text(encoding='ascii').strip()
        server.daemon_threads = True
        server.serve_forever()
