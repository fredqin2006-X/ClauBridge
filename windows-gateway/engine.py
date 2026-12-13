"""Local relay and SSH lifecycle for the Windows desktop application."""
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import shlex
import socketserver
import sys
import threading
import time
import paramiko

from store import quota


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'gateway'))
sys.path.insert(0, str(ROOT / 'gateway/nas'))
from nas import NAS, BASE, wire, local, relay

sys.path.insert(0, str(wire.REMOTE))
ADDRESS = 'http://127.0.0.1:18643'
PROFILE = dict(host='', user='', port=22, password='', snapshot='')
VPS_TUNNEL = """
import os,select,socket,pathlib,sys
first=os.read(0,65536)
if not first:sys.exit()
with socket.socket(socket.AF_UNIX) as remote:
    remote.connect(str(pathlib.Path.home()/'.local/state/scfd-vps/api.sock'))
    remote.sendall(first)
    while True:
        ready,_,_=select.select([0,remote],[],[],650)
        if not ready:break
        for src in ready:
            data=os.read(0,65536) if src==0 else remote.recv(65536)
            if not data:sys.exit()
            if src==0:remote.sendall(data)
            else:sys.stdout.buffer.write(data);sys.stdout.buffer.flush()
"""


class VpsChannels:
    """Prepare one single-use channel while the previous request is streaming."""

    def __init__(self, transport):
        self.transport = transport
        self.lock = threading.Lock()
        self.spare = None
        self.closed = False
        self.preparing = False
        self.refill()

    def refill(self):
        if not self.preparing:
            self.preparing = True
            threading.Thread(target=self.prepare, daemon=True).start()

    def open(self):
        channel = self.transport.open_session(timeout=8)
        try:
            channel.exec_command('exec python3 -IB -c ' + shlex.quote(VPS_TUNNEL))
            return channel
        except Exception:
            channel.close()
            raise

    def prepare(self):
        try:
            channel = self.open()
        except (EOFError, OSError, paramiko.SSHException):
            channel = None
        with self.lock:
            self.preparing = False
            if not self.closed:
                self.spare = channel
                return
        if channel is not None:
            channel.close()

    def take(self):
        with self.lock:
            if self.closed:
                raise EOFError()
            channel, self.spare = self.spare, None
            self.refill()
        if channel is not None:
            if not channel.closed and not channel.eof_received and not channel.exit_status_ready():
                return channel
            channel.close()
        # Never replay after the first byte has been sent.
        return self.open()

    def close(self):
        with self.lock:
            self.closed = True
            spare, self.spare = self.spare, None
        if spare is not None:
            spare.close()


class Meter:
    """Pass through each write immediately. Count only the Messages API usage fields."""
    def __init__(self, output):
        self.output = output
        self.usage = {}
        self.buffer = b''
        self.streaming = False
        self.started = False
        self.done = False

    def update(self, obj):
        for k, v in (obj.get('usage') or {}).items():
            if k in ('input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'):
                if type(v) is int and 0 <= v < 2**40:
                    self.usage[k] = max(self.usage.get(k, 0), v)

    def write(self, chunk):
        size = self.output.write(chunk)
        if not self.started:
            self.streaming = b'text/event-stream' in chunk
            self.started = True
            return size
        if len(self.buffer) + len(chunk) > 8*1024*1024:
            self.buffer = b''
            return size
        self.buffer += chunk
        if self.streaming:
            *lines, self.buffer = self.buffer.split(b'\n')
            for line in lines:
                if not line.startswith(b'data:') or not (b'"usage"' in line or b'message_stop' in line):
                    continue
                try:
                    event = json.loads(line[5:])
                    self.update(event.get('message', event))
                    if event.get('type') == 'message_stop':
                        self.done = True
                except (ValueError, AttributeError):
                    continue
        return size

    def finish(self):
        if self.buffer and not self.streaming:
            try:
                self.update(json.loads(self.buffer))
                self.done = True
            except (ValueError, AttributeError):
                pass
        return self.usage


