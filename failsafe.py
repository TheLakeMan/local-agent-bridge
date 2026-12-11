"""Fixed agent lifecycle commands for the HTTP worker."""

from functools import partial
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
from time import monotonic, sleep, time as clock

from bridge import atomic_write, json_bytes


PROC = Path("/proc")
GROKBOT_EXECUTABLE = Path(os.getenv("AGENT_BRIDGE_GROKBOT_EXECUTABLE", ""))
DESKTOP_STATUS = Path(os.getenv("AGENT_BRIDGE_GROKBOT_STATUS_FILE", ""))
COOLDOWN = 300
START_WAIT = 2.0
STOP_GRACE = 5.0
POLL_INTERVAL = 0.25
RESTART_DELAY = 2
SYSTEMD_RUN = ("systemd-run", "--user")
UNITS = {"grokbot": "bridge-failsafe-grokbot", "codex": "bridge-failsafe-codex"}
TARGETS = (*UNITS, "claude", "bridge")
GROK_WARNING = ("Grok Bot is stopping. Local computer actions via Grok Bot "
                "are unavailable until grokbot_start is run.")
VERSION = re.compile(r"v?[0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9.-]+)?")


def proc_stat(pid):
    # Linux stat's parenthesized comm can itself contain spaces and parentheses.
    fields = (PROC / str(pid) / "stat").read_bytes().rsplit(b")", 1)[1].split()
    return fields[0], int(fields[19])


def scan_processes():
    processes = {}
    uid = os.getuid()
    for path in PROC.iterdir():
        if not path.name.isascii() or not path.name.isdecimal():
            continue
        pid = int(path.name)
        try:
            if path.stat().st_uid != uid:
                continue
            state, started = proc_stat(pid)
            if state in (b"Z", b"X"):
                continue
            name = (path / "comm").read_bytes().rstrip(b"\n").decode("ascii", errors="replace")
            argv = tuple((path / "cmdline").read_bytes().removesuffix(b"\0").split(b"\0"))
            if proc_stat(pid)[1] != started:
                continue
        except (FileNotFoundError, ProcessLookupError):
            continue
        kind = process_kind(name, argv)
        if kind:
            processes[pid] = kind, started
    return processes


def process_kind(name, argv):
    basename = argv[0].rsplit(b"/", 1)[-1]
    if basename == b"codex" and argv[1:2] == (b"exec",):
        return "codex_work"
    if basename == b"claude" and {b"-p", b"--print"}.intersection(argv[1:]):
        return "claude_work"
    if (GROKBOT_EXECUTABLE.is_absolute() and name == GROKBOT_EXECUTABLE.name[:15]
            and basename == os.fsencode(GROKBOT_EXECUTABLE.name)
            and not any(arg.startswith(b"--type=") for arg in argv[1:])):
        return "grokbot"
    if name == "codex" and basename == b"codex" and argv[1:2] == (b"app-server",):
        if argv[2:4] == (b"daemon", b"pid-update-loop"):
            return "codex_monitor"
        if any(arg == b"--listen" or arg.startswith(b"--listen=") for arg in argv[2:]):
            return "codex"
    if name == "claude" and argv[0] and not {b"-p", b"--print"}.intersection(argv[1:]):
        return "claude"
    return None


def work_active(processes):
    return any(kind in ("codex_work", "claude_work") for kind, _ in processes.values())


def matching(processes, target, *, stopping=False):
    if stopping and target == "codex":
        # Terminate the monitor first so it cannot relaunch the backend.
        monitors = matching(processes, "codex_monitor")
        return {**monitors, **matching(processes, target)}
    return {pid: entry for pid, entry in processes.items() if entry[0] == target}


def unit_contains(pid, unit):
    try:
        return any(row.rsplit(b"/", 1)[-1] == os.fsencode(unit)
                   for row in (PROC / str(pid) / "cgroup").read_bytes().splitlines())
    except (FileNotFoundError, ProcessLookupError):
        return False


def unit_invocation(invocation, unit):
    value = invocation.run(("systemctl", "--user", "--no-ask-password", "show",
                            "-p", "InvocationID", "--value", unit),
                           returncodes=(0, 1)).strip()
    if re.fullmatch(r"[a-f0-9]{32}", value) and value != "0" * 32:
        return value
    return None


