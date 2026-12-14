"""Per-workspace VPS service. No public listener, no model calls at startup."""
from http.client import HTTPSConnection, HTTPException
import json
import os
from pathlib import Path
import signal
import sys
import threading
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backend
import wire


def review_request(conn, path, headers, data):
    """Keep the independent reviewer out of the active CLI tool conversation."""
    try:
        conn.request('POST', path, json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode(),
                     {**headers, 'Content-Type': 'application/json', 'anthropic-version': '2023-06-01'})
        with conn.getresponse() as result:
            if result.status != 200:
                raise ValueError('Review provider rejected the request')
            raw = result.read(2**20 + 1)
            if len(raw) > 2**20:
                raise ValueError('Oversized review')
            message = json.loads(raw)
            if (not isinstance(message, dict) or message.get('type') != 'message'
                    or message.get('role') != 'assistant' or not isinstance(message.get('content'), list)
                    or message.get('stop_reason') not in ('end_turn', 'stop_sequence')):
                raise ValueError('Expected text review')
            content = []
            for block in message['content']:
                if not isinstance(block, dict):
                    raise ValueError('Invalid review block')
                if block.get('type') in ('thinking', 'redacted_thinking'):
                    continue
                if block.get('type') != 'text' or not isinstance(block.get('text'), str):
                    raise ValueError('Expected text review')
                if block['text'].strip():
                    content.append({'type': 'text', 'text': block['text']})
            if not content:
                raise ValueError('Empty text review')
            return {**message, 'content': content}
    except HTTPException as exc:
        raise ValueError('Review provider unavailable') from exc
    finally:
        conn.close()


def review(data):
    env = json.loads((Path.home() / '.claude/settings.json').read_text())['env']
    url = urlsplit(env['ANTHROPIC_BASE_URL'])
    if (url.scheme != 'https' or not url.hostname or url.username or url.password or url.query or url.fragment
            or url.hostname.rstrip('.') == 'anthropic.com' or url.hostname.rstrip('.').endswith('.anthropic.com')):
        raise ValueError('Expected a configured HTTPS third-party provider')
    token = env.get('ANTHROPIC_AUTH_TOKEN')
    headers = {'Authorization': 'Bearer ' + token} if token else {'x-api-key': env['ANTHROPIC_API_KEY']}
    return review_request(HTTPSConnection(url.hostname, url.port, timeout=45),
                          url.path.rstrip('/') + '/v1/messages', headers, data)


def main():
    os.umask(0o077)
    root = Path.home() / '.local/state/scfd-vps'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    token = root / 'service'
    if not token.exists():
        wire.new_key(token)
    socket = root / 'api.sock'
    socket.unlink(missing_ok=True)
    manager = backend.dg.Manager(root, dict(desktop_backend='faithful', cloudcli=None,
        instance='vps', faithfulSlots=int((Path(__file__).parent / 'slots').read_text())))
    try:
        with backend.private_server(None, manager, wire.read_key(token), with_tools=True,
                                    unix_socket=socket, review=review) as server:
            signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
            server.serve_forever()
    finally:
        manager.close()
        socket.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