class Handler(local.LocalHandler):
    def log_message(self, *args):
        pass

    def send_response(self, code, message=None):
        self.status = code
        super().send_response(code, message)

    def dispatch(self):
        auth = self.headers.get_all('Authorization', [])
        keys = self.headers.get_all('x-api-key', [])
        if len(auth) + len(keys) != 1:
            return self.error(401, 'Expected a single gateway key')
        token = keys[0] if keys else auth[0].partition(' ')[2]
        charge = self.command == 'POST' and self.path.partition('?')[0] == '/v1/messages'
        if not wire.authenticated(self.headers, token, allow_api_key=True):
            return self.error(401, 'Invalid gateway key')
        code, ticket = self.server.store.admit(token, charge)
        if code != 200:
            return self.error(code, 'Daily request limit reached' if code == 429 else 'Invalid gateway key')
        del self.headers['Authorization']
        del self.headers['x-api-key']
        self.headers['x-api-key'] = self.server.local_key
        started = time.monotonic()
        self.status = 502
        original = self.wfile
        meter = Meter(original)
        self.wfile = meter
        self.server.busy(1)
        try:
            super().handle_api()
        finally:
            self.wfile = original
            self.server.busy(-1)
            usage = meter.finish()
            if self.status == 200 and charge and not meter.done:
                self.status = 502
            self.server.store.finish(ticket, self.status, round(1000*(time.monotonic() - started)), usage)

    do_GET = do_POST = dispatch


class Server(ThreadingHTTPServer):
    allow_reuse_address = False

    def handle_error(self, request, client_address):
        pass


class Connection(NAS):
    def __init__(self, config):
        self.profile = config
        self.user = config['user']
        self.password = config.get('password')
        self.vps = config.get('kind') == 'vps'
        self.connection = paramiko.SSHClient()
        if self.vps:
            self.connection.load_host_keys(config['known'])
            endpoint = config['host'] if config['port'] == 22 else f"[{config['host']}]:{config['port']}"
            trusted = self.connection.get_host_keys().lookup(endpoint)
            if not trusted or any(k.fingerprint != config['pin'] for k in trusted.values()):
                raise paramiko.SSHException('VPS host key changed')
        else:
            self.connection.load_system_host_keys()

    def __enter__(self):
        try:
            self.connection.connect(self.profile['host'], port=self.profile['port'],
                                    username=self.user, password=self.password, timeout=6,
                                    key_filename=self.profile.get('key'),
                                    banner_timeout=7, auth_timeout=8, allow_agent=False, look_for_keys=False)
            self.connection.get_transport().set_keepalive(15)
            return self
        except Exception:
            self.connection.close()
            raise

    def inspect(self):
        start = time.monotonic()
        # Select only non-secret OS statistics and the optional subscription snapshot.
        stats = json.loads(self.run('python3', '-c', '''
import json,os,platform,shutil,sys,pathlib
vps = sys.argv[1]=='vps'
base = pathlib.Path.home()/'.local/state/scfd-vps' if vps else pathlib.Path(sys.argv[1])
mem = {l.split(':')[0]: int(l.split()[1]) for l in pathlib.Path('/proc/meminfo').read_text().splitlines()}
disk = shutil.disk_usage(base)
snapshot = base / 'state/subscription-snapshot.json'
if vps:
    snapshot=pathlib.Path.home()/'.local/state/safe-code-desktop-api/subscription-snapshot.json'
print(json.dumps(dict(kernel=platform.system()+' '+platform.release(),arch=platform.machine(),
    cores=os.cpu_count(),load=round(os.getloadavg()[0],2),mem=mem['MemTotal'],free=mem['MemAvailable'],
    disk=disk.total,available=disk.free, uptime=int(float(pathlib.Path('/proc/uptime').read_text().split()[0])),
    snapshot=snapshot.read_text() if snapshot.is_file() and snapshot.stat().st_size<65536 else '')))
''', 'vps' if self.vps else BASE))
        stats['ping'] = round((time.monotonic()-start)*1000)
        stats['quota'] = quota(stats.pop('snapshot'))
        if self.vps:
            ok = self.run('python3', '-IB', '-c', '''
from pathlib import Path
import socket
with socket.socket(socket.AF_UNIX) as sock:
    sock.settimeout(3)
    try:
        sock.connect(str(Path.home()/'.local/state/scfd-vps/api.sock'))
        sock.sendall(b'GET /v1/models HTTP/1.0\\r\\nHost: localhost\\r\\n\\r\\n')
        print('ok' if sock.recv(128).split()[1:2]==[b'401'] else 'fail')
    except OSError:print('fail')
''')
            stats['health'] = {'忠实代理': 'healthy' if ok == 'ok' else 'offline'}
        else:
            ps = self.compose('ps', '--format', 'json')
            rows = json.loads(ps) if ps.startswith('[') else [json.loads(line) for line in ps.splitlines() if line]
            stats['health'] = {row['Service']: row.get('Health') or row['State'] for row in rows}
        stats['time'] = time.time()
        return stats


