"""Build ClauBridge and smoke-test the extracted Windows ZIP."""
from pathlib import Path
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile

from app import APP, QApplication, HERE, ICONS, NAV, logo
from build_remote import stage
from management import STEPS
from release_tests import SUITES

os.chdir(HERE)
app = QApplication(['build', '-platform', 'offscreen'])
build = HERE / 'build'
build.mkdir(exist_ok=True)
dist = Path(os.environ.get('SCFD_DIST', HERE.parent / 'release')).resolve()
dist.mkdir(exist_ok=True, parents=True)
openssh = Path(os.environ.get('SCFD_OPENSSH', HERE / 'build/OpenSSH-Win64.zip'))
if hashlib.sha256(openssh.read_bytes()).hexdigest() != 'b67ff8becd203502190ec42ac7787c24c2cd3325ed7700485fe7a1c83d2a7957':
    raise RuntimeError('OpenSSH payload mismatch')
remote = HERE.parent / 'safe-code-faithful-proxy-sourcecode/src/SafeCode.Core/Remote'
stage(remote, build)
if not logo().pixmap(96, 96).save(str(build / 'gateway.ico')):
    raise RuntimeError('Cannot build icon')
icons = [item[0] for item in NAV] + ['refresh-cw', 'plus', 'copy',
    'pencil', 'pause', 'play', 'trash-2', 'square', 'check', 'plug', 'folder-open', 'layers',
    'server', 'unplug', 'chevron-up', 'chevron-down', 'history', 'cloud-upload', 'sliders-horizontal',
    'cloud', 'network', 'hard-drive', 'cable', 'app-window', 'folder-plus',
    'check-check', 'arrow-down', 'arrow-up', *[step[0] for step in STEPS.values()]]
gateway = HERE.parent / 'gateway'
args = [sys.executable, '-m', 'PyInstaller', '--noconfirm', '--windowed', '--onedir',
        '--name', APP, '--icon', str(build / 'gateway.ico'), '--specpath', str(build),
        '--workpath', str(build / 'pyinstaller'), '--version-file', str(HERE / 'version.txt'),
        '--paths', str(gateway), '--paths', str(remote),
        '--hidden-import=faithful_desktop', '--hidden-import=win32timezone',
        '--add-data', str(HERE.parent / 'safe-code-faithful-proxy-sourcecode/LICENSE') + ';licenses/safe-code',
        '--add-data', str(HERE / 'style.qss') + ';.',
        '--add-data', str(ICONS.parent / 'LICENSE') + ';icons', '--log-level=WARN']
for name in icons:
    args.extend(['--add-data', str(ICONS / (name + '.svg')) + ';icons'])
with tempfile.TemporaryDirectory(prefix='claubridge-', dir=dist) as work:
    tmp = Path(work)
    ops = tmp / 'manager'
    subprocess.run([os.environ.get('DOTNET', 'dotnet'), 'publish', 'manager/Manager.csproj', '-c', 'Release',
                    '-o', str(ops), '-p:NuGetAudit=false', '-p:RuntimeFrameworkVersion=10.0.15'], check=True)
    for suite in SUITES:
        subprocess.run([sys.executable, '-B', '-X', 'utf8', 'release_tests.py', suite], check=True,
                       env={**os.environ, 'SCFD_TEST_OPS': str(ops / 'ClauBridgeManager.exe')})
    subprocess.run([*args, '--distpath', str(tmp), str(HERE / 'app.py')], check=True)
    # Keep the self-contained .NET runtime together and out of PyInstaller's DLL processing.
    packaged_ops = tmp / APP / '_internal' / 'ops'
    shutil.copytree(ops, packaged_ops)
    payload = packaged_ops / 'Payloads' / 'openssh'
    payload.mkdir(parents=True)
    shutil.copyfile(openssh, payload / 'OpenSSH-Win64.zip')
    archive = Path(shutil.make_archive(str(tmp / f'{APP}-windows-x64'), 'zip', tmp, APP))
    extracted = tmp / 'Clean Install'
    with ZipFile(archive) as package:
        package.extractall(extracted)
    exe = extracted / APP / f'{APP}.exe'
    subprocess.run([str(exe), '--self-check'], cwd=extracted, check=True, timeout=60)
    archive.replace(dist / archive.name)
print(dist / archive.name)
