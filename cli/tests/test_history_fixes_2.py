"""Failures found in the execution history of 2026-12-05..24."""
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from unitap_pkg import cli, clone, commands, editor_slots, execution_history, remote, remote_helper, transport


def quiet(fn, *args, **kwargs):
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        result = fn(*args, **kwargs)
    return result, out.getvalue()


class SlowStartTests(unittest.TestCase):
    """compile_check answered after 5 s (long AssetDatabase.Refresh) and was reported as a failure 72 times."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "Library" / "Unitap").mkdir(parents=True)
        for name, value in (("find_project_root", self.root), ("find_heartbeat", {"pid": 1}), ("check_heartbeat_fresh", True)):
            patcher = patch.object(transport, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(transport.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def save_job(self, status="running", started=None, command="compile_check"):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(started or time.time())) + ".1234567Z"
        (self.root / "Library/Unitap/async-job.json").write_text(json.dumps(
            {"jobId": "job1", "command": command, "status": status, "startedAtUtc": stamp}))

    def start(self, send, status, deadline=60):
        with patch.object(transport, "send_with_retry", side_effect=send) as sent, \
                patch.object(transport, "send_request_to_current_transport", side_effect=status):
            result, _ = quiet(transport._start_async_job, "h", 0, "compile_check", {}, 1000, 5, str(self.root),
                              time.time() + deadline)
        return result, sent.call_count

    def test_follows_the_job_the_editor_started_late(self):
        def busy(*_args, **_kwargs):
            self.save_job()
            raise TimeoutError()
        result, sent = self.start([transport.OutcomeUnknown("outcome_unknown", "slow")], busy)
        self.assertEqual("job1", result["result"]["jobId"])
        self.assertEqual(1, sent)

    def test_asks_again_only_when_the_editor_is_free_and_has_no_job(self):
        self.save_job(status="completed", started=time.time() - 600)  # an older run's job is not ours
        ok = {"ok": True, "result": {"jobId": "job2", "status": "running"}}
        result, sent = self.start([transport.OutcomeUnknown("outcome_unknown", "lost"), ok],
                                  lambda *a, **k: {"ok": True, "result": {}})
        self.assertEqual("job2", result["result"]["jobId"])
        self.assertEqual(2, sent)

    def test_deadline_reports_a_code(self):
        result, _ = self.start([transport.OutcomeUnknown("outcome_unknown", "slow")], TimeoutError(), deadline=-1)
        self.assertEqual("start_timeout", result["error"]["code"])


class FailureReasonTests(unittest.TestCase):
    def test_transport_exit_reaches_json_and_history(self):
        args = SimpleNamespace(command="read_console", json=True, _command_exit_code=None)

        def handler(_args, _port):
            transport._fail(transport.TransportError("reconnect_failed", "gone"), True)
        with patch.object(cli, "command_requires_editor_lock", return_value=False), \
                patch.object(cli, "record_execution_history") as record:
            with self.assertRaises(SystemExit) as raised:
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    cli._dispatch_command(args, handler, 0, None, 0)
        self.assertEqual(1, raised.exception.code)
        self.assertEqual("reconnect_failed", json.loads(out.getvalue())["error"]["code"])
        self.assertEqual("reconnect_failed", record.call_args.kwargs["response"]["error"]["code"])

    def test_early_exit_is_recorded_once_and_not_for_forwarded_commands(self):
        for extra, expected in (({}, 1), ({"_history_recorded": True}, 0), ({"_ran_elsewhere": True}, 0)):
            args = SimpleNamespace(command="stop", project=None, _command_exit_code=None, _command_started_at=0, **extra)
            with patch.object(cli, "record_execution_history") as record:
                cli._record_early_exit(args, 1)
            self.assertEqual(expected, record.call_count)

    def test_placement_summary_keeps_host_and_sync_time(self):
        summary = execution_history.summarize_placement_payload(
            {"ok": True, "where": "eipoc", "syncSeconds": 21.5, "pulled": ["a", "b"], "placement": {"x": 1}})
        self.assertEqual({"where": "eipoc", "syncSeconds": 21.5, "pulledCount": 2}, summary)

    def test_launch_error_is_not_reported_as_a_missing_slot(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(editor_slots, "_slot_directory", return_value=Path(tmp)), \
                patch.object(editor_slots, "editor_slot_snapshot", return_value={"available": True, "reasons": []}):
            with self.assertRaises(BrokenPipeError):
                with editor_slots.editor_slot(Path(tmp)):
                    raise BrokenPipeError()


class WaitPathTests(unittest.TestCase):
    def test_project_relative_marker_is_found_from_another_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp).resolve() / "game"
            project.mkdir()
            before = os.getcwd()
            os.chdir(tmp)
            try:
                self.assertEqual(str(project / ".tmp/qa/x/done.txt"), cli._wait_path(".tmp/qa/x/done.txt", project))
                (Path(tmp) / "here").mkdir()
                self.assertEqual(os.path.abspath("here/done.txt"), cli._wait_path("here/done.txt", project))
            finally:
                os.chdir(before)

    def test_remote_gets_absolute_markers_and_outside_outputs_come_back(self):
        layout = {"anchor": Path("/src/game"), "projectRel": "."}
        args = SimpleNamespace(command="wait_result", done="/src/game/.tmp/done.txt", fail=None, progress=None)
        self.assertEqual((["--done", "/src/game/.tmp/done.txt"], []), remote.explicit_paths(args, layout, "/m/game/m1"))
        args = SimpleNamespace(command="capture", output="/elsewhere/shot.png")
        options, deliveries = remote.explicit_paths(args, layout, "/m/game/m1")
        self.assertTrue(options[1].startswith("/m/game/m1/.tmp/unitap-output/"))
        self.assertEqual([(options[1], Path("/elsewhere/shot.png"))], deliveries)

    def test_wait_ends_when_the_editor_is_gone(self):
        args = SimpleNamespace(done="/none/done", fail=None, progress=None, stall=0, require_playing=False,
                               ignore_errors=True, timeout=600.0, poll_interval=1.0)
        clock = [0.0]
        result = commands.wait_for_result_file(
            args, 0, status_fn=lambda: {}, now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0],
            sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s), editor_gone_fn=lambda: clock[0] >= 5)
        self.assertEqual("editor_exited", result["reason"])
        self.assertLess(result["elapsedSeconds"], 10)

    def test_mirror_watch_ends_when_its_editor_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "game" / "m1"
            root.mkdir(parents=True)
            editor = [{"projectPath": str(root)}]
            with patch.object(remote_helper, "BASE", base), patch.object(remote_helper, "WATCH_EDITOR_SECONDS", 0), \
                    patch.object(remote_helper, "_processes", return_value=["x"]), \
                    patch.object(remote_helper, "unity_editors", side_effect=[editor, [], []]):
                found = remote_helper.watch({"root": str(root), "baseline": {"a.txt": None}, "timeout": 5, "interval": 0.05})
        self.assertTrue(found["editorExited"])


class CloneCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name).resolve() / "game"
        for name in ("Assets", "Packages", "ProjectSettings"):
            (self.project / name).mkdir(parents=True)
            (self.project / name / "a.txt").write_text("a")
        (self.project / ".gitignore").write_text("Library/\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        patcher = patch.object(clone, "list_unity_processes", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.project), *args], check=True, capture_output=True, text=True).stdout

    def test_failed_create_leaves_nothing(self):
        with patch.object(clone, "_checkout_submodules", side_effect=RuntimeError("submodule clone failed")):
            with self.assertRaises(RuntimeError):
                clone.create_clone(self.project, label="x", branch="work/x")
        self.assertFalse(self.project.with_name("game--x").exists())
        self.assertEqual(1, self.git("worktree", "list").count("\n"))
        self.assertEqual("", self.git("branch", "--list", "work/x"))

    def test_killed_create_can_be_removed_by_name(self):
        with patch.object(clone, "_checkout_submodules", side_effect=RuntimeError("x")), \
                patch.object(clone, "_discard_failed_clone"), patch.object(clone.os, "getpid", return_value=99999999):
            with self.assertRaises(RuntimeError):
                clone.create_clone(self.project, label="x")
        target = clone.clone_path_for_name(self.project, "x")
        clone.remove_clone(self.project, target, force=True)
        self.assertFalse(target.exists())

    def test_finished_clone_drops_the_unfinished_marker_and_unregistered_folder_needs_force(self):
        target = Path(clone.create_clone(self.project, label="x")["projectPath"])
        self.assertIsNone(clone._read_unfinished_marker(target))
        self.git("worktree", "add", "--detach", str(target.with_name("other")))
        (target / ".git").unlink()
        self.git("worktree", "prune")
        with self.assertRaisesRegex(RuntimeError, "--force"):
            clone.remove_clone(self.project, target)
        self.assertTrue(target.exists())
        clone.remove_clone(self.project, target, force=True)
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