@contextmanager
def listen(ssh, store, busy, port=18643):
    transport = ssh.connection.get_transport()

    class Tunnel(socketserver.BaseRequestHandler):
        def handle(self):
            with (channels.take() if channels else transport.open_session(timeout=8)) as channel:
                if not channels:
                    channel.exec_command('exec nc -U ' + shlex.quote(BASE + '/ingress/api.sock'))
                relay(self.request, channel)

    secret = ssh.run('cat', '.local/state/scfd-vps/service' if ssh.vps else BASE + '/private/service')
    if len(secret) < 32:
        raise ValueError('Invalid remote configuration')
    with socketserver.ThreadingTCPServer(('127.0.0.1', 0), Tunnel) as tunnel, \
            Server(('127.0.0.1', port), Handler) as server:
        server.store, server.busy = store, busy
        server.local_key = secrets.token_urlsafe(32)
        server.tunnel_port = tunnel.server_address[1]
        server.service_key, server.with_tools = secret, True
        server.vps = ssh.vps
        tunnel.daemon_threads = True
        channels = VpsChannels(transport) if ssh.vps else None
        for instance in (server, tunnel):
            threading.Thread(target=instance.serve_forever, args=(0.1,), daemon=True).start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            tunnel.shutdown()
            if channels:
                channels.close()


class Engine:
    def __init__(self, store):
        self.store = store
        self.lock = threading.Lock()
        self.active = 0
        self.stats = {}
        self.status = '已停止'
        self.detail = ''
        self.stop = threading.Event()
        self.refresh = threading.Event()
        self.thread = None
        self.ssh = None

    def busy(self, delta):
        with self.lock:
            self.active += delta

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        if not self.store.profile():
            self.status = '待配置'
            return
        self.stop.clear()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def halt(self):
        self.stop.set()
        self.refresh.set()
        if self.ssh:
            self.ssh.connection.close()

    def run(self):
        try:
            while not self.stop.is_set():
                self.status, self.detail, self.stats = '连接中', '', {}
                try:
                    with Connection(self.store.profile()) as ssh:
                        self.ssh = ssh
                        if self.stop.is_set():
                            break
                        with listen(ssh, self.store, self.busy):
                            while not self.stop.is_set():
                                self.refresh.clear()
                                self.stats = ssh.inspect()
                                expected = ('忠实代理',) if ssh.vps else ('provider', 'worker')
                                self.status = ('运行中' if all(self.stats['health'].get(k) == 'healthy'
                                                 for k in expected) else '服务异常')
                                if self.refresh.wait(30):
                                    continue
                                if not ssh.connection.get_transport().is_active():
                                    raise EOFError()
                except paramiko.AuthenticationException:
                    self.detail = 'SSH 身份验证失败，请检查连接设置'
                    self.status = '验证失败'
                    return
                except paramiko.SSHException:
                    self.detail = 'SSH 握手失败，请核对主机指纹和 known_hosts'
                except OSError as exc:
                    self.detail = '端口 18643 已被占用' if exc.errno == 10048 else '无法连接 SSH 服务器'
                except Exception as exc:
                    self.detail = '远程服务检查失败 · ' + type(exc).__name__
                finally:
                    self.ssh = None
                if not self.stop.is_set():
                    self.status = '重连中'
                    self.refresh.clear()
                    self.refresh.wait(10)
        finally:
            if self.stop.is_set() or self.status != '验证失败':
                self.status, self.stats, self.detail = '已停止', {}, ''
