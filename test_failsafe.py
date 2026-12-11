"""Exercise failsafe commands without invoking or signaling real agents."""

import json
import os
from pathlib import Path
import signal
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import failsafe
from test_server import ServerTestCase
from server import create_server


GROK_START = (
    "systemd-run", "--user", "--unit=bridge-failsafe-grokbot", "--collect",
    "--description=Bridge failsafe Grok Bot", "/opt/example-agent",
)
CODEX_START = (
    "systemd-run", "--user", "--unit=bridge-failsafe-codex", "--collect",
    "--property=KillMode=process", "/fake/codex", "app-server", "daemon", "start",
)
RESTART = (
    "systemd-run", "--user", "--on-active=2s", "--unit=bridge-failsafe-restart",
    "--collect", "systemctl", "--user", "restart", "agent-bridge.service",
)
GROK_KILL = (
    "systemctl", "--user", "--no-ask-password", "kill", "--signal=SIGKILL",
    "bridge-failsafe-grokbot.service",
)
CODEX_KILL = GROK_KILL[:-1] + ("bridge-failsafe-codex.service",)
UNIT_SHOW = ("systemctl", "--user", "--no-ask-password", "show", "-p", "InvocationID", "--value")
GROK_SHOW = (*UNIT_SHOW, "bridge-failsafe-grokbot.service")
CODEX_SHOW = (*UNIT_SHOW, "bridge-failsafe-codex.service")
CODEX_VERSION = ("codex", "app-server", "daemon", "version")
CLAUDE_VERSION = ("claude", "--version")
CLAUDE_AUTH = ("claude", "auth", "status")


