"""Run a disposable native Linux client with only a stdio path to the Windows gateway."""
import base64
from http.client import HTTPConnection
import inspect
import json
import shlex

from nas import BASE, NAS, wire


def isolated_client():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import base64
    import json
    import os
    from pathlib import Path
    import secrets
    import socket
    import subprocess
    import sys
    import threading

    class Local(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path.partition('?')[0] != '/v1/messages':
                return self.send_error(404)
            raw = self.rfile.read(int(self.headers['Content-Length']))
            print(json.dumps({'body': base64.b64encode(raw).decode(),
                              'sid': self.headers.get('x-claude-code-session-id'),
                              'beta': self.headers.get('anthropic-beta')}))
            response = json.loads(sys.stdin.readline())
            body = base64.b64decode(response['body'])
            self.send_response(response['code'])
            self.send_header('Content-Type', response['type'])
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    if {n for _, n in socket.if_nameindex()} != {'lo'}:
        raise RuntimeError('Expected isolated test client')
    token = 'READ' + secrets.token_hex(5).upper()
    Path('fixture.txt').write_text(token)
    with HTTPServer(('127.0.0.1', 0), Local) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        os.environ.update(HOME='/tmp', CLAUDE_CONFIG_DIR='/tmp/.claude',
                          ANTHROPIC_BASE_URL=f'http://127.0.0.1:{server.server_port}',
                          ANTHROPIC_AUTH_TOKEN='test-client', CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',
                          DISABLE_AUTOUPDATER='1', MAX_THINKING_TOKENS='0')
        proc = subprocess.run(['/opt/cli', '-p', '--model', 'claude-sonnet-4-6',
                               '--strict-mcp-config', '--tools', 'Read', '--allowedTools', 'Read',
                               '--permission-mode', 'dontAsk', '--max-turns', '3',
                               '--append-system-prompt', 'SCFD_PRIVATE_CANARY',
                               'Use the Read tool exactly once on /tmp/fixture.txt. '
                               'Reply only with the exact code from the file.'],
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=100)
        print(json.dumps({'exit': proc.returncode, 'matched': proc.stdout.decode().strip() == token}))


def check_client(nas, port, key):
    image = nas.compose('config', '--images').splitlines()[0]
    command = ['sudo', '-k', '-S', '-p', '', '--', 'docker', 'run', '--rm', '-i', '--init',
               '--pull=never', '--network=none', '--read-only', '--user=1000:10', '--cap-drop=ALL',
               '--security-opt=no-new-privileges:true', '--memory=1g', '--pids-limit=100',
               '--tmpfs=/tmp:rw,nosuid,nodev,size=64m,mode=1777', '-w', '/tmp',
               '-v', BASE + '/bin/claude:/opt/cli:ro', image, 'python', '-Bu', '-c',
               inspect.getsource(isolated_client) + '\nisolated_client()']
    stdin, stdout, stderr = nas.connection.exec_command(shlex.join(command), timeout=160)
    stdin.write(nas.password + '\n')
    stdin.flush()
    returned = False
    for line in stdout:
        request = json.loads(line)
        if 'exit' in request:
            print('native client', request, flush=True)
            returned = request['exit'] == 0 and request['matched']
            break
        body = base64.b64decode(request['body'])
        data = json.loads(body)
        headers = {'x-api-key': key}
        if request['sid']:
            headers[wire.SESSION] = request['sid']
        if request['beta']:
            headers['anthropic-beta'] = request['beta']
        conn = HTTPConnection('127.0.0.1', port, timeout=90)
        try:
            conn.request('POST', '/v1/messages', body, headers)
            response = conn.getresponse()
            raw = response.read()
            print('messages', len(data['messages']), 'tools', [tool['name'] for tool in data.get('tools', [])],
                  'system marker', b'SCFD_PRIVATE_CANARY' in body, 'HTTP', response.status, flush=True)
            stdin.write(json.dumps({'code': response.status, 'type': response.getheader('Content-Type'),
                                    'body': base64.b64encode(raw).decode()}) + '\n')
            stdin.flush()
        finally:
            conn.close()
    stdin.channel.shutdown_write()
    if stdout.channel.recv_exit_status() or not returned:
        raise RuntimeError('Native client failed. ' + stderr.read().decode()[-350:])


if __name__ == '__main__':
    with NAS() as nas, nas.gateway() as (port, key):
        check_client(nas, port, key)
