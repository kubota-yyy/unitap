"""The follow-ups of the history review (2026-12-05): wait_result fill-in, blocking remote pull, mirror deletes, Editor exit."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from unitap_pkg import remote, remote_helper, session_commands
from unitap_pkg.cli import _fill_wait_result_args


def wait_args(**overrides):
    values = dict(done=None, fail=None, progress=None, after=None, stall=0, start_timeout=0, run_dir=None)
    values.update(overrides)
    return SimpleNamespace(**values)


class WaitResultFillTests(unittest.TestCase):
    def test_run_dir_fills_the_marker_files(self):
        args = wait_args(run_dir="/runs/a")
        _fill_wait_result_args(args)
        self.assertEqual((args.done, args.fail, args.progress),
                         ("/runs/a/done.txt", "/runs/a/failure.txt", "/runs/a/progress.txt"))

    def test_start_timeout_without_after_starts_now(self):
        before = time.time()
        args = wait_args(done="/r/done.txt", progress="/r/progress.txt", start_timeout=30)
        notes = _fill_wait_result_args(args)
        self.assertGreaterEqual(args.after, before)
        self.assertTrue(any("--after" in n for n in notes))

    def test_stall_uses_progress_next_to_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "progress.txt").write_text("1\n")
            args = wait_args(done=os.path.join(tmp, "done.txt"), stall=60)
            _fill_wait_result_args(args)
            self.assertEqual(args.progress, os.path.join(tmp, "progress.txt"))
            self.assertEqual(args.stall, 60)

    def test_stall_without_any_progress_file_is_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = wait_args(done=os.path.join(tmp, "done.txt"), stall=60, start_timeout=20)
            notes = _fill_wait_result_args(args)
            self.assertEqual((args.stall, args.start_timeout), (0, 0))
            self.assertEqual(len(notes), 2)


class WatchTests(unittest.TestCase):
    def test_returns_when_a_file_differs_from_the_baseline(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(remote_helper, "BASE", Path(tmp)):
            root = Path(tmp, "key", "m1")
            (root / "qa").mkdir(parents=True)
            (root / "qa" / "summary.json").write_text("{}")
            found = remote_helper.watch({"root": str(root), "baseline": {"qa/summary.json": None}, "timeout": 5})
            self.assertEqual(found["changed"], ["qa/summary.json"])
            same = remote_helper.signature(str(root / "qa" / "summary.json"))
            found = remote_helper.watch({"root": str(root), "baseline": {"qa/summary.json": same}, "timeout": 0.2})
            self.assertEqual(found["changed"], [])

    def test_refuses_a_root_outside_the_mirrors(self):
        self.assertFalse(remote_helper.watch({"root": "/etc", "baseline": {"passwd": None}, "timeout": 0})["ok"])


class MirrorDeletionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)
        folder = self.project / "Assets" / "A"
        folder.mkdir(parents=True)
        for name, guid in (("Old.cs", "aaa"), ("Kept.cs", "bbb")):
            (folder / name).write_text("class X {}")
            (folder / (name + ".meta")).write_text(f"fileFormatVersion: 2\nguid: {guid}\n")

    def tearDown(self):
        self.tmp.cleanup()

    def listing(self, *entries):
        return [{"rel": "Assets/A", "entries": [dict(e) for e in entries]}]

    def test_entry_missing_in_the_mirror_is_deleted_here(self):
        dirs = self.listing({"name": "Kept.cs"}, {"name": "Kept.cs.meta", "guid": "bbb"})
        found = remote.mirror_deletions(self.project, dirs, time.time() + 60)
        self.assertEqual(sorted(found["delete"]), ["Assets/A/Old.cs", "Assets/A/Old.cs.meta"])

    def test_entry_changed_here_after_the_sync_stays(self):
        dirs = self.listing({"name": "Kept.cs"}, {"name": "Kept.cs.meta", "guid": "bbb"})
        found = remote.mirror_deletions(self.project, dirs, time.time() - 60)
        self.assertEqual(found["delete"], [])

    def test_move_brings_the_new_place_and_deletes_the_old(self):
        (self.project / "Assets" / "B").mkdir()
        dirs = self.listing({"name": "Kept.cs"}, {"name": "Kept.cs.meta", "guid": "bbb"})
        dirs.append({"rel": "Assets/B", "entries": [{"name": "New.cs"}, {"name": "New.cs.meta", "guid": "aaa"}]})
        found = remote.mirror_deletions(self.project, dirs, time.time() + 60)
        self.assertIn("Assets/A/Old.cs.meta", found["delete"])
        self.assertEqual(sorted(found["movedIn"]), ["Assets/B/New.cs", "Assets/B/New.cs.meta"])

    def test_move_conflict_protects_asset_and_meta_and_blocks_incoming_files(self):
        dirs = self.listing({"name": "Kept.cs"}, {"name": "Kept.cs.meta", "guid": "bbb"},
                            {"name": "New.cs"}, {"name": "New.cs.meta", "guid": "aaa"})
        files = [{"rel": "Assets/A/New.cs"}, {"rel": "Assets/A/New.cs.meta", "guid": "aaa"}]
        origin = time.time() + 60
        listing = {"ok": True, "originAt": origin, "dirs": dirs, "files": files}
        layout = {"project": self.project, "key": "k", "projectRel": "."}
        state = {"label": "m1", "host": "h", "target": "h", "root": "/mirror"}
        for name in ("Old.cs", "Old.cs.meta"):
            path = self.project / "Assets/A" / name
            os.utime(path, (origin + 1, origin + 1))
            with patch.object(remote, "call_helper", return_value=listing), \
                    patch.object(remote, "_tracked_in_head", return_value=set()), \
                    patch.object(remote, "_guids_used_elsewhere", return_value=[]), \
                    patch.object(remote, "_rsync") as pull, patch.object(remote, "_to_trash") as trash:
                report = remote.write_back(layout, state, {}, "s")
                pull.assert_not_called()
                trash.assert_not_called()
                self.assertIn("Assets/A/New.cs.meta", report["mirrorDeletesKept"])
            os.utime(path, None)

    def test_existing_move_destination_and_excluded_asset_keep_the_source_pair(self):
        dirs = self.listing({"name": "Kept.cs"}, {"name": "Kept.cs.meta", "guid": "bbb"},
                            {"name": "New.cs"}, {"name": "New.cs.meta", "guid": "aaa"})
        for excludes in (["*.cs"], []):
            if not excludes:
                (self.project / "Assets/A/New.cs").write_text("local")
            found = remote.mirror_deletions(self.project, dirs, time.time() + 60, excludes)
            self.assertEqual([], found["delete"])
            self.assertEqual([], found["movedIn"])
            self.assertEqual(["Assets/A/New.cs.meta"], found["kept"])

    def test_truncated_listing_deletes_nothing(self):
        dirs = self.listing({"name": "Kept.cs"})
        dirs[0]["truncated"] = True
        self.assertEqual(remote.mirror_deletions(self.project, dirs, time.time() + 60)["delete"], [])

    def test_trash_keeps_the_removed_files(self):
        with patch.object(Path, "home", return_value=self.project / "home"):
            moved, trash = remote._to_trash(self.project, ["Assets/A/Old.cs"], "k")
        self.assertEqual(moved, ["Assets/A/Old.cs"])
        self.assertFalse((self.project / "Assets/A/Old.cs").exists())
        self.assertTrue(Path(trash, "Assets/A/Old.cs").exists())


class EditorExitTests(unittest.TestCase):
    def test_batch_quit_never_requests_exit(self):
        args = SimpleNamespace(project="/p", json=True)
        with patch.object(session_commands, "list_unity_processes", return_value=[{"pid": 5, "command": "Unity -batchMode"}]), \
                patch.object(session_commands, "_ask_editor_exit") as exit_editor, \
                patch.object(session_commands, "kill_unity_processes") as kill, \
                patch.object(session_commands, "print_unitap_response") as response:
            session_commands.do_quit(args)
            exit_editor.assert_not_called()
            kill.assert_not_called()
            self.assertEqual("editor_busy", response.call_args.args[1]["error"]["code"])

    def test_quit_timeout_keeps_busy_editor(self):
        args = SimpleNamespace(project="/p", json=True)
        with patch.dict(os.environ, {"UNITAP_QUIT_COMPILE_WAIT_SECONDS": "0"}), \
                patch.object(session_commands, "list_unity_processes", return_value=[{"pid": 5}]), \
                patch.object(session_commands, "find_heartbeat", return_value={"isUpdating": True}), \
                patch.object(session_commands, "check_heartbeat_fresh", return_value=True), \
                patch.object(session_commands, "_ask_editor_exit") as exit_editor, \
                patch.object(session_commands, "kill_unity_processes") as kill, \
                patch.object(session_commands, "print_unitap_response") as response:
            session_commands.do_quit(args)
            exit_editor.assert_not_called()
            kill.assert_not_called()
            self.assertEqual("editor_busy", response.call_args.args[1]["error"]["code"])

    def test_exit_request_then_waits_for_the_process(self):
        lists = iter([[{"pid": 5}], []])
        with patch.object(session_commands, "find_heartbeat", return_value={"port": 1}), \
                patch.object(session_commands, "check_heartbeat_fresh", return_value=True), \
                patch("unitap_pkg.transport.send_request_to_current_transport", return_value={"ok": True}), \
                patch.object(session_commands, "list_unity_processes", side_effect=lambda *a, **k: next(lists)), \
                patch.object(session_commands.time, "sleep"):
            self.assertEqual(session_commands._ask_editor_exit(Path("/p"), [{"pid": 5}]), [5])

    def test_older_package_falls_back(self):
        with patch.object(session_commands, "find_heartbeat", return_value={"port": 1}), \
                patch.object(session_commands, "check_heartbeat_fresh", return_value=True), \
                patch("unitap_pkg.transport.send_request_to_current_transport",
                      return_value={"ok": False, "error": {"code": "unknown_command"}}):
            self.assertEqual(session_commands._ask_editor_exit(Path("/p"), [{"pid": 5}]), [])


if __name__ == "__main__":
    unittest.main()