class FailsafeTests(ServerTestCase):
    def replace(self, name, **kwargs):
        mock = patch(name, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def setUp(self):
        super().setUp()
        self.replace("failsafe.GROKBOT_EXECUTABLE", new=Path(GROK_START[-1]))
        self.now = 1_000
        self.replace("failsafe.clock", side_effect=lambda: self.now)
        self.replace("failsafe.sleep")
        self.scan = self.replace("failsafe.scan_processes", side_effect=self.scan_fixture)
        self.replace("failsafe.shutil.which", side_effect=lambda name, **_: "/fake/" + name)
        self.kill = self.replace("failsafe.os.kill", side_effect=self.terminate)
        self.unit = self.replace("failsafe.unit_contains", return_value=False)
        self.sockets = self.replace("failsafe.established_tcp_count", return_value=2)
        self.desktop = self.replace("failsafe.desktop_status", return_value={
            "version": 1, "pid": 101, "appVersion": "1.7.0", "startedAtMs": 990_000,
            "signedIn": True, "other": "fixture-private",
        })
        self.processes = {}
        self.keep_running = False
        self.launch_appears = True
        self.logged_in = True
        self.grok_invocation_id = b"1" * 32
        self.codex_invocation_id = b"2" * 32
        self.run = Mock(side_effect=self.run_fixture)
        self.server.runner = self.run

    def scan_fixture(self):
        return {pid: (kind, started) for pid, (name, argv, started) in self.processes.items()
                if (kind := failsafe.process_kind(name, argv))}

    def terminate(self, pid, sig):
        if not self.keep_running:
            self.processes.pop(pid, None)

    def grok(self):
        self.processes.update({
            101: ("example-agent", (b"/opt/example-agent",), 1),
            102: ("example-agent", (b"example-agent", b"--type=renderer", b"cmdline-private"), 2),
        })

    def codex(self):
        self.processes.update({
            201: ("codex", (b"codex", b"app-server", b"--listen", b"unix://fixture-private"), 3),
            202: ("codex", (b"codex", b"app-server", b"daemon", b"pid-update-loop"), 4),
            203: ("codex", (b"codex", b"resume", b"cmdline-private"), 5),
        })

    def run_fixture(self, argv, **kwargs):
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertGreater(kwargs["timeout"], 0)
        self.assertLessEqual(kwargs["timeout"], 10)
        expected = {
            "HOME": os.fspath(Path.home()),
            "PATH": f"/usr/bin:/usr/local/bin:{Path.home() / '.local/bin'}",
            "LC_ALL": "C",
        }
        if argv[0] in ("systemd-run", "systemctl"):
            expected["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
        self.assertEqual(kwargs["env"], expected)
        command = tuple(argv)
        code, output = 0, b""
        if command == GROK_START:
            if self.launch_appears:
                self.grok()
        elif command == CODEX_START:
            if self.launch_appears:
                self.codex()
        elif command == RESTART:
            [reply] = self.server.queue.artifacts.glob("*/reply.json")
            self.assertEqual(self.server.queue.get_status(reply.parent.name)["status"], "done")
            self.assertEqual(self.request("GET", f"/messages/{reply.parent.name}/reply"),
                             (200, reply.read_bytes()))
            self.assertEqual(json.loads(reply.read_bytes())["output"]["result"], "scheduled")
        elif command == GROK_SHOW:
            output = self.grok_invocation_id
        elif command == CODEX_SHOW:
            output = self.codex_invocation_id
        elif command in (GROK_KILL, CODEX_KILL):
            for pid in ((101,) if command == GROK_KILL else (201, 202)):
                self.processes.pop(pid, None)
        elif command == CODEX_VERSION:
            output = json.dumps({
                "status": "running" if 201 in self.processes else "stopped",
                "pid": 201, "managedCodexVersion": "1.2.3",
                "cliVersion": "1.2.4", "appServerVersion": "1.2.3",
                "socketPath": "fixture-private", "extra": self.server.token.decode(),
            }).encode()
        elif command == CLAUDE_VERSION:
            output = b"2.3.4 (Claude Code)\n"
        elif command == CLAUDE_AUTH:
            code = int(not self.logged_in)
            output = json.dumps({
                "loggedIn": self.logged_in, "email": "fixture-private", "authMethod": "private",
            }).encode()
        else:
            self.fail(f"Unexpected subprocess argv {argv}")
        os.write(kwargs["stdout"], output)
        return subprocess.CompletedProcess(argv, code)

    def invoke(self, name):
        status, body = self.request("POST", "/messages", body=json.dumps({
            "type": "command", "command": name,
        }))
        self.assertEqual(status, 201)
        task_id = json.loads(body)["id"]
        status, body = self.request("GET", f"/messages/{task_id}/reply")
        self.assertEqual(status, 200)
        for private in (self.server.token, b"fixture-private", b"cmdline-private"):
            self.assertNotIn(private, body)
        reply = json.loads(body)
        self.assertEqual(reply["status"], "done")
        self.assertEqual(reply["command"], name)
        self.assertEqual((self.server.queue.artifacts / task_id / "reply.json").read_bytes(), body)
        return reply["output"]

    def test_grok_status_and_stale_desktop_metadata(self):
        self.grok()
        self.assertEqual(self.invoke("grokbot_status"), {
            "result": "ok", "running": True, "pid": 101, "appVersion": "1.7.0",
            "signedIn": True, "uptime_seconds": 10, "established_tcp_count": 2,
        })
        self.sockets.assert_called_once_with(101)
        self.processes.pop(101)
        down = self.invoke("grokbot_status")
        self.assertFalse(down["running"])
        self.assertEqual(down["appVersion"], "1.7.0")
        self.assertIsNone(down["pid"])
        self.assertIsNone(down["signedIn"])
        self.assertIsNone(down["uptime_seconds"])
        self.assertEqual(down["established_tcp_count"], 0)

    def test_codex_status_matches_backend_only(self):
        self.codex()
        self.assertEqual(self.invoke("codex_status"), {
            "result": "ok", "running": True, "pid": 201, "managedCodexVersion": "1.2.3",
            "cliVersion": "1.2.4", "appServerVersion": "1.2.3",
        })
        self.processes.pop(201)
        down = self.invoke("codex_status")
        self.assertFalse(down["running"])
        self.assertIsNone(down["pid"])

    def test_claude_status_reports_interactive_and_work_separately(self):
        self.processes[301] = ("claude", (b"/fake/claude", b"cmdline-private"), 6)
        self.assertEqual(self.invoke("claude_status"), {
            "result": "ok", "running": True, "found": True, "version": "2.3.4 (Claude Code)",
            "logged_in": True, "work_run_active": False,
        })
        self.processes[301] = ("claude", (b"claude", b"-p", b"cmdline-private"), 6)
        down = self.invoke("claude_status")
        self.assertFalse(down["running"])
        self.assertTrue(down["work_run_active"])

    def test_starts_when_down_use_fixed_argv_and_report_running(self):
        with patch.dict(os.environ, {"XAI_API_KEY": "fixture-private", "XDG_RUNTIME_DIR": "/wrong"}):
            for command, argv, unit in (
                ("grokbot_start", GROK_START, "bridge-failsafe-grokbot"),
                ("codex_start", CODEX_START, "bridge-failsafe-codex"),
            ):
                self.assertEqual(self.invoke(command), {
                    "result": "started", "unit": unit, "running": True,
                })
                self.assertEqual(tuple(self.run.call_args_list[-2].args[0]), argv)

    def test_start_reports_when_process_has_not_appeared(self):
        self.launch_appears = False
        self.assertEqual(self.invoke("grokbot_start"), {
            "result": "started", "unit": "bridge-failsafe-grokbot", "running": False,
        })

    def test_status_reports_missing_clis(self):
        with patch("failsafe.shutil.which", return_value=None):
            self.assertEqual(self.invoke("claude_status"), {
                "result": "ok", "running": False, "found": False, "version": None,
                "logged_in": False, "work_run_active": False,
            })
            self.assertEqual(self.invoke("claude_start"), {
                "result": "failed", "found": False, "logged_in": False,
            })
            self.assertEqual(self.invoke("codex_status"), {
                "result": "ok", "running": False, "pid": None, "managedCodexVersion": None,
                "cliVersion": None, "appServerVersion": None,
            })
        self.run.assert_not_called()

    def test_already_running_and_not_running_do_not_consume_cooldown(self):
        self.grok()
        self.codex()
        for target in ("grokbot", "codex"):
            self.assertEqual(self.invoke(target + "_start")["result"], "already_running")
        self.processes.clear()
        for target in ("grokbot", "codex", "claude"):
            self.assertEqual(self.invoke(target + "_stop")["result"], "not_running")
        self.run.assert_not_called()
        self.kill.assert_not_called()
        self.assertFalse((self.server.queue.queue / "failsafe-cooldown.json").exists())
        self.assertEqual(self.invoke("grokbot_start")["result"], "started")

    def test_claude_start_only_verifies(self):
        self.processes[301] = ("claude", (b"claude",), 6)
        self.assertEqual(self.invoke("claude_start"), {
            "result": "ok", "found": True, "logged_in": True,
        })
        self.now += 300
        self.logged_in = False
        self.assertEqual(self.invoke("claude_start"), {
            "result": "failed", "found": True, "logged_in": False,
        })
        self.assertEqual([tuple(c.args[0]) for c in self.run.call_args_list],
                         [CLAUDE_VERSION, CLAUDE_AUTH] * 2)
        self.kill.assert_not_called()

    def test_cooldown_shared_by_start_and_stop_and_survives_server_recreation(self):
        self.assertEqual(self.invoke("grokbot_start")["result"], "started")
        state = self.server.queue.queue / "failsafe-cooldown.json"
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o600)
        self.now += 11
        self.assertEqual(self.invoke("grokbot_stop")["result"], "cooldown")
        with create_server(("127.0.0.1", 0), self.root / "data", self.token_file,
                           runner=self.run) as replacement:
            import diagnostics

            with replacement.queue.lock():
                reply = diagnostics.run_command("grokbot_stop", replacement)
            self.assertEqual(reply["result"], "cooldown")
            self.assertEqual(reply["retry_after_seconds"], 289)
        self.kill.assert_not_called()
        self.now += 289
        self.assertEqual(self.invoke("grokbot_stop")["result"], "stopped")
        self.assertEqual(self.invoke("grokbot_start")["result"], "cooldown")

    def test_stops_signal_only_matching_pids_and_warn_for_grok(self):
        self.grok()
        self.codex()
        self.processes[301] = ("claude", (b"claude",), 6)
        grok = self.invoke("grokbot_stop")
        self.assertEqual(grok["result"], "stopped")
        self.assertIn("grokbot_start", grok["warning"])
        self.assertEqual(self.invoke("codex_stop")["result"], "stopped")
        self.assertEqual(self.invoke("claude_stop")["result"], "stopped")
        self.assertEqual([call.args for call in self.kill.call_args_list], [
            (101, signal.SIGTERM), (202, signal.SIGTERM), (201, signal.SIGTERM),
            (301, signal.SIGTERM),
        ])
        self.run.assert_not_called()

    def test_work_runs_block_all_stops(self):
        self.grok()
        self.codex()
        self.processes[301] = ("claude", (b"claude",), 6)
        for argv in ((b"/fake/codex", b"exec", b"cmdline-private"),
                     (b"/fake/claude", b"--model", b"mock", b"-p", b"cmdline-private")):
            self.processes[401] = ("other", argv, 7)
            for target in ("grokbot", "codex", "claude"):
                with self.subTest(argv=argv[:2], target=target):
                    self.assertEqual(self.invoke(target + "_stop")["result"], "work_in_progress")
        self.kill.assert_not_called()
        self.run.assert_not_called()
        self.assertFalse((self.server.queue.queue / "failsafe-cooldown.json").exists())

    def test_escalation_requires_failsafe_launch_and_current_unit_membership(self):
        self.grok()
        self.codex()
        self.keep_running = True
        self.unit.return_value = True
        self.assertEqual(self.invoke("grokbot_stop")["result"], "failed")
        self.run.assert_not_called()
        self.processes.clear()
        self.now += 300
        self.invoke("grokbot_start")
        self.invoke("codex_start")
        self.now += 300
        self.unit.return_value = False
        self.assertEqual(self.invoke("codex_stop")["result"], "failed")
        self.unit.return_value = True
        self.assertEqual(self.invoke("grokbot_stop")["result"], "stopped")
        self.assertEqual([tuple(c.args[0]) for c in self.run.call_args_list],
                         [GROK_START, GROK_SHOW, CODEX_START, CODEX_SHOW,
                          CODEX_SHOW, GROK_SHOW, GROK_KILL])

    def test_replaced_unit_cannot_be_escalated(self):
        self.invoke("codex_start")
        self.now += 300
        self.keep_running = True
        self.unit.return_value = True
        self.codex_invocation_id = b"3" * 32
        self.assertEqual(self.invoke("codex_stop")["result"], "failed")
        self.assertEqual([tuple(c.args[0]) for c in self.run.call_args_list],
                         [CODEX_START, CODEX_SHOW, CODEX_SHOW])

    def test_codex_escalates_only_through_its_verified_unit(self):
        self.invoke("codex_start")
        self.now += 300
        self.keep_running = True
        self.unit.return_value = True
        self.assertEqual(self.invoke("codex_stop")["result"], "stopped")
        self.assertEqual([tuple(c.args[0]) for c in self.run.call_args_list],
                         [CODEX_START, CODEX_SHOW, CODEX_SHOW, CODEX_KILL])
        self.assertEqual([c.args for c in self.kill.call_args_list],
                         [(202, signal.SIGTERM), (201, signal.SIGTERM)])
        self.assertIn(203, self.processes)

    def test_restart_schedules_after_reply_write_and_obeys_cooldown(self):
        self.assertEqual(self.invoke("bridge_restart"), {"result": "scheduled", "delay_seconds": 2})
        self.assertEqual(self.invoke("bridge_restart"), {"result": "cooldown", "retry_after_seconds": 300})
        self.assertEqual([tuple(c.args[0]) for c in self.run.call_args_list], [RESTART])
        self.kill.assert_not_called()

    def test_restart_scheduler_failure_uses_existing_error_code(self):
        self.run.side_effect = OSError("fixture-private")
        self.assertEqual(self.invoke("bridge_restart"), {
            "result": "failed", "ok": False, "error": "command_failed",
        })

    def test_start_timeout_uses_existing_error_code(self):
        self.run.side_effect = subprocess.TimeoutExpired(GROK_START, 10)
        self.assertEqual(self.invoke("grokbot_start"), {
            "result": "failed", "ok": False, "error": "timeout",
        })
        self.assertEqual(self.invoke("grokbot_start")["result"], "cooldown")

    def test_command_validation_and_auth(self):
        for name, error, fields in (
            ("bridge_stop", "unknown_command", {}),
            ("unknown", "unknown_command", {}),
            ("grokbot_start;ls", "bad_request", {}),
            ("../", "bad_request", {}),
            ("grokbot_start", "extra_fields", {"args": []}),
            ("codex_stop", "extra_fields", {"pid": 201}),
        ):
            status, body = self.request("POST", "/messages", body=json.dumps({
                "type": "command", "command": name, **fields,
            }))
            self.assertEqual((status, json.loads(body)), (400, {"error": error}))
        body = '{"type":"command","command":"grokbot_start"}'
        for auth in (None, "Bearer wrong"):
            self.assertEqual(self.request("POST", "/messages", body=body, auth=auth), (401, b""))
        self.assertEqual(self.request("POST", "/messages", body=body + " " * 65536)[0], 413)
        self.run.assert_not_called()
        self.kill.assert_not_called()


class ProcTests(unittest.TestCase):
    def test_proc_scan_filters_zombies_and_keeps_only_match_and_identity(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as temp:
            proc = Path(temp)
            for pid, name, argv, state in (
                (101, "example-agent", b"example-agent", "S"),
                (102, "example-agent", b"example-agent\0--type=renderer", "S"),
                (103, "example-agent", b"example-agent", "Z"),
                (104, "other", b"/fake/claude\0--print\0fixture-private", "S"),
            ):
                entry = proc / str(pid)
                entry.mkdir()
                (entry / "comm").write_text(name + "\n")
                (entry / "cmdline").write_bytes(argv + b"\0")
                (entry / "stat").write_text(f"{pid} (name with ) parentheses) {state}"
                                            + " 0" * 18 + f" {pid * 2}")
            with patch.object(failsafe, "PROC", proc), \
                    patch.object(failsafe, "GROKBOT_EXECUTABLE", Path(GROK_START[-1])):
                self.assertEqual(failsafe.scan_processes(), {
                    101: ("grokbot", 202), 104: ("claude_work", 208),
                })

    def test_reads_only_established_sockets_owned_by_main_pid(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as temp:
            proc = Path(temp)
            fd = proc / "101" / "fd"
            fd.mkdir(parents=True)
            for index, inode in enumerate((42, 43, 44, 42)):
                (fd / str(index)).symlink_to(f"socket:[{inode}]")
            net = fd.parent / "net"
            net.mkdir()
            (net / "tcp").write_text(
                "header\n"
                "0: local remote 01 0 0 0 0 0 42\n"
                "1: local remote 0A 0 0 0 0 0 43\n"
                "2: local remote 01 0 0 0 0 0 99\n"
            )
            (net / "tcp6").write_text("header\n0: local remote 01 0 0 0 0 0 44\n")
            with patch.object(failsafe, "PROC", proc):
                self.assertEqual(failsafe.established_tcp_count(101), 2)
                self.assertEqual(failsafe.established_tcp_count(102), 0)
