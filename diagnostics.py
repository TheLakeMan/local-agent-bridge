"""Fixed, read-only diagnostic commands for the HTTP worker."""

import os
from pathlib import Path
import re
from select import select
import shutil
import subprocess
from threading import Thread
from time import monotonic

import failsafe


HOME = Path.home()
BRIDGE = Path(__file__).resolve().parent
ENV = {
    "PATH": f"/usr/bin:/usr/local/bin:{HOME / '.local/bin'}",
    "HOME": str(HOME),
    "LC_ALL": "C",
}
TIMEOUT = 10
MAX_STDOUT = 16 * 1024
SYSTEMCTL = ("systemctl", "--user", "--no-ask-password")
SYSTEMCTL_ENV = {**ENV, "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}
SERVICE = "agent-bridge.service"
TOOLS = ("codex", "claude")
FUNNEL_HOST = re.compile(
    r"https://((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net)"
    r"(?=:\d+(?:[/\s]|$)|[/\s]|$)", re.IGNORECASE,
)
SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [^\r\n]*?-----.*?(?:-----END [^\r\n]*?-----|\Z)",
               re.DOTALL | re.IGNORECASE),
    re.compile(r"\bbearer[ \t]+[A-Za-z0-9._~+/=-]+", re.IGNORECASE),
    re.compile(
        r"""\b[\w.-]*(?:key|token|password|secret)["']?[ \t]*[:=][ \t]*"""
        r"""(?:"[^"\r\n]*(?:"|$)|'[^'\r\n]*(?:'|$)|[^\s,;]+)""",
        re.IGNORECASE | re.MULTILINE,
    ),
    re.compile(r"[A-Za-z0-9_+/-]{24,}={0,2}|[A-Za-z0-9_+/-]{16,}={1,2}"),
)


class CommandFailed(Exception):
    pass


def sanitize(value, token):
    for pattern in SECRET_PATTERNS:
        value = pattern.sub("[redacted]", value)
    if token:
        value = value.replace(token, "[redacted]")
    return value


def collect_stdout(fd, output, deadline):
    # Read concurrently with run(), closing the pipe if the child exceeds the
    # cap. The deadline also bounds the wait for inherited writer descriptors.
    with os.fdopen(fd, "rb", buffering=0) as stream:
        while len(output) <= MAX_STDOUT:
            ready, _, _ = select([stream], [], [], max(0, deadline - monotonic()))
            if not ready:
                return
            chunk = stream.read(MAX_STDOUT + 1 - len(output))
            if not chunk:
                return
            output.extend(chunk)


