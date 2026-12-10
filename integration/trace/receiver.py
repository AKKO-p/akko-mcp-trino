"""The receiver of Trino's HTTP event listener in the checks: every event it is sent is
appended, one JSON object per line, to /out/trino-http-events.jsonl.

    python receiver.py
"""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OUT = "/out/trino-http-events.jsonl"


class Events(BaseHTTPRequestHandler):
    """Keeps each event posted, answers 200."""

    def do_POST(self) -> None:  # noqa: N802 - the name http.server calls
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        with open(OUT, "a", encoding="utf-8") as out:
            out.write(json.dumps(json.loads(body), separators=(",", ":")) + "\n")
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_: object) -> None:
        """Nothing on stderr: the events are in OUT."""


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8000), Events).serve_forever()
