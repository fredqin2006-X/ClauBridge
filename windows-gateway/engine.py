"""Local relay and SSH lifecycle for the Windows desktop application."""
from contextlib import ExitStack, contextmanager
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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'gateway'))
import local
import continuity
import wire
from transport import relay

sys.path.insert(0, str(wire.REMOTE))
ADDRESS = 'http://127.0.0.1:18643'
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
        usage = obj.get('usage') or {}
        for k, v in usage.items():
            if k in ('input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'):
                if type(v) is int and 0 <= v < 2**40:
                    self.usage[k] = max(self.usage.get(k, 0), v)
        details = usage.get('output_tokens_details')
        thinking = details.get('thinking_tokens') if isinstance(details, dict) else None
        if type(thinking) is int and 0 <= thinking < 2**40:
            self.usage['thinking_tokens'] = max(self.usage.get('thinking_tokens', 0), thinking)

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
        self.client_scope = continuity.digest(token)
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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sessions = continuity.Sessions()

    def handle_error(self, request, client_address):
        pass


class Connection:
    def __init__(self, config):
        self.profile = config
        self.connection = paramiko.SSHClient()
        self.connection.load_host_keys(config['known'])
        endpoint = config['host'] if config['port'] == 22 else f"[{config['host']}]:{config['port']}"
        trusted = self.connection.get_host_keys().lookup(endpoint)
        if not trusted or any(k.fingerprint != config['pin'] for k in trusted.values()):
            raise paramiko.SSHException('VPS host key changed')

    def __enter__(self):
        try:
            self.connection.connect(self.profile['host'], port=self.profile['port'],
                                    username=self.profile['user'], timeout=6,
                                    key_filename=self.profile['key'],
                                    banner_timeout=7, auth_timeout=8, allow_agent=False, look_for_keys=False)
            self.connection.get_transport().set_keepalive(15)
            return self
        except Exception:
            self.connection.close()
            raise

    def __exit__(self, *args):
        self.connection.close()

    def run(self, *argv, timeout=180):
        stdin, stdout, stderr = self.connection.exec_command(shlex.join(argv), timeout=timeout)
        stdin.channel.shutdown_write()
        output = stdout.read().decode()
        error = stderr.read().decode()
        if stdout.channel.recv_exit_status():
            raise RuntimeError(error.strip() or 'Remote command failed')
        return output.strip()

    def inspect(self):
        start = time.monotonic()
        # Subscription queries run independently of relay health checks.
        stats = json.loads(self.run('python3', '-c', '''
import json,os,platform,shutil,pathlib
base = pathlib.Path.home()/'.local/state/scfd-vps'
mem = {l.split(':')[0]: int(l.split()[1]) for l in pathlib.Path('/proc/meminfo').read_text().splitlines()}
disk = shutil.disk_usage(base)
print(json.dumps(dict(kernel=platform.system()+' '+platform.release(),arch=platform.machine(),
    cores=os.cpu_count(),load=round(os.getloadavg()[0],2),mem=mem['MemTotal'],free=mem['MemAvailable'],
    disk=disk.total,available=disk.free, uptime=int(float(pathlib.Path('/proc/uptime').read_text().split()[0])))))
'''))
        stats['ping'] = round((time.monotonic()-start)*1000)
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
        stats['time'] = time.time()
        return stats


class VpsLink:
    """Keep the HTTP listener and pending approvals independent of an SSH connection."""

    def __init__(self, profile, stop):
        self.profile, self.stop = profile, stop
        self.lock = threading.Lock()
        self.resources = ExitStack()
        self.ssh = self.channels = self.secret = None

    def connected(self):
        ssh = self.ssh
        transport = ssh and ssh.connection.get_transport()
        return bool(transport and transport.is_active())

    def connect(self):
        with self.lock:
            if self.stop.is_set():
                raise EOFError()
            if not self.connected():
                self._disconnect()
                with ExitStack() as pending:
                    ssh = pending.enter_context(Connection(self.profile))
                    secret = ssh.run('cat', '.local/state/scfd-vps/service')
                    if len(secret) < 32 or (self.secret and not secrets.compare_digest(secret, self.secret)):
                        raise ValueError('Remote service credential changed')
                    if self.stop.is_set():
                        raise EOFError()
                    self.channels = VpsChannels(ssh.connection.get_transport())
                    pending.callback(self.channels.close)
                    self.resources = pending.pop_all()
                    self.ssh, self.secret = ssh, secret
            return self.ssh, self.channels

    def take(self):
        # A fresh transport is safe only before relay() sends any request bytes.
        for attempt in range(3):
            try:
                _, channels = self.connect()
                return channels.take()
            except paramiko.AuthenticationException:
                raise
            except (EOFError, OSError, paramiko.SSHException):
                if attempt == 2 or self.stop.wait(1 + attempt):
                    raise

    def _disconnect(self):
        self.resources.close()
        self.channels = self.ssh = None

    def close(self):
        with self.lock:
            self._disconnect()


@contextmanager
def listen(link, store, busy, port=18643, *, sessions=None):

    class Tunnel(socketserver.BaseRequestHandler):
        def handle(self):
            try:
                channel = link.take()
            except (EOFError, OSError, paramiko.SSHException, RuntimeError, ValueError):
                return
            with channel:
                relay(self.request, channel)

    link.connect()
    with socketserver.ThreadingTCPServer(('127.0.0.1', 0), Tunnel) as tunnel, \
            Server(('127.0.0.1', port), Handler) as server:
        server.store, server.busy = store, busy
        server.effort_cap = store.effort_cap
        if sessions is not None:
            server.sessions = sessions
        server.local_key = secrets.token_urlsafe(32)
        server.tunnel_port = tunnel.server_address[1]
        server.service_key, server.with_tools = link.secret, True
        server.vps = True
        tunnel.daemon_threads = True
        for instance in (server, tunnel):
            threading.Thread(target=instance.serve_forever, args=(0.1,), daemon=True).start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            tunnel.shutdown()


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
        self.link = None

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
        link = self.link
        ssh = link and link.ssh
        if ssh:
            ssh.connection.close()

    def monitor(self, link):
        while not self.stop.is_set():
            self.refresh.clear()
            try:
                ssh, _ = link.connect()
                self.stats = ssh.inspect()
                self.detail = ''
                self.status = ('运行中' if self.stats['health'].get('忠实代理') == 'healthy'
                               else '服务异常')
            except paramiko.AuthenticationException:
                raise
            except (EOFError, OSError, paramiko.SSHException, RuntimeError, ValueError, KeyError) as exc:
                self.detail = '远程服务检查失败 · ' + type(exc).__name__
                self.status = '服务异常' if link.connected() else '重连中'
                self.refresh.wait(3)
                continue
            for _ in range(30):
                if self.refresh.wait(1) or not link.connected():
                    break

    def run(self):
        try:
            while not self.stop.is_set():
                self.status, self.detail, self.stats = '连接中', '', {}
                try:
                    self.link = VpsLink(self.store.profile(), self.stop)
                    with listen(self.link, self.store, self.busy, sessions=continuity.Sessions(self.store)):
                        self.monitor(self.link)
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
                    if self.link:
                        self.link.close()
                        self.link = None
                if not self.stop.is_set():
                    self.status = '重连中'
                    self.refresh.clear()
                    self.refresh.wait(10)
        finally:
            if self.stop.is_set() or self.status != '验证失败':
                self.status, self.stats, self.detail = '已停止', {}, ''
