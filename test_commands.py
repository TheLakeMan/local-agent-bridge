"""Exercise the diagnostic allowlist through the HTTP server."""

import json
import os
from pathlib import Path
import subprocess
from unittest.mock import patch

from test_server import ServerTestCase


class CommandTests(ServerTestCase):
    def post_command(self, name, **fields):
        return self.request("POST", "/messages", body=json.dumps({
            "type": "command", "command": name, **fields,
        }))

    def result(self, name):
        status, response = self.post_command(name)
        self.assertEqual(status, 201)
        task_id = json.loads(response)["id"]
        status, response = self.request("GET", f"/messages/{task_id}/reply")
        self.assertEqual(status, 200)
        reply = json.loads(response)
        self.assertEqual(reply["status"], "done")
        self.assertEqual(reply["command"], name)
        self.assertFalse(self.server.token in response, "Credential leaked")
        self.assertTrue((self.server.queue.done / f"{task_id}.json").is_file())
        return reply["output"]

    def run_fixture(self, argv, **kwargs):
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertGreater(kwargs["timeout"], 0)
        self.assertLessEqual(kwargs["timeout"], 10)
        expected_env = {
            "PATH": f"/usr/bin:/usr/local/bin:{Path.home() / '.local/bin'}",
            "HOME": str(Path.home()),
            "LC_ALL": "C",
        }
        if argv[0] == "systemctl":
            expected_env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
        self.assertEqual(kwargs["env"], expected_env)
        self.assertEqual(kwargs["cwd"], self.bridge_repo)
        if argv[0] == "git":
            self.assertEqual(argv[1:6], [
                "--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C",
            ])
            self.assertIn(Path(argv[6]), (self.bridge_repo, self.secondary_repo))
            fixtures = {
                ("rev-parse", "--short", "HEAD"): b"abc1234\n",
                ("rev-parse", "--abbrev-ref", "HEAD"): b"main\n",
                ("log", "-1", "--no-show-signature", "--format=%s", "HEAD", "--"): self.subject,
                ("status", "--porcelain=v1", "-z", "--untracked-files=all",
                 "--ignore-submodules=dirty"): b" M a\0MM b\0?? c\0R  new\0old\0",
            }
            code, stdout = 0, fixtures[tuple(argv[7:])]
        else:
            systemctl = ("systemctl", "--user", "--no-ask-password")
            fixtures = {
                ("tailscale", "funnel", "status"): (0, b"https://bridge.example.ts.net:443/\n"),
                ("codex", "--version"): (0, b"codex-cli 1.2.3\n"),
                ("claude", "--version"): (0, b"2.3.4 (Claude Code)\n"),
                ("free", "-m"): (0, b" total used free shared buff/cache available\n"
                                    b"Mem: 3800 1000 2000 5 800 2800\nSwap: 100 10 90\n"),
                systemctl + ("is-active", "agent-bridge.service"): (3, b"inactive\n"),
                systemctl + ("is-enabled", "agent-bridge.service"): (1, b"disabled\n"),
                systemctl + ("show", "agent-bridge.service", "-p", "MemoryCurrent", "--value"):
                    (0, b"123456\n"),
            }
            code, stdout = fixtures[tuple(argv)]
        os.write(kwargs["stdout"], stdout)
        return subprocess.CompletedProcess(argv, code)

    def setUp(self):
        super().setUp()
        self.bridge_repo = Path(__file__).resolve().parent
        self.secondary_repo = self.root / "example-repo"
        self.subject = b"Diagnostic test\n"
        self.runner = patch.object(self.server, "runner", self.run_fixture)
        self.runner.start()
        self.addCleanup(self.runner.stop)

    def test_bridge_status(self):
        output = self.result("bridge_status")
        self.assertEqual(output["commit"], "abc1234")
        self.assertGreaterEqual(output["uptime_seconds"], 0)
        self.assertEqual(output["queue"], {"inbox": 0, "claimed": 1, "done": 0, "status": 1})
        self.assertIs(output["tls_on"], False)
        self.assertEqual(output["funnel_hostname"], "bridge.example.ts.net")

    def test_funnel_unavailable(self):
        def missing_funnel(argv, **kwargs):
            if argv[0] == "tailscale":
                raise FileNotFoundError
            return self.run_fixture(argv, **kwargs)

        with patch.object(self.server, "runner", missing_funnel):
            self.assertIsNone(self.result("bridge_status")["funnel_hostname"])

    def check_git(self, name, repo):
        def check_path(argv, **kwargs):
            self.assertEqual(Path(argv[6]), repo)
            return self.run_fixture(argv, **kwargs)

        with patch.object(self.server, "runner", check_path):
            self.assertEqual(self.result(name), {
                "branch": "main", "commit": "abc1234", "subject": "Diagnostic test",
                "counts": {"modified": 2, "untracked": 1, "staged": 2, "total": 4},
            })

    def test_bridge_git(self):
        self.check_git("bridge_git", self.bridge_repo)

    def test_secondary_repo_git(self):
        with patch.dict(os.environ, AGENT_BRIDGE_SECONDARY_REPO=str(self.secondary_repo)):
            self.check_git("secondary_repo_git", self.secondary_repo)

    def test_secondary_repo_git_requires_absolute_path(self):
        for path in ("", "example-repo"):
            with self.subTest(path=path), patch.dict(os.environ, AGENT_BRIDGE_SECONDARY_REPO=path):
                with patch.object(self.server, "runner") as runner:
                    self.assertEqual(self.result("secondary_repo_git"),
                                     {"ok": False, "error": "command_failed"})
                    runner.assert_not_called()

    def test_agents_available(self):
        with patch("diagnostics.shutil.which", return_value="/fake/path"), \
                patch("diagnostics.process_names", return_value={"codex"}):
            output = self.result("agents_available")
        self.assertEqual(output["codex"], {"found": True, "version": "codex-cli 1.2.3"})
        self.assertEqual(output["claude"], {"found": True, "version": "2.3.4 (Claude Code)"})
        self.assertIs(output["codex_process_running"], True)
        self.assertIs(output["claude_process_running"], False)
        self.assertIn("names only", output["note"])

    def test_system_summary(self):
        output = self.result("system_summary")
        self.assertEqual(output["memory_mib"]["total"], 3800)
        self.assertEqual(output["swap_mib"], {"total": 100, "used": 10, "free": 90})
        self.assertEqual(set(output["disk_bytes"]), {"root", "home"})
        self.assertGreater(output["disk_bytes"]["root"]["total"], 0)
        self.assertEqual(len(output["load_average"]), 3)

    def test_bridge_service(self):
        self.assertEqual(self.result("bridge_service"), {
            "active_state": "inactive", "enabled_state": "disabled", "memory_current_bytes": 123456,
        })

    def test_bridge_service_does_not_inherit_environment(self):
        with patch.dict(os.environ, {
            "XDG_RUNTIME_DIR": "/unexpected/runtime",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/unexpected/bus",
            "BRIDGE_TEST_INHERITED": "unexpected",
        }):
            self.assertEqual(self.result("bridge_service")["memory_current_bytes"], 123456)
            self.assertEqual(self.result("system_summary")["memory_mib"]["total"], 3800)

    def test_invalid_commands(self):
        for name in ("unknown", "echo", "../", "/etc/passwd", "a;b", "a|b", "a\nb",
                     "$(id)", "a" * 33, None, 7, [], {}):
            with self.subTest(name=name):
                status, body = self.post_command(name)
                self.assertEqual(status, 400)
                expected = "unknown_command" if name in ("unknown", "echo") else "bad_request"
                self.assertEqual(json.loads(body), {"error": expected})
        for fields in ({"args": []}, {"args": None}, {"path": "/etc/passwd"},
                       {"from": "http"}, {"text": "hi"}):
            with self.subTest(fields=fields):
                status, body = self.post_command("bridge_status", **fields)
                self.assertEqual((status, json.loads(body)), (400, {"error": "extra_fields"}))
        for body in ('{"type":"command"}', '{"type":7,"command":"bridge_status"}',
                     '{"type":"command","command":"unknown","command":"bridge_status"}'):
            status, response = self.request("POST", "/messages", body=body)
            self.assertEqual((status, json.loads(response)), (400, {"error": "bad_request"}))
        self.assertEqual(list(self.server.queue.inbox.iterdir()), [])
        self.assertEqual(list(self.server.queue.done.iterdir()), [])

    def test_body_limit_and_auth(self):
        body = '{"type":"command","command":"bridge_status"}'
        for auth in (None, "Bearer incorrect"):
            self.assertEqual(self.request("POST", "/messages", body=body, auth=auth), (401, b""))
        self.assertEqual(self.request("POST", "/messages", body=body + " " * (65536 - len(body)))[0], 201)
        self.assertEqual(self.request("POST", "/messages", body=body + " " * 65536)[0], 413)

    def test_no_secret_leak(self):
        from diagnostics import sanitize

        label = "PRIVATE KEY"
        fake = ("Bearer shortbearer", "api_key=shortkey", 'password="two words"',
                "secret: shortsecret", "token=shorttoken",
                "a" * 40, "QWxhZGRpbjpvcGVuX3Nlc2FtZQ==", f"-----BEGIN {label}-----",
                "pem-data", f"-----END {label}-----")
        credential = self.server.token.decode("ascii")
        self.subject = ("Subject " + credential + " " + " ".join(fake[:7]) + "\n").encode()
        output = self.result("bridge_git")
        cleaned = sanitize("\n".join((credential, *fake)), credential)
        for secret in (credential, "shortbearer", "shortkey", "two words", "shortsecret",
                       "shorttoken", *fake[5:]):
            self.assertFalse(secret in cleaned or secret in output["subject"], "Secret leaked")

    def test_failure_and_timeout(self):
        for error, expected in (
            (OSError(self.server.token), "command_failed"),
            (subprocess.TimeoutExpired(["free", "-m"], 10), "timeout"),
        ):
            with patch.object(self.server, "runner", side_effect=error):
                self.assertEqual(self.result("system_summary"), {"ok": False, "error": expected})

    def test_stdout_limit(self):
        def overflow(argv, **kwargs):
            self.run_fixture(argv, **kwargs)
            try:
                for _ in range(32):
                    os.write(kwargs["stdout"], b"x" * 1024)
            except BrokenPipeError:
                pass
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(self.server, "runner", overflow):
            self.assertEqual(self.result("system_summary"), {"ok": False, "error": "command_failed"})
