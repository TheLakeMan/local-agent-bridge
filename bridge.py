"""Foreground worker for a local, single-task file queue."""

import argparse
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Protocol


MAX_PAYLOAD_BYTES = 4096
MAX_PACKET_BYTES = 32768
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
PATH_TEXT = re.compile(r"[/\\]|\b[A-Za-z]:|(?<!\.)\.\.(?!\.)")


class TaskError(ValueError):
    pass


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True) + "\n").encode()


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(data)
            temp.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def check_id(task_id):
    if not TASK_ID.fullmatch(task_id):
        raise TaskError("Task ID must be 1–64 ASCII letters, digits, underscores or hyphens and start with a letter or digit.")


class Transport(Protocol):
    def claim(self, task_id: str | None = None) -> AbstractContextManager[str | None]: ...
    def read_task(self, task_id: str) -> dict: ...
    def set_status(self, task_id: str, state: str, **details) -> None: ...
    def finish(self, task_id: str, *, output: bytes | None = None,
               error: str | None = None, artifact_name: str = "echo.txt",
               after_persist=None) -> None: ...


class FileQueue:
    def __init__(self, root):
        self.root = root.resolve()
        self.queue = self.root / "queue"
        self.inbox = self.queue / "inbox"
        self.claimed = self.queue / "claimed"
        self.done = self.queue / "done"
        self.status = self.root / "status"
        self.acks = self.root / "acks"
        self.artifacts = self.root / "artifacts"
        self.audit = self.root / "audit.log"
        for directory in (self.queue, self.inbox, self.claimed, self.done,
                          self.status, self.acks, self.artifacts):
            if directory.is_symlink():
                raise TaskError("Queue directories must be local directories, without symlinks.")
            directory.mkdir(exist_ok=True)

    @contextmanager
    def lock(self):
        fd = os.open(self.queue / "worker.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "rb") as lockfile:
            fcntl.flock(lockfile, fcntl.LOCK_EX)
            yield

    def get_status(self, task_id):
        check_id(task_id)
        path = self.status / f"{task_id}.json"
        try:
            return json.loads(path.read_bytes())
        except FileNotFoundError:
            raise TaskError("Unknown task ID.") from None

    def set_status(self, task_id, state, **details):
        path = self.status / f"{task_id}.json"
        record = self.get_status(task_id) if path.exists() else {"task_id": task_id, "timestamps": {}}
        now = timestamp()
        record["timestamps"][state] = now
        record.update(details, status=state, updated_at=now, heartbeat=now)
        atomic_write(path, json_bytes(record))
        fd = os.open(self.audit, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "ab") as audit:
            audit.write(json_bytes({"task_id": task_id, "status": state, "at": now}))

    def submit(self, task_id, sender, command, payload):
        check_id(task_id)
        packet = json_bytes({
            "task_id": task_id, "created_at": timestamp(), "from": sender,
            "command": command, "payload": payload,
            "limits": {"max_payload_bytes": MAX_PAYLOAD_BYTES},
        })
        if len(packet) > MAX_PACKET_BYTES:
            raise TaskError("Task packet is too large.")
        name = f"{task_id}.json"
        with self.lock():
            for directory in (self.inbox, self.claimed, self.done, self.status):
                if os.path.lexists(directory / name):
                    raise TaskError("Task ID already exists.")
            atomic_write(self.inbox / name, packet)
            self.set_status(task_id, "queued")

    @contextmanager
    def claim(self, task_id=None):
        if task_id is not None:
            check_id(task_id)
        with self.lock():
            if task_id is None:
                paths = sorted(self.inbox.glob("*.json"))
            else:
                path = self.inbox / f"{task_id}.json"
                paths = (path,) if os.path.lexists(path) else ()
            for path in paths:
                task_id = path.stem
                if not TASK_ID.fullmatch(task_id):
                    continue
                if any(os.path.lexists(directory / path.name) for directory in (self.claimed, self.done)):
                    continue
                if os.path.lexists(self.status / path.name):
                    if self.get_status(task_id)["status"] != "queued":
                        continue
                else:
                    self.set_status(task_id, "queued")
                os.rename(path, self.claimed / path.name)
                self.set_status(task_id, "claimed")
                yield task_id
                return
            yield None

    def read_task(self, task_id):
        path = self.claimed / f"{task_id}.json"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as packet:
                info = os.fstat(packet.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise TaskError("Task packet must be a regular file with one link.")
                data = packet.read(MAX_PACKET_BYTES + 1)
        except OSError:
            raise TaskError("Could not open task packet as a local file.") from None
        if len(data) > MAX_PACKET_BYTES:
            raise TaskError("Task packet is too large.")
        try:
            task = json.loads(data.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            raise TaskError("Task packet must be valid UTF-8 JSON.") from None
        if not isinstance(task, dict) or task.get("task_id") != task_id:
            raise TaskError("Task packet ID must match its filename.")
        for field in ("from", "created_at"):
            if not isinstance(task.get(field), str) or not task[field].strip():
                raise TaskError(f"Task packet requires a nonempty {field} field.")
        return task

    def finish(self, task_id, *, output=None, error=None, artifact_name="echo.txt",
               after_persist=None):
        def write_artifact(data):
            atomic_write(directory / artifact_name, data)
            atomic_write(directory / "manifest.json", json_bytes({
                "task_id": task_id, "files": {
                    artifact_name: {"sha256": hashlib.sha256(data).hexdigest()},
                },
            }))

        ack = f"acks/{task_id}.md"
        if error is None:
            directory = self.artifacts / task_id
            directory.mkdir()
            manifest = f"artifacts/{task_id}/manifest.json"
            write_artifact(output)
            state = "done"
            details = {"artifact": f"artifacts/{task_id}/{artifact_name}", "manifest": manifest}
            steps = f"1. Read `{details['artifact']}`.\n2. Verify its SHA-256 with `{manifest}`.\n"
        else:
            state = "failed"
            details = {"error": error}
            steps = f"{error}\n\n1. Correct the task packet.\n2. Submit it with a new task ID.\n"
        atomic_write(self.root / ack, f"# Task {task_id}\n\nStatus: **{state}**\n\n{steps}".encode())
        name = f"{task_id}.json"
        os.rename(self.claimed / name, self.done / name)
        self.set_status(task_id, state, ack=ack, **details)
        if error is None and after_persist is not None:
            revised = after_persist()
            if revised is not None:
                write_artifact(revised)


def echo(task):
    payload = task.get("payload")
    if not isinstance(payload, str):
        raise TaskError("Echo payload must be a text string.")
    if PATH_TEXT.search(payload):
        raise TaskError("Echo payload must be plain text without path syntax.")
    limits = task.get("limits", {})
    if not isinstance(limits, dict) or limits.keys() - {"max_payload_bytes"}:
        raise TaskError("Only the max_payload_bytes limit is supported.")
    limit = limits.get("max_payload_bytes", MAX_PAYLOAD_BYTES)
    if type(limit) is not int or not 0 <= limit <= MAX_PAYLOAD_BYTES:
        raise TaskError(f"Payload limit must be an integer from 0 to {MAX_PAYLOAD_BYTES}.")
    try:
        output = payload.encode("utf-8")
    except UnicodeError:
        raise TaskError("Echo payload must be valid UTF-8 text.") from None
    if len(output) > limit:
        raise TaskError("Echo payload is too large.")
    return output


COMMANDS = {"echo": echo}


def run_once(transport: Transport, *, task_id=None, diagnostic=None, after_persist=None):
    claim = transport.claim() if task_id is None else transport.claim(task_id)
    with claim as task_id:
        if task_id is None:
            return None
        transport.set_status(task_id, "running")
        try:
            task = transport.read_task(task_id)
            command = task.get("command")
            if not isinstance(command, str):
                raise TaskError("Command is not on the allowlist.")
            if command in COMMANDS:
                output = COMMANDS[command](task)
            elif diagnostic is not None and task.get("payload") is None:
                output = diagnostic(command)
            else:
                raise TaskError("Command is not on the allowlist.")
        except TaskError as error:
            transport.finish(task_id, error=str(error))
            return task_id, "failed"
        if command in COMMANDS:
            transport.finish(task_id, output=output)
        elif after_persist is None:
            transport.finish(task_id, output=output, artifact_name="reply.json")
        else:
            transport.finish(task_id, output=output, artifact_name="reply.json",
                             after_persist=after_persist)
        return task_id, "done"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="action", required=True)
    submit = subcommands.add_parser("submit")
    submit.add_argument("task_id")
    submit.add_argument("command")
    submit.add_argument("payload")
    submit.add_argument("--from", dest="sender", default="local")
    subcommands.add_parser("run-once")
    subcommands.add_parser("status").add_argument("task_id")
    args = parser.parse_args()

    try:
        queue = FileQueue(Path(__file__).resolve().parent)
        if args.action == "submit":
            queue.submit(args.task_id, args.sender, args.command, args.payload)
            print(f"{args.task_id}: queued")
        elif args.action == "status":
            print(json.dumps(queue.get_status(args.task_id), indent=2, sort_keys=True))
        else:
            result = run_once(queue)
            if result is None:
                print("No queued task.")
            else:
                task_id, state = result
                print(f"{task_id}: {state}")
                return int(state == "failed")
    except (TaskError, OSError) as error:
        parser.exit(1, f"bridge: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
