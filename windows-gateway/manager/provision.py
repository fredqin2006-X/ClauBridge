"""Root-side restricted installer. Only the workspace user touches its private state."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import tempfile
import time

BASE = Path('/opt/scfd-faithful')
UNIT = Path('/etc/systemd/system/scfd-faithful.service')
STATE = Path('/var/lib/safe-code')
FILES = {'service.py', 'backend.py', 'wire.py', 'desktop_gateway.py',
         'desktop_tool_bridge.py', 'faithful_desktop.py'}
MARK = '# ClauBridge managed service\n'
LEGACY_MARK = '# SafeCode Gateway managed service\n'
PROBE = """
import pathlib,socket
with socket.socket(socket.AF_UNIX) as sock:
    sock.settimeout(2)
    sock.connect(str(pathlib.Path.home()/'.local/state/scfd-vps/api.sock'))
    sock.sendall(b'GET /v1/models HTTP/1.0\\r\\nHost: localhost\\r\\n\\r\\n')
    assert sock.recv(128).split()[1] == b'401'
"""


def command(*args, check=True):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=45, check=check)


def system(*args, check=True):
    return command('systemctl', *args, check=check).returncode == 0


def unit(user):
    return MARK + f"""[Unit]
Description=ClauBridge faithful proxy
After=network.target
[Service]
User={user}
WorkingDirectory=/home/{user}
UMask=0077
Environment=HOME=/home/{user}
Environment=PATH=/home/{user}/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
Environment=DISABLE_AUTOUPDATER=1
Environment=DISABLE_TELEMETRY=1
ExecStart=/usr/bin/python3 -IB /opt/scfd-faithful/current/service.py
Restart=on-failure
RestartSec=5
PrivateTmp=true
NoNewPrivileges=true
ProtectSystem=full
[Install]
WantedBy=multi-user.target
"""


def owner():
    config = STATE / 'account.json'
    if not config.is_file():
        return ''
    name = json.loads(config.read_text())['username']
    if not re.fullmatch('[a-z][a-z0-9_-]{1,30}', name):
        raise ValueError('无效的工作用户。')
    entry = pwd.getpwnam(name)
    if entry.pw_uid == 0 or entry.pw_dir != '/home/' + name:
        raise ValueError('工作账户必须为独立的普通用户，主目录位于 /home。')
    return name


def release(name):
    path = BASE / name
    if not path.is_symlink():
        return ''
    target = os.readlink(path)
    if not re.fullmatch('[0-9a-f]{20}', target) or not (BASE / target).is_dir():
        raise ValueError('版本链接异常，已停止。')
    return target


def point(name, target):
    path = BASE / (name + '.new')
    path.unlink(missing_ok=True)
    path.symlink_to(target)
    os.replace(path, BASE / name)


def healthy(user):
    return bool(user and system('is-active', '--quiet', UNIT.name, check=False) and
                command('runuser', '-u', user, '--', '/usr/bin/python3', '-IB', '-c', PROBE, check=False).returncode == 0)


def wait_ready(user):
    for _ in range(20):
        if healthy(user):
            return
        time.sleep(.5)
    raise ValueError('服务鉴权检查未通过。')


def check_files(files, slots):
    if not isinstance(files, dict) or set(files) != FILES or type(slots) != int or not 1 <= slots <= 8:
        raise ValueError('部署文件或并发设置不正确。')
    for name, source in files.items():
        compile(source, name, 'exec')
    return {**files, 'slots': str(slots)}


def install(request, user):
    previous = release('current')
    old_unit = UNIT.read_text() if UNIT.exists() else ''
    was_active = system('is-active', '--quiet', UNIT.name, check=False)
    enabled = system('is-enabled', '--quiet', UNIT.name, check=False)
    if request['action'] == 'rollback':
        version = release('previous')
        if not version:
            raise ValueError('没有可回滚的版本。')
    else:
        files = check_files(request['files'], request['slots'])
        version = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()[:20]
        path = BASE / version
        if not path.exists():
            with tempfile.TemporaryDirectory(dir=BASE) as tmp:
                for name, source in files.items():
                    (Path(tmp) / name).write_bytes(source.encode())
                    (Path(tmp) / name).chmod(0o644)
                Path(tmp).chmod(0o755)
                os.rename(tmp, path)
        if path.is_symlink() or any((path / name).read_bytes() != src.encode() for name, src in files.items()):
            raise ValueError('版本文件校验失败。')
    try:
        point('current', version)
        new = UNIT.with_suffix('.service.new')
        new.write_text(unit(user))
        new.chmod(0o644)
        os.replace(new, UNIT)
        system('daemon-reload')
        system('enable', UNIT.name)
        system('restart', UNIT.name)
        wait_ready(user)
    except Exception as exc:
        system('stop', UNIT.name, check=False)
        if not enabled:
            system('disable', UNIT.name, check=False)
        if previous:
            point('current', previous)
        else:
            (BASE / 'current').unlink(missing_ok=True)
        if old_unit:
            UNIT.write_text(old_unit)
        else:
            UNIT.unlink(missing_ok=True)
        system('daemon-reload')
        if was_active and old_unit:
            system('start', UNIT.name)
            wait_ready(user)
        raise ValueError('新版本未通过检查，已恢复安装前的服务配置。') from exc
    if previous and previous != version:
        point('previous', previous)


def handle(request):
    action = request['action']
    if action not in ('inspect', 'install', 'start', 'stop', 'restart', 'rollback'):
        raise ValueError('不支持的服务操作。')
    user = owner()
    if BASE.is_symlink() or (BASE.exists() and (BASE.stat().st_uid or BASE.stat().st_mode & 0o022)):
        raise ValueError('程序目录权限异常。')
    if UNIT.is_symlink() or (UNIT.exists() and not UNIT.read_text().startswith((MARK, LEGACY_MARK))):
        raise ValueError('同名服务已存在，未覆盖。')
    if action != 'inspect':
        if not user or not Path('/run/systemd/system').is_dir():
            raise ValueError('需要工作用户和 systemd。')
        with (STATE / 'install.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if action in ('install', 'rollback'):
                BASE.mkdir(mode=0o755, exist_ok=True)
                install(request, user)
            else:
                if not UNIT.exists() or not release('current'):
                    raise ValueError('请先部署忠实代理。')
                system(action, UNIT.name)
                if action != 'stop':
                    wait_ready(user)
    current = release('current')
    return dict(healthy=bool(current and UNIT.exists() and healthy(user)), installed=bool(UNIT.exists() and current),
                version=current, previous=release('previous'), slots=int((BASE / current / 'slots').read_text()) if current else 2)


if __name__ == '__main__':
    try:
        result = handle(json.load(sys.stdin))
    except ValueError as error:
        result = {'error': str(error)[:140]}
    except Exception as error:
        result = {'error': '忠实代理部署失败，请检查权限和 systemd 日志。' + type(error).__name__}
    print(json.dumps(result))
