"""A tiny app with no dependencies, to show the controller deploying something that
is not the built-in sample. Any HTTP server works the same way: listen on $PORT,
answer the health path with 200.

Try a bad release: set GREETING to "boom" in deploy.yaml and deploy again. "/" then
returns 500, the smoke test fails, and the previous version keeps serving.
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8000"))
VERSION = os.environ.get("VERSION", "dev")
GREETING = os.environ.get("GREETING", "hello")


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, payload: dict):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 (http.server naming)
        if self.path == "/health":
            self._send(200, {"ok": True})
        elif GREETING == "boom":
            self._send(500, {"error": "this release is broken on purpose"})
        else:
            self._send(200, {"message": f"{GREETING} from {VERSION}", "pid": os.getpid()})

    def log_message(self, *args):  # keep the controller's output readable
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
