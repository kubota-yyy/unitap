"""A lease whose process was killed ends with it instead of holding the Editor until its TTL (2026-12-24)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from unitap_pkg import lease, remote  # noqa: E402


class LeaseHolderTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.project = Path(folder.name)
        for name in ("Assets", "ProjectSettings", "Library"):
            (self.project / name).mkdir()
        self.process = subprocess.Popen(["sleep", "60"])
        self.addCleanup(self.stop)

    def stop(self):
        self.process.kill()
        self.process.wait()

    def held(self, pid=None):
        with patch.dict(os.environ, {lease.SESSION_PID_ENV: str(pid or self.process.pid)}):
            return lease.acquire_lease(self.project, "nek-check-1", note="admin/check.py unit")

    def test_a_running_holder_keeps_its_lease_and_is_named(self):
        self.held()
        with self.assertRaises(lease.EditorLeasedError) as caught:
            lease.acquire_lease(self.project, "other")
        self.assertIn("nek-check-1 (admin/check.py unit)", caught.exception.message)

    def test_a_killed_holder_frees_the_editor(self):
        self.held()
        self.stop()
        self.assertEqual(lease.acquire_lease(self.project, "other")["owner"], "other")

    def test_a_reused_pid_is_not_the_holder(self):
        held = self.held()
        host, pid, _ = held["process"].split("|")
        self.assertTrue(lease.holder_is_gone({**held, "process": f"{host}|{pid}|Mon Jan 1 00:00:00 2024"}))

    def test_a_lease_without_a_process_or_from_another_mac_is_kept(self):
        self.assertFalse(lease.holder_is_gone({"owner": "a"}))
        self.assertFalse(lease.holder_is_gone({"owner": "a", "process": "elsewhere|1|x"}))
        with patch.object(lease, "_process_start", return_value=None):
            self.assertFalse(lease.holder_is_gone({"owner": "a", "process": f"{lease._host_name()}|1|x"}))

    def test_a_pool_mac_is_told_which_session_is_gone(self):
        held = self.held()
        refused = json.dumps({"ok": False, "error": {"code": "editor_leased", "details": {"holder": held}}})
        self.assertIsNone(remote._gone_holder(refused))
        self.stop()
        self.assertEqual(remote._gone_holder(refused), "nek-check-1")
        self.assertIsNone(remote._gone_holder("not json"))
        foreign = {**held, "process": "cypher2|1|x"}
        with patch.dict(os.environ, {lease.GONE_SESSION_ENV: "nek-check-1"}):
            self.assertTrue(lease.holder_is_gone(foreign))
        with patch.dict(os.environ, {lease.GONE_SESSION_ENV: "someone-else"}):
            self.assertFalse(lease.holder_is_gone(foreign))


if __name__ == "__main__":
    unittest.main()