class Invocation:
    def __init__(self, server):
        self.server = server
        self.token = server.token.decode("ascii")
        self.deadline = monotonic() + TIMEOUT
        self.path = ENV["PATH"]
        self.defer = None

    def sanitize(self, value):
        return sanitize(value, self.token)

    def run(self, argv, *, states=(), returncodes=(0,)):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(argv, TIMEOUT)

        read_fd, write_fd = os.pipe()
        output = bytearray()
        reader = Thread(target=collect_stdout, args=(read_fd, output, self.deadline))
        reader.start()
        try:
            result = self.server.runner(
                list(argv), shell=False, stdin=subprocess.DEVNULL, stdout=write_fd,
                stderr=subprocess.DEVNULL, timeout=remaining,
                env=SYSTEMCTL_ENV if argv[0] in ("systemctl", "systemd-run") else ENV, cwd=BRIDGE,
            )
        finally:
            os.close(write_fd)
            reader.join()

        if len(output) > MAX_STDOUT:
            raise CommandFailed
        if monotonic() >= self.deadline:
            raise subprocess.TimeoutExpired(argv, TIMEOUT)
        stdout = output.decode("utf-8", errors="replace")
        if states:
            state = stdout.strip()
            if result.returncode < 0 or state not in states:
                raise CommandFailed
            return state
        if result.returncode not in returncodes:
            raise CommandFailed
        return stdout

    def git(self, repo, *args):
        return self.run((
            "git", "--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false",
            "-C", str(repo), *args,
        ))

    def commit(self, repo):
        sha = self.git(repo, "rev-parse", "--short", "HEAD").strip()
        if not re.fullmatch(r"[a-f0-9]{4,64}", sha):
            raise CommandFailed
        return sanitize(sha, self.token)

    def bridge_status(self):
        commit = self.commit(BRIDGE)
        queue = self.server.queue
        counts = {}
        for name in ("inbox", "claimed", "done", "status"):
            with os.scandir(getattr(queue, name)) as entries:
                counts[name] = sum(entry.name.endswith(".json") and
                                   entry.is_file(follow_symlinks=False) for entry in entries)
        try:
            funnel = sanitize(self.run(("tailscale", "funnel", "status")), self.token)
        except (CommandFailed, OSError, subprocess.TimeoutExpired):
            funnel = ""
        match = FUNNEL_HOST.search(funnel)
        hostname = match[1].lower() if match else None
        if hostname and self.token in hostname:
            hostname = None
        return {
            "commit": commit,
            "uptime_seconds": int(monotonic() - self.server.started_at),
            "queue": counts,
            "tls_on": self.server.tls_on,
            "funnel_hostname": hostname,
        }

    def git_status(self, repo):
        branch = self.git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
        commit = self.commit(repo)
        subject = self.git(repo, "log", "-1", "--no-show-signature", "--format=%s", "HEAD", "--")
        porcelain = self.git(repo, "status", "--porcelain=v1", "-z",
                             "--untracked-files=all", "--ignore-submodules=dirty")
        records = iter(porcelain.split("\0")[:-1])
        counts = dict.fromkeys(("modified", "untracked", "staged", "total"), 0)
        for record in records:
            index, worktree = record[:2]
            counts["total"] += 1
            if index == worktree == "?":
                counts["untracked"] += 1
            else:
                counts["staged"] += index != " "
                counts["modified"] += worktree != " "
                if "R" in (index, worktree) or "C" in (index, worktree):
                    next(records)
        return {
            "branch": sanitize(branch, self.token), "commit": commit,
            "subject": sanitize(subject, self.token).strip(), "counts": counts,
        }

    def bridge_git(self):
        return self.git_status(BRIDGE)

    def secondary_repo_git(self):
        repo = Path(os.environ.get("AGENT_BRIDGE_SECONDARY_REPO", ""))
        if not repo.is_absolute():
            raise CommandFailed
        return self.git_status(repo)

    def agents_available(self):
        names = process_names()
        result = {"note": "Process names only. Invocation modes cannot be inferred."}
        for tool in TOOLS:
            found = shutil.which(tool, path=ENV["PATH"]) is not None
            version = sanitize(self.run((tool, "--version")), self.token).strip() if found else None
            result[tool] = {"found": found, "version": version}
            result[f"{tool}_process_running"] = tool in names
        return result

    def system_summary(self):
        rows = {label: values.split() for line in self.run(("free", "-m")).splitlines()
                for label, separator, values in (line.partition(":"),) if separator}
        fields = ("total", "used", "free")
        return {
            "memory_mib": dict(zip((*fields, "shared", "buff_cache", "available"),
                                   map(int, rows["Mem"]), strict=True)),
            "swap_mib": dict(zip(fields, map(int, rows["Swap"]), strict=True)),
            "disk_bytes": {
                name: dict(zip(fields, shutil.disk_usage(path), strict=True))
                for name, path in (("root", "/"), ("home", HOME))
            },
            "load_average": os.getloadavg(),
        }

    def bridge_service(self):
        active = self.run((*SYSTEMCTL, "is-active", SERVICE), states=(
            "active", "reloading", "inactive", "failed", "activating", "deactivating",
            "maintenance", "refreshing",
        ))
        enabled = self.run((*SYSTEMCTL, "is-enabled", SERVICE), states=(
            "enabled", "enabled-runtime", "linked", "linked-runtime", "alias", "masked",
            "masked-runtime", "static", "disabled", "indirect", "generated", "transient",
            "bad", "not-found",
        ))
        memory = self.run((*SYSTEMCTL, "show", SERVICE, "-p", "MemoryCurrent", "--value")).strip()
        return {
            "active_state": active, "enabled_state": enabled,
            "memory_current_bytes": None if memory == "[not set]" else int(memory),
        }


def process_names():
    names = set()
    for comm in Path("/proc").glob("[0-9]*/comm"):
        try:
            names.add(comm.read_bytes().rstrip(b"\n").decode("utf-8", errors="replace"))
        except OSError:
            continue  # Processes can exit or be inaccessible during the scan.
    return names


COMMANDS = {
    "bridge_status": Invocation.bridge_status,
    "bridge_git": Invocation.bridge_git,
    "secondary_repo_git": Invocation.secondary_repo_git,
    "agents_available": Invocation.agents_available,
    "system_summary": Invocation.system_summary,
    "bridge_service": Invocation.bridge_service,
    **failsafe.COMMANDS,
}


def command_error(name, operation):
    try:
        return operation()
    except subprocess.TimeoutExpired:
        error = "timeout"
    except (CommandFailed, OSError, ValueError, KeyError, StopIteration):
        error = "command_failed"
    result = {"ok": False, "error": error}
    if name in failsafe.COMMANDS:
        result["result"] = "failed"
    return result


def run_command(name, server, *, after_persist=None):
    invocation = Invocation(server)
    if after_persist is not None:
        def defer(argv):
            def schedule():
                invocation.run(argv)

            after_persist(lambda: command_error(name, schedule))

        invocation.defer = defer
    return command_error(name, lambda: COMMANDS[name](invocation))
