"""Run a WSGI app on a loopback port for the length of a test module.

`make_server()` binds, then looks up the host's name, then listens -- all in
the calling thread, before it returns. Starting `app.run()` in a thread and
sleeping instead races with that: on macOS a port that is bound but not yet
listening drops connections rather than refusing them, so a request sent
during a slow name lookup on a CI runner hangs until its timeout.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from werkzeug.serving import make_server


@contextmanager
def serve_app(app, port: int, host: str = "127.0.0.1") -> Iterator[int]:
    """Serve `app` on `host:port`; it already accepts connections on entry."""
    server = make_server(host, port, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
