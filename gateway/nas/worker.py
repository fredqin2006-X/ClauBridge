"""NAS test backend. No network devices other than loopback."""
import os
from pathlib import Path
import signal
import socket
import socketserver
import threading

import backend
import wire
from transport import relay


class ProviderSocket(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX) as upstream:
            upstream.connect('/run/provider/api.sock')
            relay(self.request, upstream)


class TestManager(backend.dg.Manager):
    model = 'claude-sonnet-4-6'

    def catalog(self, **kwargs):
        return {'data': [{'id': self.model, 'type': 'model', 'display_name': 'DeepSeek (NAS test)'}],
                'first_id': self.model, 'last_id': self.model, 'has_more': False}

    def run(self, data, **kwargs):
        if data['model'] != self.model:
            raise backend.dg.GatewayError('Unsupported NAS test model.', 400)
        return super().run(data, **kwargs)


def main():
    os.umask(0o077)
    if {n for _, n in socket.if_nameindex()} != {'lo'}:
        raise RuntimeError('Worker requires Docker network_mode: none')
    ingress = Path('/run/ingress/api.sock')
    ingress.unlink(missing_ok=True)
    manager = TestManager('/state', {'desktop_backend': 'faithful', 'cloudcli': None,
                                     'instance': 'nas-test', 'claudePath': '/opt/cli'})
    key = wire.read_key('/run/service-key')
    try:
        with socketserver.ThreadingTCPServer(('127.0.0.1', 18644), ProviderSocket) as api, \
                backend.private_server(None, manager, key, with_tools=True, unix_socket=ingress) as server:
            api.daemon_threads = True
            threading.Thread(target=api.serve_forever, daemon=True).start()
            signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
            server.serve_forever()
    finally:
        manager.close()
        ingress.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
