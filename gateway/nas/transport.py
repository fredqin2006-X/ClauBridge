"""Transparent forwarding for a single socket pair, including SSH channels."""
import select


def relay(client, server):
    try:
        while True:
            ready, _, _ = select.select([client, server], [], [], 650)
            if not ready:
                return
            for source in ready:
                data = source.recv(65536)
                if not data:
                    return
                (server if source is client else client).sendall(data)
    except (OSError, EOFError):
        return
