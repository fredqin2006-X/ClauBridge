"""Read Claude account status as the selected VPS workspace user, outside the relay."""
import json
import time

from PySide6.QtCore import QObject, QThreadPool, Signal, Slot
from engine import Connection


AUTH = """
import json,pathlib,subprocess
cli = pathlib.Path.home()/'.local/bin/claude'
result = subprocess.run([cli,'auth','status','--json'], stdin=subprocess.DEVNULL,
                        capture_output=True, timeout=8, cwd=pathlib.Path.home())
logged = json.loads(result.stdout).get('loggedIn')
print(json.dumps({'authorized': logged if type(logged) is bool else None}))
"""

# Execute only on the VPS. The fixed HTTPS destination cannot redirect the bearer token.
USAGE = """
import datetime,http.client,json,os,pathlib,time

def usage():
    home = pathlib.Path(os.environ.get('CLAUDE_CONFIG_DIR') or pathlib.Path.home()/'.claude')
    try:
        account = json.loads((home/'.credentials.json').read_bytes()).get('claudeAiOauth') or {}
    except FileNotFoundError:
        return {'error':'login'}
    token = account.get('accessToken')
    if not token:
        return {'error':'login'}
    client = http.client.HTTPSConnection('api.anthropic.com', timeout=10)
    try:
        client.request('GET', '/api/oauth/usage', headers={
            'Authorization':'Bearer '+token, 'anthropic-beta':'oauth-2025-04-20',
            'Accept':'application/json'})
        response = client.getresponse()
        if response.status == 429:
            delay = response.getheader('Retry-After') or ''
            return {'error':'limited','retry':int(delay) if delay.isdigit() else 300}
        if response.status in (401,403):
            return {'error':'login'}
        if response.status != 200:
            return {'error':'upstream'}
        data = json.loads(response.read(131072))
    finally:
        client.close()
    windows = {}
    for key in ('five_hour','seven_day'):
        item = data.get(key)
        if not isinstance(item,dict):
            continue
        used, reset = item.get('utilization'), item.get('resets_at')
        if type(used) not in (int,float) or not 0 <= used <= 100:
            continue
        if reset is not None:
            try:
                reset = int(datetime.datetime.fromisoformat(reset.replace('Z','+00:00')).timestamp())
            except (AttributeError,ValueError,OverflowError,OSError):
                continue
        windows[key] = [used, reset]
    return {'windows':windows,'sample':int(time.time())} if windows else {'error':'empty'}

try:
    print(json.dumps(usage()))
except Exception:
    print(json.dumps({'error':'upstream'}))
"""


def query(profile, script):
    try:
        with Connection(profile) as ssh:
            data = json.loads(ssh.run('python3', '-IB', '-c', script, timeout=16))
            if isinstance(data, dict):
                return data
    except Exception:
        # Never forward a remote exception, CLI output or credential path to the UI.
        pass
    return {'error': 'ssh'}


class WorkspaceRead(QObject):
    finished = Signal(object)

    def __init__(self, window, profile, script, callback):
        super().__init__(window)
        self.callback = callback
        self.finished.connect(self.deliver)
        QThreadPool.globalInstance().start(lambda: self.finished.emit(query(profile, script)))

    @Slot(object)
    def deliver(self, result):
        self.deleteLater()
        self.callback(result)


def current_windows(data, now=None):
    now = time.time() if now is None else now
    stamp = data.get('sample')
    windows = data.get('windows')
    if type(stamp) is not int or not now - 600 <= stamp <= now + 60 or not isinstance(windows, dict):
        return {}
    valid = {}
    for key in ('five_hour', 'seven_day'):
        pair = windows.get(key)
        if not isinstance(pair, list) or len(pair) != 2:
            continue
        used, reset = pair
        if type(used) not in (int, float) or not 0 <= used <= 100:
            continue
        if reset is None or (type(reset) is int and now < reset < now + 8 * 86400):
            valid[key] = (used, reset)
    return valid
