"""A Trino that accepts every connection and never answers, for integration/execution/run.sh.

It listens on port 8080, reads nothing it does not have to, and holds each connection an hour:
what a coordinator stuck in a long pause, or a proxy in front of a dead one, looks like to a
client.
"""

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Frozen(BaseHTTPRequestHandler):
    """Every request waits an hour without an answer."""

    def _hold(self) -> None:
        time.sleep(3600)

    do_GET = do_POST = do_DELETE = do_HEAD = _hold

    def log_message(self, *_: object) -> None:
        pass


server = ThreadingHTTPServer(("0.0.0.0", 8080), Frozen)
server.daemon_threads = True
threading.Thread(target=server.serve_forever, daemon=True).start()
print("frozen Trino ready", flush=True)
threading.Event().wait()
