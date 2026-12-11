from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import tempfile
from threading import Barrier
import unittest

from bridge import FileQueue, TaskError, run_once


class BridgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.queue = FileQueue(self.root)

    def submit(self, command="echo", payload="Hello from the bridge.", task_id="task-1"):
        self.queue.submit(task_id, "test", command, payload)

    def audit_states(self):
        return [json.loads(line)["status"] for line in self.queue.audit.read_text().splitlines()]

    def test_submit_and_duplicate_id(self):
        self.submit()
        packet = json.loads((self.queue.inbox / "task-1.json").read_text())
        self.assertEqual(packet["task_id"], "task-1")
        self.assertEqual(packet["from"], "test")
        self.assertEqual(packet["command"], "echo")
        self.assertEqual(packet["payload"], "Hello from the bridge.")
        self.assertIn("created_at", packet)
        status = self.queue.get_status("task-1")
        self.assertEqual(status["status"], "queued")
        self.assertEqual(status["heartbeat"], status["timestamps"]["queued"])
        with self.assertRaisesRegex(TaskError, "already exists"):
            self.submit()
        self.assertEqual(self.audit_states(), ["queued"])

    def test_claim_moves_packet_and_interrupted_claim_stays_claimed(self):
        self.submit()
        with self.queue.claim() as task_id:
            self.assertEqual(task_id, "task-1")
            self.assertFalse((self.queue.inbox / "task-1.json").exists())
            self.assertTrue((self.queue.claimed / "task-1.json").is_file())
            self.assertEqual(self.queue.get_status(task_id)["status"], "claimed")
        self.assertIsNone(run_once(self.queue))
        self.assertEqual(self.audit_states(), ["queued", "claimed"])

    def test_two_claimers_race(self):
        self.submit()
        gate = Barrier(2)

        def race():
            queue = FileQueue(self.root)
            gate.wait(timeout=5)
            return run_once(queue)

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: race(), range(2)))
        self.assertCountEqual(results, [("task-1", "done"), None])
        self.assertEqual(self.audit_states(), ["queued", "claimed", "running", "done"])

    def test_success_ack_and_artifact_hash(self):
        self.submit()
        self.submit(task_id="task-2")
        self.assertEqual(run_once(self.queue), ("task-1", "done"))
        self.assertEqual(self.queue.get_status("task-2")["status"], "queued")
        status = self.queue.get_status("task-1")
        self.assertEqual(status["status"], "done")
        self.assertEqual(status["heartbeat"], status["timestamps"]["done"])
        self.assertTrue((self.queue.done / "task-1.json").is_file())
        self.assertFalse((self.queue.claimed / "task-1.json").exists())
        artifact = (self.root / status["artifact"]).read_bytes()
        self.assertEqual(artifact, b"Hello from the bridge.")
        manifest = json.loads((self.root / status["manifest"]).read_bytes())
        self.assertEqual(manifest["files"]["echo.txt"]["sha256"], hashlib.sha256(artifact).hexdigest())
        ack = (self.root / status["ack"]).read_text()
        self.assertIn("Status: **done**", ack)
        self.assertIn("1. Read", ack)
        self.assertIn("2. Verify", ack)

    def test_rejected_command(self):
        self.submit(command="shell")
        self.assertEqual(run_once(self.queue), ("task-1", "failed"))
        status = self.queue.get_status("task-1")
        self.assertIn("allowlist", status["error"])
        self.assertIn("Status: **failed**", (self.root / status["ack"]).read_text())
        self.assertFalse((self.queue.artifacts / "task-1").exists())
        self.assertTrue((self.queue.done / "task-1.json").is_file())

    def test_path_traversal(self):
        with self.assertRaises(TaskError):
            self.submit(task_id="../outside")
        with self.assertRaises(TaskError):
            self.queue.get_status("../outside")
        for index, payload in enumerate(("../outside", "/outside", "..", r"..\outside", r"C:outside")):
            with self.subTest(payload=payload):
                task_id = f"path-{index}"
                self.submit(task_id=task_id, payload=payload)
                self.assertEqual(run_once(self.queue), (task_id, "failed"))
                self.assertIn("without path syntax", self.queue.get_status(task_id)["error"])
                self.assertFalse((self.queue.artifacts / task_id).exists())

    def test_directly_staged_invalid_packet_fails(self):
        (self.queue.inbox / "task-1.json").write_text('{"task_id":')
        self.assertEqual(run_once(self.queue), ("task-1", "failed"))
        self.assertIn("valid UTF-8 JSON", self.queue.get_status("task-1")["error"])
        self.assertEqual(self.audit_states(), ["queued", "claimed", "running", "failed"])

    def test_symlink_packet_is_rejected(self):
        target = self.root / "fixture"
        target.write_text('{"task_id":"task-1"}')
        (self.queue.inbox / "task-1.json").symlink_to(target)
        self.assertEqual(run_once(self.queue), ("task-1", "failed"))
        self.assertIn("Could not open", self.queue.get_status("task-1")["error"])


if __name__ == "__main__":
    unittest.main()
