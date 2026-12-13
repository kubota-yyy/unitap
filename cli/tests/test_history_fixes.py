"""Fixes found by reading the execution history (2026-12-05)."""
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from unitap_pkg import clone, qa_repeat, remote, remote_helper
from unitap_pkg.cli import brief_payload
from unitap_pkg.execution_history import extract_command_context_from_args


def git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
                   check=True, capture_output=True)


class ControlMenuTests(unittest.TestCase):
    def test_default_control_menus_are_not_qa_runs(self):
        self.assertFalse(qa_repeat.is_qa_menu("NEK/QA/UI Response/Stop"))
        self.assertFalse(qa_repeat.is_qa_menu("NEK/QA/Unit tests/Cancel"))
        self.assertFalse(qa_repeat.is_qa_menu("NEK/QA/UI Response/Dump"))
        self.assertTrue(qa_repeat.is_qa_menu("NEK/QA/Unit tests/Fast EditMode"))

    def test_project_file_adds_control_menus(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "unitap-qa.json").write_text(json.dumps({"controlMenus": ["/Start isolated$", "(bad"]}))
            self.assertFalse(qa_repeat.is_qa_menu("NEK/QA/UI Response/Start isolated", root))
            self.assertTrue(qa_repeat.is_qa_menu("NEK/QA/UI Response/Start isolated", None))
            self.assertTrue(qa_repeat.is_qa_menu("NEK/QA/Start tutorial capture", root))


class UnityMetaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "Assets/Dir").mkdir(parents=True)
        (self.root / "Assets/A.cs").write_text("a")
        (self.root / "Assets/A.cs.meta").write_text("guid: 1")
        (self.root / "Assets/B.cs").write_text("b")
        (self.root / "Assets/Dir/C.txt").write_text("c")
        (self.root / "Assets/Lib.androidlib").mkdir()
        (self.root / "Assets/Lib.androidlib/build.gradle").write_text("g")
        git(self.root, "init", "-q")
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "init")

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_metas_skip_inside_opaque_folders(self):
        missing = clone.assets_missing_meta_in_git(self.root)
        self.assertIn("Assets/B.cs", missing)
        self.assertIn("Assets/Dir", missing)
        self.assertIn("Assets/Lib.androidlib", missing)
        self.assertNotIn("Assets/A.cs", missing)
        self.assertNotIn("Assets/Lib.androidlib/build.gradle", missing)

    def test_unity_written_metas_do_not_count_as_work(self):
        (self.root / "Assets/B.cs.meta").write_text("guid: 2")
        (self.root / "Assets/Dir.meta").write_text("guid: 3")
        (self.root / "Assets/New.cs").write_text("n")
        (self.root / "Assets/New.cs.meta").write_text("guid: 4")
        dirty = clone._git_lines(self.root, "status", "--porcelain", "--untracked-files=normal")
        rest, metas = clone._split_unity_metas(self.root, dirty)
        self.assertEqual(sorted(metas), ["Assets/B.cs.meta", "Assets/Dir.meta"])
        self.assertEqual(sorted(line[3:] for line in rest), ["Assets/New.cs", "Assets/New.cs.meta"])


class BriefTests(unittest.TestCase):
    def test_keeps_plain_fields_and_drops_bulk(self):
        data = {"ok": False, "error": {"code": "editor_leased", "message": "m", "details": {"hint": "h", "holder": {}}},
                "result": {"done": True, "errors": [{"x": 1, "n": {"deep": 1}}], "state": {"a": 1},
                           "text": "y" * 1000, "paths": list("abcdefghijkl")},
                "remote": {"host": "eipoc", "mirror": "/x", "wroteBack": ["Assets/a.meta"]}}
        out = brief_payload(data)
        self.assertEqual(out["error"], {"code": "editor_leased", "message": "m", "hint": "h"})
        self.assertTrue(out["result"]["done"])
        self.assertEqual(out["result"]["omitted"], ["state"])
        self.assertEqual(out["result"]["errors"], [{"x": 1}])
        self.assertLess(len(out["result"]["text"]), 410)
        self.assertEqual(len(out["result"]["paths"]), 11)
        self.assertEqual(out["remote"], {"host": "eipoc", "wroteBack": ["Assets/a.meta"]})


class HistoryActionTests(unittest.TestCase):
    def test_remote_and_clone_record_their_action(self):
        ctx = extract_command_context_from_args(SimpleNamespace(command="remote", action="pull", paths=["a"]))
        self.assertEqual(ctx["action"], "pull")
        self.assertEqual(ctx["requestParams"], {"action": "pull", "paths": ["a"]})
        ctx = extract_command_context_from_args(SimpleNamespace(command="clone", action="remove", dest="/d", force=False))
        self.assertEqual(ctx["requestParams"], {"action": "remove", "dest": "/d"})


