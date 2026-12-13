"""Manage a ClauBridge NAS test instance over SSH."""
import argparse
from contextlib import contextmanager
from getpass import getpass
import hashlib
from io import BytesIO
import os
from pathlib import Path
import secrets
import shlex
import socketserver
import sys
import tarfile
import threading

import paramiko
from transport import relay

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'gateway'))
import local
import wire

BASE = os.environ.get('SCFD_NAS_DIR', '/opt/claubridge-nas').rstrip('/')
COMPOSE = ['docker', 'compose', '--project-directory', BASE, '-f', BASE + '/compose.yaml']


class NAS:
    def __init__(self):
        self.host = os.environ.get('SCFD_NAS_HOST', '').strip()
        self.user = os.environ.get('SCFD_NAS_USER', '').strip()
        if not self.host or not self.user:
            raise ValueError('Set SCFD_NAS_HOST and SCFD_NAS_USER before using the NAS CLI.')
        if not BASE.startswith('/'):
            raise ValueError('SCFD_NAS_DIR must be an absolute directory.')
        self.port = int(os.environ.get('SCFD_NAS_PORT', '22'))
        self.password = os.environ.get('SCFD_NAS_PASSWORD') or getpass('NAS SSH password: ')
        self.connection = paramiko.SSHClient()
        self.connection.load_system_host_keys()

    def __enter__(self):
        self.connection.connect(self.host, port=self.port, username=self.user, password=self.password, timeout=8,
                                allow_agent=False, look_for_keys=False)
        self.connection.get_transport().set_keepalive(20)
        return self

    def __exit__(self, *args):
        self.connection.close()

    def run(self, *argv, data=b'', sudo=False):
        if sudo:
            argv = ('sudo', '-S', '-p', '', '--', *argv)
            data = (self.password + '\n').encode() + data
        stdin, stdout, stderr = self.connection.exec_command(shlex.join(argv), timeout=180)
        if data:
            stdin.write(data)
            stdin.flush()
        stdin.channel.shutdown_write()
        output = stdout.read().decode()
        error = stderr.read().decode()
        if stdout.channel.recv_exit_status():
            raise RuntimeError(error.strip() or 'Remote command failed')
        return output.strip()

    def compose(self, *args):
        return self.run(*COMPOSE, *args, sudo=True)

    def update_worker(self):
        files = ['gateway/backend.py', 'gateway/wire.py', 'gateway/test_gateway.py']
        worker = self.compose('ps', '-q', 'worker')
        if not worker:
            raise RuntimeError('Worker is not running')
        top = self.run('docker', 'top', worker, '-o', 'pid,comm', sudo=True)
        if sorted(line.split()[-1] for line in top.splitlines()[1:]) != ['docker-init', 'python']:
            raise RuntimeError('Worker is busy')
        if self.run('stat', '-c', '%a:%u', BASE) != '700:1000':
            raise RuntimeError('Check NAS project ownership and permissions')
        archive = BytesIO()
        with tarfile.open(fileobj=archive, mode='w:gz') as tar:
            for relative in files:
                tar.add(ROOT / relative, arcname=relative)
        self.run('tar', '-xzf', '-', '-C', BASE + '/app', data=archive.getvalue())
        for relative in files:
            actual = self.run('sha256sum', BASE + '/app/' + relative).split()[0]
            if actual != hashlib.sha256((ROOT / relative).read_bytes()).hexdigest():
                raise RuntimeError('Upload mismatch')
        self.compose('exec', '-T', '-e', 'TMPDIR=/state', 'worker', 'python', '-B',
                     '/app/gateway/test_gateway.py', '-q')
        self.compose('restart', 'worker')
        self.compose('up', '-d', '--no-recreate', '--pull', 'never', '--wait')

    def deploy(self):
        key = os.environ.get('DEEPSEEK_API_KEY') or getpass('DeepSeek API key: ')
        if not key.strip():
            raise ValueError('A DeepSeek API key is required for NAS deployment.')
        if self.run('stat', '-c', '%a:%u', BASE) != '700:1000':
            raise RuntimeError('Check NAS project ownership and permissions')
        files = {ROOT / 'gateway/nas/compose.yaml': 'compose.yaml'}
        for relative in ['gateway/backend.py', 'gateway/wire.py', 'gateway/local.py',
                         'gateway/test_gateway.py', 'gateway/nas/transport.py',
                         'gateway/nas/provider.py', 'gateway/nas/worker.py']:
            files[ROOT / relative] = 'app/' + relative
        for name in ['desktop_gateway.py', 'desktop_tool_bridge.py', 'faithful_desktop.py']:
            src = wire.REMOTE / name
            files[src] = 'app/' + src.relative_to(ROOT).as_posix()
        for name in ['test_faithful_desktop.py', 'desktop-api/management.py',
                     'desktop-api/pricing.py', 'desktop-api/gateway_directory.py']:
            src = wire.REMOTE.parents[2] / 'tools' / name
            files[src] = 'app/' + src.relative_to(ROOT).as_posix()
        archive = BytesIO()
        with tarfile.open(fileobj=archive, mode='w:gz') as tar:
            for path, dest in files.items():
                tar.add(path, arcname=dest, recursive=False)
        self.run('tar', '-xzf', '-', '-C', BASE, data=archive.getvalue())
        self.run('python3', '-c', '''
import os, pathlib, secrets, sys
os.umask(0o077)
private = pathlib.Path(sys.argv[1])
service = private / "service"
if not service.exists():
    service.write_text(secrets.token_urlsafe(32))
key = private / "deepseek"
key.write_bytes(sys.stdin.buffer.read())
''', BASE + '/private', data=key.encode())
        self.compose('config', '--quiet')
        self.compose('up', '-d', '--pull', 'never', '--force-recreate', '--wait', '--wait-timeout', '45')

    @contextmanager
    def gateway(self, port=0, key=None):
        connection = self.connection

        class Tunnel(socketserver.BaseRequestHandler):
            def handle(self):
                with connection.get_transport().open_session(timeout=8) as channel:
                    channel.exec_command('exec nc -U ' + shlex.quote(BASE + '/ingress/api.sock'))
                    relay(self.request, channel)

        secret = self.run('cat', BASE + '/private/service')
        key = key or secrets.token_urlsafe(32)
        with socketserver.ThreadingTCPServer(('127.0.0.1', 0), Tunnel) as tunnel, \
                local.local_server(port, tunnel.server_address[1], key, secret, with_tools=True) as gateway:
            tunnel.daemon_threads = True
            for server in [tunnel, gateway]:
                threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                yield gateway.server_port, key
            finally:
                gateway.shutdown()
                tunnel.shutdown()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ['deploy', 'update-worker', 'status', 'stop', 'start']:
        commands.add_parser(name)
    serve = commands.add_parser('serve')
    serve.add_argument('--port', type=int, default=18643)
    serve.add_argument('--local-key-file', required=True)
    args = parser.parse_args()
    with NAS() as nas:
        if args.command == 'serve':
            with nas.gateway(args.port, wire.read_key(args.local_key_file)) as (port, _):
                print(f'Listening on http://127.0.0.1:{port}', flush=True)
                try:
                    while nas.connection.get_transport().is_active():
                        threading.Event().wait(1)
                except KeyboardInterrupt:
                    pass
        else:
            if args.command == 'deploy':
                nas.deploy()
            elif args.command == 'update-worker':
                nas.update_worker()
            elif args.command == 'stop':
                nas.compose('stop')
            elif args.command == 'start':
                nas.compose('up', '-d', '--pull', 'never', '--wait')
            print(nas.compose('ps', '-a'))
