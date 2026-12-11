"""Serve the agent bridge over HTTP or HTTPS."""

import argparse
from collections import OrderedDict, deque
from http.client import LineTooLong
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
from threading import Lock
from time import monotonic
from uuid import uuid4

from bridge import FileQueue, TaskError, check_id, echo, json_bytes, run_once
from diagnostics import COMMANDS, run_command


MAX_BODY = 64 * 1024
MAX_HEADERS = 16 * 1024
MAX_CONNECTIONS = 16
IDLE_TIMEOUT = 5
CONNECTION_TIMEOUT = 15
REQUEST_LIMIT = 30
RATE_WINDOW = 60
MAX_CLIENTS = 4096
REPLY_ROUTE = re.compile(r"/messages/([^/]+)/reply")
COMMAND_NAME = re.compile(r"[a-z_]{1,32}")


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON keys.")
    return result


def load_token(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.lstat().st_mode != (stat.S_IFDIR | 0o700):
        raise ValueError("Use a private token directory with mode 0700.")
    if not os.path.lexists(path):
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
            candidate = Path(temporary.name)
            try:
                os.fchmod(temporary.fileno(), 0o600)
                temporary.write(secrets.token_urlsafe(32).encode("ascii") + b"\n")
                temporary.close()
                try:
                    os.link(candidate, path)
                except FileExistsError:
                    pass
            finally:
                candidate.unlink(missing_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if os.fstat(source.fileno()).st_mode != (stat.S_IFREG | 0o600):
            raise ValueError("Use a regular token file with mode 0600.")
        raw = source.read(1025)
    token = raw.removesuffix(b"\n")
    if len(raw) > 1024 or not re.fullmatch(rb"[A-Za-z0-9._~+/-]+=*", token):
        raise ValueError("Invalid token file.")
    return token


class RateLimiter:
    def __init__(self):
        self.clients = OrderedDict()
        self.lock = Lock()

    def allow(self, ip):
        with self.lock:
            now = monotonic()
            cutoff = now - RATE_WINDOW
            while self.clients and next(iter(self.clients.values()))[-1] <= cutoff:
                self.clients.popitem(last=False)
            if ip not in self.clients:
                if len(self.clients) >= MAX_CLIENTS:
                    return False
                self.clients[ip] = deque()
            times = self.clients[ip]
            while times and times[0] <= cutoff:
                times.popleft()
            if len(times) >= REQUEST_LIMIT:
                return False
            times.append(now)
            self.clients.move_to_end(ip)
            return True


class BridgeServer(ThreadingHTTPServer):
    request_queue_size = MAX_CONNECTIONS

    def __init__(self, address, queue, token, *, runner=subprocess.run, tls_on=False):
        self.queue = queue
        self.token = token
        self.runner = runner
        self.tls_on = tls_on
        self.started_at = monotonic()
        self.rate_limiter = RateLimiter()
        self.connections = {}
        self.connections_lock = Lock()
        super().__init__(address, BridgeHandler)

    def process_request(self, request, client_address):
        request.settimeout(IDLE_TIMEOUT)
        with self.connections_lock:
            if len(self.connections) >= MAX_CONNECTIONS:
                self.shutdown_request(request)
                return
            self.connections[request] = monotonic() + CONNECTION_TIMEOUT
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self.connections_lock:
                self.connections.pop(request, None)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.connections_lock:
                self.connections.pop(request, None)

    def service_actions(self):
        # An idle timeout alone does not stop a client drip-feeding bytes.
        with self.connections_lock:
            now = monotonic()
            for request, deadline in self.connections.items():
                if now >= deadline:
                    try:
                        request.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if not isinstance(error, (BrokenPipeError, ConnectionResetError, ssl.SSLError, TimeoutError)):
            print("agent-bridge: request processing error", file=sys.stderr)


class HeaderReader:
    def __init__(self, stream):
        self.stream = stream
        self.remaining = MAX_HEADERS

    def readline(self, limit):
        line = self.stream.readline(min(limit, self.remaining + 1))
        self.remaining -= len(line)
        if self.remaining < 0:
            raise LineTooLong("header block")
        return line


class BridgeHandler(BaseHTTPRequestHandler):
    def parse_request(self):
        stream = self.rfile
        self.rfile = HeaderReader(stream)
        try:
            return super().parse_request()
        finally:
            self.rfile = stream

    def log_message(self, format, *args):
        # Standard access and error messages can include raw request text.
        pass

    def send_error(self, code, message=None, explain=None):
        self.respond(code)

    def respond(self, code, body=b"", content_type="text/plain; charset=utf-8", **headers):
        self.close_connection = True
        self.send_response(code)
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", content_type)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def respond_json(self, code, value):
        self.respond(code, json_bytes(value), "application/json")

    def __getattr__(self, name):
        # Route every HTTP method through the same authentication check.
        if name.startswith("do_"):
            return self.dispatch
        raise AttributeError(name)

    def authorized(self):
        values = self.headers.get_all("Authorization", [])
        if len(values) != 1:
            return False
        scheme, separator, credential = values[0].partition(" ")
        if not separator or scheme.lower() != "bearer":
            return False
        try:
            supplied = credential.lstrip(" ").encode("ascii")
        except UnicodeError:
            return False
        return hmac.compare_digest(self.server.token, supplied)

    def dispatch(self):
        health = self.path == "/health" and self.command == "GET"
        if not self.server.rate_limiter.allow(self.client_address[0]):
            self.respond(429, Retry_After=str(RATE_WINDOW))
        elif health:
            self.respond(200, b"ok")
        elif not self.authorized():
            self.respond(401, WWW_Authenticate="Bearer")
        elif self.path == "/messages":
            if self.command == "POST":
                self.submit_message()
            else:
                self.respond(405, Allow="POST")
        elif self.path == "/health":
            self.respond(405, Allow="GET")
        elif match := REPLY_ROUTE.fullmatch(self.path):
            if self.command == "GET":
                self.get_reply(match[1])
            else:
                self.respond(405, Allow="GET")
        else:
            self.respond(404)

    def submit_message(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                or not re.fullmatch(r"[0-9]+", lengths[0])):
            self.respond_json(400, {"error": "bad_request"})
            return
        length = lengths[0].lstrip("0") or "0"
        if len(length) > len(str(MAX_BODY)) or int(length) > MAX_BODY:
            self.respond_json(413, {"error": "body_too_large"})
            return

        length = int(length)
        try:
            body = self.rfile.read(length)
        except TimeoutError:
            self.respond(408)
            return
        queue = self.server.queue
        task_id = uuid4().hex
        try:
            if len(body) != length:
                raise ValueError
            message = json.loads(body.decode("utf-8"), object_pairs_hook=unique_object)
            if not isinstance(message, dict):
                raise ValueError
        except (ValueError, RecursionError):
            self.respond_json(400, {"error": "bad_request"})
            return
        if message.get("type") == "command":
            self.submit_command(task_id, message)
            return

        try:
            if message.keys() - {"text", "from"}:
                raise ValueError
            sender = message.get("from", "http")
            if not isinstance(sender, str) or not sender.strip():
                raise ValueError
            sender.encode("utf-8")
            payload = message.get("text")
            echo({"payload": payload})
            queue.submit(task_id, sender, "echo", payload)
        except ValueError:
            self.respond_json(400, {"error": "bad_request"})
            return

        run_once(queue, task_id=task_id)
        self.submitted(task_id)

    def submit_command(self, task_id, message):
        if message.keys() - {"type", "command"}:
            self.respond_json(400, {"error": "extra_fields"})
            return
        command = message.get("command")
        if not isinstance(command, str) or not COMMAND_NAME.fullmatch(command):
            self.respond_json(400, {"error": "bad_request"})
            return
        if command not in COMMANDS:
            self.respond_json(400, {"error": "unknown_command"})
            return
        queue = self.server.queue
        queue.submit(task_id, "http", command, None)
        if command == "bridge_restart":
            delayed = None

            def defer(action):
                nonlocal delayed
                delayed = action

            def after_persist():
                error = delayed() if delayed else None
                return self.reply_bytes(command, error) if error else None

            run_once(queue, task_id=task_id, after_persist=after_persist,
                     diagnostic=lambda name: self.command_reply(name, after_persist=defer))
        else:
            run_once(queue, task_id=task_id, diagnostic=self.command_reply)
        self.submitted(task_id)

    def command_reply(self, command, *, after_persist=None):
        if command not in COMMANDS:
            raise TaskError("Command is not on the allowlist.")
        return self.reply_bytes(command, run_command(command, self.server, after_persist=after_persist))

    @staticmethod
    def reply_bytes(command, output):
        return json_bytes({
            "status": "done", "command": command, "output": output,
        })

    def submitted(self, task_id):
        queue = self.server.queue
        if queue.get_status(task_id)["status"] == "done":
            self.respond_json(201, {"id": task_id})
        else:
            self.respond(500)

    def get_reply(self, task_id):
        queue = self.server.queue
        try:
            check_id(task_id)
            record = queue.get_status(task_id)
        except TaskError:
            self.respond(404)
            return
        state = record["status"]
        if state != "done":
            self.respond_json(409, {"status": state})
            return
        directory = queue.artifacts / task_id
        if record.get("artifact") == f"artifacts/{task_id}/reply.json":
            self.respond(200, (directory / "reply.json").read_bytes(), "application/json")
            return
        text = (directory / "echo.txt").read_bytes().decode("utf-8")
        self.respond_json(200, {"text": text, "status": state})


def create_server(address, data_dir, token_file, *, cert=None, key=None, runner=subprocess.run):
    if bool(cert) != bool(key):
        raise ValueError("Provide both TLS certificate and key paths.")
    context = None
    if cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        # An explicit password prevents OpenSSL prompting on encrypted keys.
        context.load_cert_chain(cert, key, password="")

    token = load_token(token_file)
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    server = BridgeServer(address, FileQueue(data_dir), token, runner=runner, tls_on=context is not None)
    if context is not None:
        try:
            server.socket = context.wrap_socket(
                server.socket, server_side=True, do_handshake_on_connect=False
            )
        except BaseException:
            server.server_close()
            raise
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="0.0.0.0", help="IPv4 listen address")
    parser.add_argument("--port", type=int, default=os.getenv("AGENT_BRIDGE_PORT", "8787"))
    parser.add_argument("--data-dir", type=Path, default=os.getenv(
        "AGENT_BRIDGE_DATA_DIR", "~/.local/share/agent-bridge"
    ))
    parser.add_argument("--token-file", type=Path, default=os.getenv(
        "AGENT_BRIDGE_TOKEN_FILE", "~/.config/agent-bridge/token"
    ))
    parser.add_argument("--cert", type=Path, default=os.getenv("AGENT_BRIDGE_CERT"))
    parser.add_argument("--key", type=Path, default=os.getenv("AGENT_BRIDGE_KEY"))
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("Port must be between 0 and 65535.")
    try:
        server = create_server(
            (args.bind, args.port), args.data_dir.expanduser(), args.token_file.expanduser(),
            cert=args.cert.expanduser() if args.cert else None,
            key=args.key.expanduser() if args.key else None,
        )
    except (ValueError, OSError) as error:
        parser.exit(1, f"agent-bridge: {error}\n")
    with server:
        if args.cert is None:
            print("WARNING: Plain HTTP leaves traffic and the bearer token unencrypted "
                  "in transit.", file=sys.stderr, flush=True)
        print(f"agent-bridge: listening on {args.bind}:{server.server_port}", file=sys.stderr)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