class WrittenHelperTests(unittest.TestCase):
    def test_reports_only_files_written_after_the_same_sessions_mark(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(remote_helper, "BASE", Path(tmp)):
            project = Path(tmp) / "key" / "m1" / "proj"
            (project / "Assets").mkdir(parents=True)
            old = project / "Assets/old.cs"
            old.write_text("o")
            os.utime(old, (time.time() - 100, time.time() - 100))
            params = {"key": "key", "label": "m1", "session": "s", "projectRel": "proj", "sourcePath": "/src",
                      "originAt": 1.0}
            first = remote_helper.written(dict(params, markOnly=True))
            self.assertEqual(first["files"], [])
            time.sleep(0.05)
            (project / "Assets/new.cs.meta").write_text("guid")
            found = remote_helper.written(params)
            self.assertEqual([f["rel"] for f in found["files"]], ["Assets/new.cs.meta"])
            other = remote_helper.written(dict(params, session="t"))
            self.assertEqual(other["files"], [])


class WriteBackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        (self.project / "Assets").mkdir(parents=True)
        (self.project / "Assets/Tracked.cs").write_text("t")
        (self.project / "Assets/Deleted.cs").write_text("d")
        git(self.project, "init", "-q")
        git(self.project, "add", ".")
        git(self.project, "commit", "-qm", "init")
        (self.project / "Assets/Deleted.cs").unlink()
        (self.project / "Assets/Same.cs").write_text("same")
        self.origin = time.time()
        edited = self.project / "Assets/Edited.cs"
        edited.write_text("local edit")
        os.utime(edited, (self.origin + 1, self.origin + 1))
        self.layout = {"project": self.project, "projectRel": "proj", "key": "proj"}
        self.state = {"host": "eipoc", "label": "m1", "root": "/mirror", "target": "e@h"}

    def tearDown(self):
        self.tmp.cleanup()

    def test_pulls_mirror_writes_and_keeps_local_edits(self):
        files = [
            {"rel": "Assets/Tracked.cs", "mtime": time.time(), "size": 9},       # Editor rewrote it -> pull
            {"rel": "Assets/New.cs.meta", "mtime": time.time(), "size": 9},      # new meta -> pull
            {"rel": "Assets/Deleted.cs", "mtime": time.time(), "size": 1},       # deleted here -> keep deleted
            {"rel": "Assets/Edited.cs", "mtime": time.time(), "size": 3},        # changed on both sides
            {"rel": "Assets/Same.cs", "mtime": (self.project / "Assets/Same.cs").stat().st_mtime, "size": 4},
            {"rel": "ProjectSettings/ProjectSettings.asset", "mtime": time.time(), "size": 1},
        ]
        rsynced = []
        with patch.object(remote, "call_helper", return_value={"ok": True, "files": files, "originAt": self.origin}), \
                patch.object(remote, "_rsync", side_effect=lambda args, timeout=0: rsynced.append(args)):
            report = remote.write_back(self.layout, self.state, {}, "s")
        self.assertEqual(report["wroteBack"], ["Assets/Tracked.cs", "Assets/New.cs.meta"])
        self.assertEqual(report["writeBackConflicts"], ["Assets/Edited.cs"])
        self.assertEqual(report["mirrorOnlyChanges"], ["ProjectSettings/ProjectSettings.asset"])
        listing = next(a for a in rsynced[0] if a.startswith("--files-from="))
        self.assertIn("e@h:/mirror/proj/", rsynced[0])
        self.assertFalse(Path(listing.split("=", 1)[1]).exists())

    def test_local_copy_with_old_mtime_survives_write_back(self):
        path = self.project / "Assets/Tracked.cs"
        os.utime(path, (1, 1))
        files = [{"rel": "Assets/Tracked.cs", "mtime": time.time(), "size": 9}]
        with patch.object(remote, "call_helper", return_value={"ok": True, "files": files, "originAt": time.time() - 60}), \
                patch.object(remote, "_rsync") as pull:
            report = remote.write_back(self.layout, self.state, {}, "s")
            self.assertEqual(report["writeBackConflicts"], ["Assets/Tracked.cs"])
            pull.assert_not_called()

    def test_moved_asset_is_not_duplicated(self):
        (self.project / "Assets/古い画像.png").write_text("png")
        (self.project / "Assets/古い画像.png.meta").write_text("fileFormatVersion: 2\nguid: abc123\n")
        files = [
            {"rel": "Assets/Moved/Old.png", "mtime": time.time(), "size": 3},
            {"rel": "Assets/Moved/Old.png.meta", "mtime": time.time(), "size": 30, "guid": "abc123"},
            {"rel": "Assets/Fresh.cs.meta", "mtime": time.time(), "size": 30, "guid": "def456"},
        ]
        with patch.object(remote, "call_helper", return_value={"ok": True, "files": files, "originAt": self.origin}), \
                patch.object(remote, "_rsync"):
            report = remote.write_back(self.layout, self.state, {}, "s")
        self.assertEqual(report["mirrorMoves"], ["Assets/Moved/Old.png.meta"])
        self.assertEqual(report["wroteBack"], ["Assets/Fresh.cs.meta"])

    def test_nothing_when_mark_belongs_to_another_session(self):
        with patch.object(remote, "call_helper", return_value={"ok": True, "files": [], "since": None}), \
                patch.object(remote, "_rsync") as rsync:
            self.assertEqual(remote.write_back(self.layout, self.state, {}, "s"), {})
            rsync.assert_not_called()


if __name__ == "__main__":
    unittest.main()
