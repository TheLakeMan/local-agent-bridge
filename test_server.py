from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection, HTTPSConnection, RemoteDisconnected
import json
from pathlib import Path
import socket
import ssl
import stat
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from server import create_server


class ServerTestCase(unittest.TestCase):
    tls = False

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.token_file = self.root / "config" / "token"
        tls_paths = self.create_tls_fixture() if self.tls else {}
        self.server = create_server(
            ("127.0.0.1", 0), self.root / "data", self.token_file, **tls_paths
        )
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def create_tls_fixture(self):
        cert = self.root / "cert.pem"
        key = self.root / "key.pem"
        try:
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-sha256", "-days", "1", "-subj", "/CN=localhost",
                "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost",
                "-out", str(cert), "-keyout", str(key),
            ], check=True, capture_output=True, timeout=30)
        except FileNotFoundError:
            self.skipTest("OpenSSL executable is required to generate the loopback TLS certificate")
        except subprocess.CalledProcessError as error:
            self.fail(f"OpenSSL certificate generation failed: {error.stderr.decode(errors='replace')}")
        self.tls_context = ssl.create_default_context(cafile=str(cert))
        return {"cert": cert, "key": key}

    def request(self, method, path, *, body=None, auth="valid", headers=None):
        headers = dict(headers or {})
        if auth == "valid":
            headers["Authorization"] = "Bearer " + self.token_file.read_text().strip()
        elif auth is not None:
            headers["Authorization"] = auth
        if self.tls:
            connection = HTTPSConnection(
                *self.server.server_address, timeout=3, context=self.tls_context
            )
        else:
            connection = HTTPConnection(*self.server.server_address, timeout=3)
        try:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def post(self, text, **fields):
        return self.request("POST", "/messages", body=json.dumps({"text": text, **fields}))


class ServerTests(ServerTestCase):
    def test_missing_wrong_and_malformed_auth(self):
        for auth in (None, "Bearer incorrect", "Basic incorrect", "Bearer"):
            with self.subTest(auth=auth):
                self.assertEqual(self.request("GET", "/missing", auth=auth), (401, b""))
        self.assertEqual(self.request("CUSTOM", "/health", auth=None), (401, b""))

    def test_health_without_auth(self):
        self.assertEqual(self.request("GET", "/health", auth=None), (200, b"ok"))

    def test_oversize_body_rejected_before_read(self):
        self.assertEqual(self.request("POST", "/messages", body=b"",
                                      headers={"Content-Length": "65537"})[0], 413)

    def test_header_block_is_bounded(self):
        headers = {"X-Filler-One": "a" * 9000, "X-Filler-Two": "b" * 9000}
        self.assertEqual(self.request("GET", "/health", headers=headers, auth=None)[0], 431)

    def test_content_length_required_and_transfer_encoding_rejected(self):
        self.assertEqual(self.request("POST", "/messages",
                                      headers={"Transfer-Encoding": "chunked"})[0], 400)
        self.assertEqual(self.request("POST", "/messages", body=b"{}",
                                      headers={"Content-Length": "-1"})[0], 400)

    def test_echo_round_trip(self):
        status, response = self.post("Hello, café!", **{"from": "test"})
        self.assertEqual(status, 201)
        task_id = json.loads(response)["id"]
        status, response = self.request("GET", f"/messages/{task_id}/reply")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(response), {"text": "Hello, café!", "status": "done"})
        packet = json.loads((self.server.queue.done / f"{task_id}.json").read_bytes())
        self.assertEqual(packet["from"], "test")
        self.assertEqual(packet["command"], "echo")

    def test_concurrent_posts_process_their_own_task_with_backlog(self):
        self.server.queue.submit("0-earlier", "local", "echo", "Existing task")
        messages = ["First message", "Second message"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.post, messages))
        self.assertEqual(self.server.queue.get_status("0-earlier")["status"], "queued")
        ids = []
        for (status, response), message in zip(results, messages):
            self.assertEqual(status, 201)
            ids.append(json.loads(response)["id"])
            status, response = self.request("GET", f"/messages/{ids[-1]}/reply")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(response)["text"], message)
        self.assertEqual(len(set(ids)), 2)

    def test_token_permissions_and_reuse(self):
        self.assertEqual(stat.S_IMODE(self.token_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.token_file.parent.stat().st_mode), 0o700)
        token = self.token_file.read_bytes()
        self.assertGreaterEqual(len(token), 43)
        with create_server(("127.0.0.1", 0), self.root / "data", self.token_file):
            self.assertTrue(token == self.token_file.read_bytes())

    def test_rate_limit(self):
        for _ in range(30):
            self.assertEqual(self.request("GET", "/health", auth=None)[0], 200)
        self.assertEqual(self.request("GET", "/health", auth=None)[0], 429)

    def test_incomplete_request_hits_connection_deadline(self):
        with patch("server.CONNECTION_TIMEOUT", 0.2):
            with socket.create_connection(self.server.server_address, timeout=2) as client:
                client.sendall(b"GET /health HTTP/1.1\r\n")
                self.assertEqual(client.recv(1), b"")

    def test_bad_unknown_and_pending_ids(self):
        self.assertIn(self.request("GET", "/messages/../reply")[0], (400, 404))
        self.assertEqual(self.request("GET", "/messages/unknown/reply")[0], 404)
        self.server.queue.submit("pending", "local", "echo", "Pending task")
        self.assertIn(self.request("GET", "/messages/pending/reply")[0], (202, 409))

    def test_echo_validation_and_routes(self):
        for payload in ("../data", "é" * 2049, 123, "\ud800"):
            with self.subTest(payload=payload):
                self.assertEqual(self.post(payload)[0], 400)
        self.assertEqual(self.post("hello", command="shell")[0], 400)
        self.assertEqual(list(self.server.queue.inbox.iterdir()), [])
        self.assertEqual(self.request("GET", "/messages")[0], 405)
        self.assertEqual(self.request("CUSTOM", "/missing")[0], 404)


class TLSServerTests(ServerTestCase):
    tls = True

    def test_authenticated_echo_over_verified_tls(self):
        self.assertEqual(self.request("GET", "/health", auth=None), (200, b"ok"))
        self.assertEqual(self.request("POST", "/messages", auth=None, body="{}"), (401, b""))
        status, response = self.post("Hello over TLS, café!")
        self.assertEqual(status, 201)
        task_id = json.loads(response)["id"]
        status, response = self.request("GET", f"/messages/{task_id}/reply")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(response), {"text": "Hello over TLS, café!", "status": "done"})

    def test_plain_http_is_disconnected(self):
        connection = HTTPConnection(*self.server.server_address, timeout=3)
        self.addCleanup(connection.close)
        with self.assertRaises((RemoteDisconnected, ConnectionResetError)):
            connection.request("GET", "/health")
            connection.getresponse()


if __name__ == "__main__":
    unittest.main()