def desktop_status():
    if not DESKTOP_STATUS.is_absolute():
        return {}
    try:
        fd = os.open(DESKTOP_STATUS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            data = source.read(8193)
        if len(data) > 8192:
            return {}
        value = json.loads(data)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def established_tcp_count(pid):
    sockets = set()
    try:
        for fd in (PROC / str(pid) / "fd").iterdir():
            try:
                link = os.readlink(fd)
            except OSError:
                continue
            if link.startswith("socket:[") and link.endswith("]"):
                sockets.add(link[8:-1])
    except OSError:
        return 0
    count = 0
    for protocol in ("tcp", "tcp6"):
        try:
            with (PROC / str(pid) / "net" / protocol).open(encoding="ascii") as table:
                next(table, None)
                for line in table:
                    fields = line.split()
                    count += len(fields) > 9 and fields[3] == "01" and fields[9] in sockets
        except OSError:
            continue
    return count


def safe_version(invocation, value, *, claude=False):
    if not isinstance(value, str):
        return None
    value = invocation.sanitize(value.strip())
    if claude:
        version = value.removesuffix(" (Claude Code)")
    else:
        version = value
    return value if VERSION.fullmatch(version) else None


def grokbot_status(invocation):
    pids = matching(scan_processes(), "grokbot")
    info = desktop_status()
    recorded_pid = info.get("pid")
    metadata_live = type(recorded_pid) is int and recorded_pid in pids
    pid = recorded_pid if metadata_live else min(pids, default=None)
    since = info.get("startedAtMs")
    signed_in = info.get("signedIn")
    return {
        "result": "ok", "running": pid is not None, "pid": pid,
        "appVersion": safe_version(invocation, info.get("appVersion")),
        "signedIn": signed_in if metadata_live and type(signed_in) is bool else None,
        "uptime_seconds": max(0, int(clock() - since / 1000))
        if metadata_live and type(since) is int and 0 < since < 10**15 else None,
        "established_tcp_count": established_tcp_count(pid) if pid is not None else 0,
    }


def codex_status(invocation):
    pids = matching(scan_processes(), "codex")
    info = {}
    if shutil.which("codex", path=invocation.path):
        info = json.loads(invocation.run(
            ("codex", "app-server", "daemon", "version"), returncodes=(0, 1)
        ))
        if not isinstance(info, dict):
            raise ValueError
    reported = info.get("backendPid", info.get("pid"))
    pid = reported if type(reported) is int and reported in pids else min(pids, default=None)
    return {
        "result": "ok", "running": pid is not None, "pid": pid,
        **{key: safe_version(invocation, info.get(key)) for key in
           ("managedCodexVersion", "cliVersion", "appServerVersion")},
    }


def claude_cli(invocation):
    found = shutil.which("claude", path=invocation.path) is not None
    if not found:
        return False, None, False
    version = safe_version(invocation, invocation.run(("claude", "--version")), claude=True)
    auth = json.loads(invocation.run(("claude", "auth", "status"), returncodes=(0, 1)))
    if not isinstance(auth, dict) or type(auth.get("loggedIn")) is not bool:
        raise ValueError
    return found, version, auth["loggedIn"]


def claude_status(invocation):
    processes = scan_processes()
    found, version, logged_in = claude_cli(invocation)
    return {
        "result": "ok", "running": bool(matching(processes, "claude")),
        "found": found, "version": version, "logged_in": logged_in,
        "work_run_active": any(kind == "claude_work" for kind, _ in processes.values()),
    }


def reserve_action(invocation, target, *, starting=False):
    # run_once holds the file queue lock throughout the command and reply write.
    path = invocation.server.queue.queue / "failsafe-cooldown.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            state = json.loads(source.read(8193))
    except FileNotFoundError:
        state = {}
    if not isinstance(state, dict) or state.keys() - set(TARGETS):
        raise ValueError
    for record in state.values():
        if (not isinstance(record, dict) or record.keys() != {"at", "invocation_id"}
                or type(record["at"]) not in (int, float) or not 0 <= record["at"] < 10**15):
            raise ValueError
        unit_id = record["invocation_id"]
        if unit_id is not None and (not isinstance(unit_id, str)
                                    or not re.fullmatch(r"[a-f0-9]{32}", unit_id)):
            raise ValueError
    record = state.get(target)
    now = clock()
    if record is not None:
        remaining = math.ceil(COOLDOWN - (now - record["at"]))
        if remaining > 0:
            return {"result": "cooldown", "retry_after_seconds": remaining}, None, None
    state[target] = {
        "at": now, "invocation_id": record["invocation_id"] if record and not starting else None,
    }
    atomic_write(path, json_bytes(state))
    return None, state, path


def wait_for(invocation, check, seconds, *, present):
    end = min(monotonic() + seconds, invocation.deadline - POLL_INTERVAL)
    for _ in range(math.ceil(seconds / POLL_INTERVAL)):
        value = check()
        if bool(value) == present or monotonic() >= end:
            return value
        sleep(min(POLL_INTERVAL, max(0, end - monotonic())))
    return check()


def start(invocation, target):
    if target == "grokbot" and not GROKBOT_EXECUTABLE.is_absolute():
        raise ValueError
    if target != "claude" and matching(scan_processes(), target):
        return {"result": "already_running", "running": True}
    cooldown, state, path = reserve_action(invocation, target, starting=True)
    if cooldown:
        return cooldown
    if target == "claude":
        found, _, logged_in = claude_cli(invocation)
        return {"result": "ok" if found and logged_in else "failed",
                "found": found, "logged_in": logged_in}

    unit = UNITS[target]
    prefix = (*SYSTEMD_RUN, f"--unit={unit}", "--collect")
    if target == "grokbot":
        argv = (*prefix, "--description=Bridge failsafe Grok Bot", str(GROKBOT_EXECUTABLE))
    else:
        codex = shutil.which("codex", path=invocation.path)
        if not codex:
            raise FileNotFoundError
        argv = (*prefix, "--property=KillMode=process", codex, "app-server", "daemon", "start")
    invocation.run(argv)
    state[target]["invocation_id"] = unit_invocation(invocation, unit + ".service")
    atomic_write(path, json_bytes(state))
    running = wait_for(invocation, lambda: matching(scan_processes(), target),
                       START_WAIT, present=True)
    return {"result": "started", "unit": unit, "running": bool(running)}


def stop(invocation, target):
    processes = scan_processes()
    if work_active(processes):
        return {"result": "work_in_progress"}
    targets = matching(processes, target, stopping=True)
    if not targets:
        return {"result": "not_running"}
    if target == "grokbot":
        desktop_pid = desktop_status().get("pid")
        pid = desktop_pid if type(desktop_pid) is int and desktop_pid in targets else min(targets)
        targets = {pid: targets[pid]}

    # Check again before reserving the action and before signaling each process.
    state = None
    for pid, identity in targets.items():
        current = scan_processes()
        if work_active(current):
            if state is not None:
                return stop_result(target, "failed", error="command_failed")
            return {"result": "work_in_progress"}
        if current.get(pid) == identity:
            if state is None:
                cooldown, state, _ = reserve_action(invocation, target)
                if cooldown:
                    return cooldown
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except PermissionError:
                return stop_result(target, "failed", error="command_failed")
    if state is None:
        return {"result": "not_running"}

    def survivors():
        current = scan_processes()
        return [pid for pid in targets if current.get(pid) == targets[pid]]

    remaining = wait_for(invocation, survivors, STOP_GRACE, present=False)
    launched = state[target]["invocation_id"]
    if remaining and target in UNITS and launched:
        unit = UNITS[target] + ".service"
        if (unit_invocation(invocation, unit) == launched
                and all(unit_contains(pid, unit) for pid in remaining)
                and not work_active(scan_processes())):
            invocation.run(("systemctl", "--user", "--no-ask-password", "kill",
                            "--signal=SIGKILL", unit))
            remaining = wait_for(invocation, survivors, 1.0, present=False)
    if remaining:
        return stop_result(target, "failed", error="command_failed")
    return stop_result(target, "stopped")


def stop_result(target, result, **fields):
    if target == "grokbot":
        fields["warning"] = GROK_WARNING
    if "error" in fields:
        fields["ok"] = False
    return {"result": result, **fields}


def bridge_restart(invocation):
    if invocation.defer is None:
        raise ValueError
    cooldown, _, _ = reserve_action(invocation, "bridge")
    if cooldown:
        return cooldown
    invocation.defer((
        *SYSTEMD_RUN, f"--on-active={RESTART_DELAY}s", "--unit=bridge-failsafe-restart",
        "--collect", "systemctl", "--user", "restart", "agent-bridge.service",
    ))
    return {"result": "scheduled", "delay_seconds": RESTART_DELAY}


COMMANDS = {
    "grokbot_status": grokbot_status,
    "codex_status": codex_status,
    "claude_status": claude_status,
    "bridge_restart": bridge_restart,
    **{f"{target}_start": partial(start, target=target) for target in (*UNITS, "claude")},
    **{f"{target}_stop": partial(stop, target=target) for target in (*UNITS, "claude")},
}
