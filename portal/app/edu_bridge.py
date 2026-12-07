"""The only door from the education site to the portal: its three assistant calls, nothing else.

The portal socket grants whatever identity a request claims, so the education service must not be able to open it.
This process listens on its own socket and passes on just these calls, with just these headers.
"""
import http.client
import json
import os
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingMixIn, UnixStreamServer

UPSTREAM = os.environ.get("EDU_BRIDGE_UPSTREAM", "/run/agent-portal/portal.sock")
LISTEN = os.environ.get("EDU_BRIDGE_SOCKET", "/run/edu-ai/bridge.sock")
MAX_BODY = 26 * 1024 * 1024
ALLOWED = (
    ("GET", re.compile(r"/api/education/ai/health")),
    ("POST", re.compile(r"/api/education/ai/ask")),
    ("DELETE", re.compile(r"/api/education/ai/session/[0-9a-f]{32}")),
)
slots = threading.BoundedSemaphore(4)


class Upstream(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=100)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Handler(BaseHTTPRequestHandler):
    timeout = 120

    def log_message(self, *args):
        pass

    def address_string(self):
        return "education"

    def answer(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def deny(self, status, detail):
        self.close_connection = True
        self.answer(status, json.dumps({"detail": detail}).encode())

    def handle_call(self):
        if not any(self.command == method and pattern.fullmatch(self.path) for method, pattern in ALLOWED):
            return self.deny(403, "forbidden")
        length = self.headers.get("Content-Length", "0")
        if not length.isdigit() or int(length) > MAX_BODY or self.headers.get("Transfer-Encoding"):
            return self.deny(413, "too large")
        if not slots.acquire(blocking=False):
            return self.deny(429, "busy")
        try:
            body = self.rfile.read(int(length)) if int(length) else None
            headers = {"X-Education-Internal": "1", "Accept": "application/json"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            upstream = Upstream(UPSTREAM)
            try:
                upstream.request(self.command, self.path, body=body, headers=headers)
                reply = upstream.getresponse()
                data = reply.read()
            finally:
                upstream.close()
            self.answer(reply.status, data)
        except OSError:
            self.deny(502, "portal unavailable")
        finally:
            slots.release()

    do_GET = do_POST = do_DELETE = handle_call


class Server(ThreadingMixIn, UnixStreamServer):
    daemon_threads = True


def serve(path=LISTEN):
    if os.path.exists(path):
        os.unlink(path)
    old = os.umask(0o117)
    try:
        server = Server(path, Handler)
    finally:
        os.umask(old)
    return server


if __name__ == "__main__":
    serve().serve_forever()
