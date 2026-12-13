"""Install and undo one local Claude Desktop configLibrary entry on explicit request."""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import uuid

from engine import ADDRESS
from store import APP, seal, open_secret


def library():
    local = Path(os.environ['LOCALAPPDATA'])
    for family in ('AnthropicPBC.Claude_fnn82j28hfe8t', 'Claude_pzs8sxrjxfjjc'):
        path = local / 'Packages' / family
        if path.is_dir():
            return path / 'LocalCache/Local/Claude-3p/configLibrary'
    return local / 'Claude-3p/configLibrary'


def atomic(path, content):
    if content is None:
        path.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(content)
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


class DesktopProfile:
    def __init__(self, data, folder=None):
        self.state = data / 'desktop-profile.dpapi'
        self.folder = folder or library()
        self.meta = self.folder / '_meta.json'

    @property
    def installed(self):
        return self.state.exists()

    def apply(self, key, model):
        if self.installed or not key or not re.fullmatch('claude-[a-z0-9.-]{1,90}', model):
            raise ValueError('请检查密钥和模型名称，已有接入需先恢复。')
        self.folder.mkdir(parents=True, exist_ok=True)
        previous = self.meta.read_bytes() if self.meta.exists() else None
        data = json.loads(previous) if previous is not None else {'entries': []}
        if not isinstance(data, dict) or not isinstance(data.get('entries'), list):
            raise ValueError('第三方配置库格式异常。')
        ident = str(uuid.uuid4())
        profile = self.folder / (ident + '.json')
        data['entries'].append({'id': ident, 'name': APP})
        data.pop('hybridPointer', None)
        data['appliedId'] = ident
        config = dict(inferenceProvider='gateway', inferenceGatewayBaseUrl=ADDRESS,
                      inferenceGatewayAuthScheme='bearer', inferenceCredentialKind='static',
                      inferenceGatewayApiKey=key, deploymentMode='3p', deploymentDisplayName=APP,
                      inferenceModels=[dict(name=model, labelOverride=model)], modelDiscoveryEnabled=False,
                      inferenceGatewayAutoModeServerChecks=False, chatTabEnabled=True)
        content = json.dumps(config).encode()
        metadata = json.dumps(data).encode()
        backup = dict(id=ident, folder=str(self.folder), old=None if previous is None else previous.hex(),
                      meta=hashlib.sha256(metadata).hexdigest(), config=hashlib.sha256(content).hexdigest())
        atomic(self.state, seal(json.dumps(backup)))
        try:
            atomic(profile, content)
            atomic(self.meta, metadata)
        except OSError:
            profile.unlink(missing_ok=True)
            self.state.unlink(missing_ok=True)
            raise

    def restore(self):
        backup = json.loads(open_secret(self.state.read_bytes()))
        profile = self.folder / (str(uuid.UUID(backup['id'])) + '.json')
        if (backup['folder'] != str(self.folder) or
                hashlib.sha256(self.meta.read_bytes()).hexdigest() != backup['meta'] or
                hashlib.sha256(profile.read_bytes()).hexdigest() != backup['config']):
            raise ValueError('接入后配置已被其他程序更新，已保留现有文件。')
        atomic(self.meta, bytes.fromhex(backup['old']) if backup['old'] is not None else None)
        profile.unlink()
        self.state.unlink()
