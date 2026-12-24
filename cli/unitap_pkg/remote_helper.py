"""Runs on each pool Mac (sent over ssh as `python3 - <action> <json>`): resources and project mirrors.

It must work before any unitap copy exists on that Mac, so it uses only the standard library and stays
Python 3.9 compatible. The local unitap also imports it to probe its own Mac the same way.

Mirrors live in ~/.unitap/remote/<key>/<label>/ (the source's anchor layout, so `file:../x` packages resolve)
with an owner file <label>.owner.json beside it. A mirror belongs to one agent session at a time; an owner
not touched for OWNER_STALE_SECONDS gives the mirror up, and its idle Editor is quit to free the slot.
"""
import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

BASE = Path.home() / ".unitap" / "remote"
OWNER_STALE_SECONDS = 2 * 3600
GIB = 1024 ** 3
_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# Library contents tied to the Editor that wrote them; never carried into another mirror.
LIBRARY_RESET = ("Unitap", "ArtifactDB-lock", "SourceAssetDB-lock", "EditorInstance.json", "Search")


def _out(cmd, timeout=8):
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout if result.returncode == 0 else ""


def project_path_from_command(command):
    # ps drops quotes. An existing prefix (Game) is not the project path (Game Copy).
    match = re.search(r"""(?:^|\s)--?projectpath(?:=|\s+)(?:"([^"]+)"|'([^']+)'|(.+?)(?=\s+--?[A-Za-z]|$))""",
                      command, re.I)
    if match:
        return (match[1] or match[2] or match[3]).strip()
    return None


def _processes():
    return _out(["ps", "-axww", "-o", "pid=,rss=,command="]).splitlines()


def unity_editors(processes=None):
    """Running Unity Editors (AssetImportWorkers excluded), with their -projectPath."""
    editors = []
    for line in (_processes() if processes is None else processes):
        match = re.match(r"\s*(\d+)\s+(\d+)\s+(.*)", line)
        if not match:
            continue
        command = match.group(3)
        if "/Unity.app/Contents/MacOS/Unity" not in command or "AssetImportWorker" in command:
            continue
        if "-adb2" in command and "-batchMode" in command and "Worker" in command:
            continue
        editors.append({
            "pid": int(match.group(1)),
            "rssBytes": int(match.group(2)) * 1024,
            "projectPath": project_path_from_command(command),
            "batchMode": "-batchmode" in command.lower(),
        })
    return editors


def _memory():
    physical = _out(["sysctl", "-n", "hw.memsize"]).strip()
    pressure = re.search(r"free percentage:\s*(\d+(?:\.\d+)?)%", _out(["memory_pressure"]), re.I)
    swap = re.search(r"used\s*=\s*([\d.]+)([KMGT]?)", _out(["sysctl", "vm.swapusage"]), re.I)
    swap_used = None
    if swap:
        swap_used = round(float(swap.group(1)) * 1024 ** (" KMGT".index(swap.group(2).upper() or " ")))
    return {
        "physicalBytes": int(physical) if physical.isdigit() else None,
        "freePercent": float(pressure.group(1)) if pressure else None,
        "swapUsedBytes": swap_used,
    }


def _idle_seconds():
    match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', _out(["ioreg", "-c", "IOHIDSystem", "-d", "4"]))
    return int(match.group(1)) // 1_000_000_000 if match else None


def _unity_versions():
    hub = Path("/Applications/Unity/Hub/Editor")
    try:
        return sorted(p.name for p in hub.iterdir() if (p / "Unity.app/Contents/MacOS/Unity").exists())
    except OSError:
        return []


def _lock():
    BASE.mkdir(parents=True, exist_ok=True)
    handle = open(BASE / ".lock", "a")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def _read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path, data):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _owner_path(key, label):
    return BASE / key / (label + ".owner.json")


def _owner_active(owner, now):
    return bool(owner) and now - float(owner.get("updatedAt") or 0) < OWNER_STALE_SECONDS


def _mirror_editors(root, editors):
    base = str(root).rstrip("/")
    return [e for e in editors if (e.get("projectPath") or "").rstrip("/") == base
            or (e.get("projectPath") or "").startswith(base + "/")]


def _mirrors(key, editors=None, now=None):
    now = time.time() if now is None else now
    editors = unity_editors() if editors is None else editors
    folder = BASE / key
    result = []
    if not folder.is_dir():
        return result
    # Only folders unitap made are mirrors. Others sit beside them on purpose (RWD resolves ../rwd-remote-asset
    # from the mirror root), and claim / prune must never take one over or delete it.
    for root in sorted(p for p in folder.iterdir()
                       if p.is_dir() and _LABEL.match(p.name) and (p / ".unitap-mirror.json").is_file()):
        owner = _read_json(_owner_path(key, root.name))
        meta = _read_json(root / ".unitap-mirror.json") or {}
        running = _mirror_editors(root, editors)
        result.append({
            "label": root.name,
            "root": str(root),
            "owner": owner,
            "ownerActive": _owner_active(owner, now),
            "editorPids": [e["pid"] for e in running],
            "batchMode": any(e.get("batchMode") for e in running),
            "lastSyncAt": meta.get("lastSyncAt"),
            "libraryReady": bool(meta.get("libraryReady")),
        })
    return result


def probe(params):
    now = time.time()
    editors = unity_editors()
    memory = _memory()
    limit = params.get("maxEditors")
    if not isinstance(limit, int) or limit < 1:
        limit = max(1, int(memory["physicalBytes"] or 0) // (24 * GIB))
    data = {
        "ok": True,
        "host": socket.gethostname().split(".")[0].lower(),
        "time": now,
        "localTime": time.strftime("%H:%M"),
        "cpuCount": os.cpu_count(),
        "loadAverage": [round(x, 2) for x in os.getloadavg()],
        "memory": memory,
        "maxEditors": limit,
        "editors": editors,
        "editorCount": len(editors),
        "freeSlots": max(0, limit - len(editors)),
        "idleSeconds": _idle_seconds(),
        "consoleUser": _out(["stat", "-f", "%Su", "/dev/console"]).strip() or None,
        "user": os.environ.get("USER"),
        "unityVersions": _unity_versions(),
        "home": str(Path.home()),
    }
    key = params.get("key")
    if isinstance(key, str) and _KEY.match(key):
        data["mirrors"] = _mirrors(key, editors, now)
    return data


def _quit_editor(mirror):
    """Only the mirror's own CLI may close the Editor. Keep ownership until exit is confirmed."""
    owner = mirror.get("owner") or {}
    entry, project = owner.get("entry"), owner.get("project")
    root = Path(mirror["root"]).resolve()
    if not entry or not project or not Path(entry).is_file() or not Path(project).is_dir():
        return False
    if not all(Path(path).resolve().is_relative_to(root) for path in (entry, project)):
        return False
    env = dict(os.environ, UNITAP_HOST="local", UNITAP_SESSION=str(owner.get("session") or "unitap-remote-reap"))
    try:
        subprocess.run([sys.executable, entry, "--project", project, "--json", "quit"],
                       capture_output=True, text=True, timeout=120, env=env, check=True)
    except (OSError, subprocess.SubprocessError):
        return False
    processes = _processes()
    return bool(processes) and not _mirror_editors(root, unity_editors(processes))


def _commands_in(root, processes):
    """A long automate may outlive the owner's timestamp."""
    base = str(root).rstrip("/") + "/"
    busy = []
    for line in processes:
        parts = line.strip().split(None, 1)
        # Skip the Editor and its helpers (UnityPackageManager logs under ~/.unitap/..., which read as "unitap";
        # 2026-12-18 two Editors whose owners left on 12/14 were kept 3.5 days as busy because of it).
        if len(parts) == 2 and base in parts[1] and "Unity.app/Contents/" not in parts[1] \
                and "remote_helper" not in parts[1] and ("unitap" in parts[1] or "check.py" in parts[1]):
            busy.append(int(parts[0]))
    return busy


def _busy(mirror, processes):
    return mirror["batchMode"] or bool(_commands_in(mirror["root"], processes))


def _process_error():
    return {"ok": False, "error": {"code": "process_list_unavailable", "message": "Cannot verify mirror activity"}}


def reap(params):
    """Quit Editors of mirrors whose owner has not run unitap for OWNER_STALE_SECONDS (a forgotten release).

    Run every 30 minutes from the source Mac (`unitap remote reap`, 2026-11-01 ユーザー「さぎょうおわったら
    じどうてきにunityquitする」). An Editor with a unitap command still running in its mirror is left alone.
    """
    dry = bool(params.get("dryRun"))
    handle = _lock()
    try:
        processes = _processes()
        if not processes:
            return _process_error()
        editors = unity_editors(processes)
        now, reaped, kept = time.time(), [], []
        for key in (sorted(p.name for p in BASE.iterdir() if p.is_dir()) if BASE.is_dir() else []):
            if not _KEY.match(key):
                continue
            for mirror in _mirrors(key, editors, now):
                if not mirror["editorPids"] or mirror["ownerActive"]:
                    continue
                name = f"{key}/{mirror['label']}"
                if _busy(mirror, processes) or (not dry and not _quit_editor(mirror)):
                    kept.append(name)
                    continue
                reaped.append({"mirror": name, "pids": mirror["editorPids"],
                               "idleMinutes": int((now - float((mirror.get("owner") or {}).get("updatedAt") or 0)) / 60)})
        return {"ok": True, "reaped": reaped, "keptBusy": kept, "dryRun": dry}
    finally:
        handle.close()


def _reset_library(project):
    library = Path(project) / "Library"
    for name in LIBRARY_RESET:
        target = library / name
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target, ignore_errors=True)
        elif target.exists() or target.is_symlink():
            try:
                target.unlink()
            except OSError:
                pass


def claim(params):
    key, session = params.get("key"), params.get("session")
    if not (isinstance(key, str) and _KEY.match(key)) or not session:
        return {"ok": False, "error": {"code": "invalid_claim", "message": "key and session are required"}}
    project_rel = params.get("projectRel") or "."
    handle = _lock()
    try:
        processes = _processes()
        if not processes:
            return _process_error()
        editors = unity_editors(processes)
        now = time.time()
        mirrors = _mirrors(key, editors, now)
        # Subagents can share a session id. A different source tree must never sync over the same mirror.
        source_path = params.get("sourcePath")
        chosen, free, ready, reaped = None, [], [], []
        for mirror in mirrors:
            owner = mirror.get("owner") or {}
            if owner.get("session") == session and owner.get("sourcePath") in (None, source_path):
                if chosen is None:
                    chosen = mirror
                continue
            if _busy(mirror, processes):
                continue
            if not mirror["ownerActive"]:
                if mirror["editorPids"]:
                    if not _quit_editor(mirror):
                        continue
                    reaped.append(mirror["label"])
                free.append(mirror)
            if mirror.get("libraryReady"):
                ready.append(mirror)
        if chosen is None:
            chosen = next((m for m in free if m["label"] == params.get("label")), None)
        if chosen is None:
            free.sort(key=lambda m: (bool(m["editorPids"]), -float(m.get("lastSyncAt") or 0)))
            chosen = free[0] if free else None
        created = seeded = False
        if chosen is None:
            used = {m["label"] for m in mirrors}
            number = 1
            while ("m%d" % number) in used:
                number += 1
            label = "m%d" % number
            root = BASE / key / label
            ready.sort(key=lambda m: (bool(m["editorPids"]), -float(m.get("lastSyncAt") or 0)))
            if ready:
                # APFS clone: a warm Library in seconds without using disk until files change.
                result = subprocess.run(["cp", "-cR", ready[0]["root"], str(root)], capture_output=True, text=True)
                if result.returncode == 0:
                    seeded = True
                    _reset_library(root / project_rel)
                    for rel in params.get("clearOnSeed") or []:
                        target = root / rel
                        if target.is_dir() and not target.is_symlink():
                            shutil.rmtree(target, ignore_errors=True)
                    meta = _read_json(root / ".unitap-mirror.json") or {}
                    meta.update(seededFrom=ready[0]["label"], seededAt=now)
                    _write_json(root / ".unitap-mirror.json", meta)
                else:
                    shutil.rmtree(root, ignore_errors=True)
            if not seeded:
                root.mkdir(parents=True, exist_ok=True)
                _write_json(root / ".unitap-mirror.json", {"createdAt": now, "libraryReady": False})
            created = True
            chosen = {"label": label, "root": str(root), "libraryReady": seeded}
        root = Path(chosen["root"])
        for rel in params.get("mkdirs") or []:
            (root / rel).mkdir(parents=True, exist_ok=True)
        owner = {
            "session": session,
            "origin": params.get("origin"),
            "sourcePath": params.get("sourcePath"),
            "entry": str(root / params["entryRel"]) if params.get("entryRel") else None,
            "project": str(root / project_rel),
            "claimedAt": ((chosen.get("owner") or {}).get("claimedAt") if (chosen.get("owner") or {}).get("session") == session else None) or now,
            "updatedAt": now,
        }
        _write_json(_owner_path(key, chosen["label"]), owner)
        return {"ok": True, "label": chosen["label"], "root": str(root), "created": created, "seeded": seeded,
                "libraryReady": bool(chosen.get("libraryReady")), "reaped": reaped}
    finally:
        handle.close()


def touch(params):
    key, label, session = params.get("key"), params.get("label"), params.get("session")
    if not (isinstance(key, str) and _KEY.match(key) and isinstance(label, str) and _LABEL.match(label)):
        return {"ok": False, "error": {"code": "invalid_mirror", "message": "bad key/label"}}
    handle = _lock()
    try:
        path = _owner_path(key, label)
        owner = _read_json(path)
        if not owner or owner.get("session") != session:
            return {"ok": False, "error": {"code": "mirror_not_owned", "message": "This session no longer owns the mirror"},
                    "owner": owner}
        owner["updatedAt"] = time.time()
        _write_json(path, owner)
        root = BASE / key / label
        meta = _read_json(root / ".unitap-mirror.json") or {}
        for field in ("lastSyncAt", "libraryReady"):
            if field in params:
                meta[field] = params[field]
        _write_json(root / ".unitap-mirror.json", meta)
        return {"ok": True}
    finally:
        handle.close()


def release(params):
    key, label, session = params.get("key"), params.get("label"), params.get("session")
    if not (isinstance(key, str) and _KEY.match(key) and isinstance(label, str) and _LABEL.match(label)):
        return {"ok": False, "error": {"code": "invalid_mirror", "message": "bad key/label"}}
    handle = _lock()
    try:
        processes = _processes()
        if not processes:
            return _process_error()
        editors = unity_editors(processes)
        mirror = next((m for m in _mirrors(key, editors) if m["label"] == label), None)
        if mirror is None:
            return {"ok": True, "released": False, "message": "mirror not found"}
        owner = mirror.get("owner") or {}
        if owner.get("session") not in (session, None) and not params.get("force"):
            return {"ok": False, "error": {"code": "mirror_not_owned", "message": "Owned by another session"}, "owner": owner}
        if _busy(mirror, processes) or (params.get("quit") and mirror["editorPids"] and not _quit_editor(mirror)):
            return {"ok": False, "error": {"code": "mirror_busy", "message": "Mirror busy or Editor exit unconfirmed"}}
        try:
            if mirror["editorPids"] and not params.get("quit"):
                # --keep-editor releases the claim but a future reap still needs the CLI and project paths.
                _write_json(_owner_path(key, label), {"entry": owner.get("entry"), "project": owner.get("project")})
            else:
                _owner_path(key, label).unlink(missing_ok=True)
        except OSError as ex:
            return {"ok": False, "error": {"code": "release_failed", "message": str(ex)}}
        return {"ok": True, "released": True, "quitEditor": bool(params.get("quit") and mirror["editorPids"])}
    finally:
        handle.close()


def list_mirrors(params):
    editors = unity_editors()
    keys = [params["key"]] if params.get("key") else sorted(p.name for p in BASE.iterdir() if p.is_dir()) if BASE.is_dir() else []
    return {"ok": True, "host": socket.gethostname().split(".")[0].lower(),
            "mirrors": {key: _mirrors(key, editors) for key in keys if _KEY.match(key)}}


def prune(params):
    """Delete mirrors unused for `days` (no owner, no Editor). Never touches anything outside BASE."""
    days = float(params.get("days") or 14)
    handle = _lock()
    try:
        processes = _processes()
        if not processes:
            return _process_error()
        editors = unity_editors(processes)
        now, removed = time.time(), []
        for key in (sorted(p.name for p in BASE.iterdir() if p.is_dir()) if BASE.is_dir() else []):
            if not _KEY.match(key):
                continue
            for mirror in _mirrors(key, editors, now):
                last = float(mirror.get("lastSyncAt") or 0) or (Path(mirror["root"]).stat().st_mtime)
                if mirror["ownerActive"] or mirror["editorPids"] or now - last < days * 86400 or _busy(mirror, processes):
                    continue
                if params.get("dryRun"):
                    removed.append(mirror["root"])
                    continue
                shutil.rmtree(mirror["root"], ignore_errors=True)
                try:
                    _owner_path(key, mirror["label"]).unlink()
                except OSError:
                    pass
                removed.append(mirror["root"])
        return {"ok": True, "removed": removed, "dryRun": bool(params.get("dryRun"))}
    finally:
        handle.close()


def relink(params):
    """Point the mirror's absolute symlinks at the mirror instead of the source Mac's paths.

    rsync -a copies a link's text as is, so a link to /source/anchor/x dangles here (RWD MasterDB -> rwd-master:
    every Automate failed with "master not found" on eipoc, 2026-11-01). Links into the anchor are rewritten to
    root/x; links elsewhere are reported, since the mirror cannot reach them.
    """
    root, source = Path(params["root"]), str(params["source"]).rstrip("/")
    project = root / params["projectRel"]
    relinked, dangling = 0, []
    # Links the caller left out of rsync: make each one point into the mirror, swapping it in one rename so the
    # running Editor never sees it missing.
    for rel, target_rel in params.get("links") or []:
        link, want = project / rel, str(root / target_rel)
        if link.is_symlink() and os.readlink(link) == want:
            continue
        if link.exists() and not link.is_symlink():
            continue
        link.parent.mkdir(parents=True, exist_ok=True)
        staged = link.with_name(f".{link.name}.unitap-link")
        if staged.is_symlink():
            staged.unlink()
        os.symlink(want, staged)
        os.replace(staged, link)
        relinked += 1
    for top in ("Assets", "Packages", "ProjectSettings"):
        base = project / top
        if not base.is_dir():
            continue
        for folder, dirs, names in os.walk(base, followlinks=False):
            for name in [*dirs, *names]:
                link = Path(folder) / name
                if not link.is_symlink():
                    continue
                target = os.readlink(link)
                if not target.startswith(source + "/"):
                    if os.path.isabs(target) and not os.path.exists(target):
                        dangling.append(str(link.relative_to(project)))
                    continue
                staged = link.with_name(f".{link.name}.unitap-link")
                if staged.is_symlink():
                    staged.unlink()
                os.symlink(str(root / target[len(source) + 1:]), staged)
                os.replace(staged, link)
                relinked += 1
    return {"ok": True, "relinked": relinked, "dangling": dangling[:20], "danglingCount": len(dangling)}


WRITTEN_DIRS = ("Assets", "ProjectSettings", "Packages")
WRITTEN_LIMIT = 2000
WRITTEN_DIR_LIMIT = 200


def _meta_guid(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for _ in range(5):
                line = handle.readline()
                if line.startswith("guid:"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return None


def written(params):
    """Files the mirror's Editor wrote since the last mark, then set a new mark.

    The next sync (rsync --delete from the source tree) would otherwise silently undo them: regenerated
    settings, new .meta files for new scripts (2026-11-06 / 11-30). Only reported when the previous mark
    was set by the same session from the same source tree, so one session never receives another's files.
    """
    key, label, session = params.get("key"), params.get("label"), params.get("session")
    if not (isinstance(key, str) and _KEY.match(key) and isinstance(label, str) and _LABEL.match(label)):
        return {"ok": False, "error": {"code": "invalid_mirror", "message": "bad key/label"}}
    root = BASE / key / label
    project = root / (params.get("projectRel") or ".")
    meta_path = root / ".unitap-mirror.json"
    handle = _lock()
    try:
        meta = _read_json(meta_path) or {}
        previous = meta.get("writtenMark") or {}
        now = time.time()
        meta["writtenMark"] = {"at": now, "session": session, "sourcePath": params.get("sourcePath"),
                               "originAt": params.get("originAt")}
        _write_json(meta_path, meta)
    finally:
        handle.close()
    if params.get("markOnly"):
        return {"ok": True, "files": [], "since": None}
    same = (previous.get("session") == session and previous.get("sourcePath") == params.get("sourcePath")
            and previous.get("at"))
    if not same:
        return {"ok": True, "files": [], "since": None}
    since = float(previous["at"])
    files = []
    changed_dirs = []
    truncated = False
    for top in WRITTEN_DIRS:
        base = project / top
        if not base.is_dir():
            continue
        for folder, dirs, names in os.walk(str(base)):
            dirs[:] = [d for d in dirs if not d.startswith(".") and not d.endswith("~")]
            # A folder changed since the mark lost or gained entries: its listing shows what the Editor deleted
            # or moved (a moved file keeps its old time, so the file walk alone misses it).
            try:
                folder_mtime = os.stat(folder).st_mtime
            except OSError:
                folder_mtime = 0
            if since < folder_mtime < now + 3600 and len(changed_dirs) < WRITTEN_DIR_LIMIT:
                entries = []
                for name in sorted(dirs + names)[:WRITTEN_LIMIT]:
                    if name.startswith(".") or name.endswith("~"):
                        continue
                    path = os.path.join(folder, name)
                    entry = {"name": name, "dir": os.path.isdir(path) and not os.path.islink(path)}
                    if name.endswith(".meta"):
                        entry["guid"] = _meta_guid(path)
                    entries.append(entry)
                changed_dirs.append({"rel": os.path.relpath(folder, str(project)), "entries": entries,
                                     "truncated": len(dirs) + len(names) > WRITTEN_LIMIT})
            for name in names:
                if name.startswith(".") or name.endswith("~"):
                    continue
                path = os.path.join(folder, name)
                try:
                    stat = os.lstat(path)
                except OSError:
                    continue
                # Future-dated files (a tracked .meta dated 2086 exists in NEK) are not the Editor's writes.
                if since < stat.st_mtime < now + 3600 and not os.path.islink(path):
                    if len(files) >= WRITTEN_LIMIT:
                        truncated = True
                        break
                    entry = {"rel": os.path.relpath(path, str(project)), "mtime": stat.st_mtime, "size": stat.st_size}
                    if name.endswith(".meta"):
                        entry["guid"] = _meta_guid(path)
                    files.append(entry)
    return {"ok": True, "files": files, "dirs": changed_dirs, "since": since, "originAt": previous.get("originAt"),
            "truncated": truncated}


def signature(path):
    """What `watch` compares: [mtime, size] of a file, [newest entry mtime, entry count] of a folder, None if absent.

    The local side computes the same from its copy; rsync -a keeps times, so a pulled copy matches its source.
    """
    try:
        stat = os.stat(path)
    except OSError:
        return None
    if not os.path.isdir(path):
        return [int(stat.st_mtime), stat.st_size]
    newest, count = int(stat.st_mtime), 0
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                count += 1
                try:
                    newest = max(newest, int(entry.stat(follow_symlinks=False).st_mtime))
                except OSError:
                    pass
    except OSError:
        pass
    return [newest, count]


WATCH_EDITOR_SECONDS = 5.0


def watch(params):
    """Wait here until one of the mirror paths differs from the caller's copy (or `timeout` passes).

    check.py used to `remote pull` every second while a QA ran: one ssh + rsync each time, 58% of all unitap
    calls in the history (11/20-12/05). One blocking call replaces those.
    """
    root = Path(str(params.get("root") or ""))
    if not str(root).startswith(str(BASE) + "/"):
        return {"ok": False, "error": {"code": "invalid_mirror", "message": "root outside the mirrors"}}
    baseline = params.get("baseline") or {}
    timeout = min(max(float(params.get("timeout") or 0), 0.0), 3600.0)
    interval = min(max(float(params.get("interval") or 0.25), 0.05), 5.0)
    started = time.time()
    # Without its Editor nothing will write the file any more: say so instead of waiting out the timeout.
    editor_seen, editor_missing, next_editor_check = False, 0, started
    while True:
        changed = [rel for rel, before in baseline.items()
                   if ".." not in Path(rel).parts and signature(str(root / rel)) != before]
        waited = round(time.time() - started, 2)
        if changed or waited >= timeout:
            return {"ok": True, "changed": changed, "waited": waited}
        if time.time() >= next_editor_check:
            next_editor_check = time.time() + WATCH_EDITOR_SECONDS
            processes = _processes()
            if processes:  # an unreadable process table says nothing
                alive = bool(_mirror_editors(root, unity_editors(processes)))
                editor_seen = editor_seen or alive
                editor_missing = 0 if alive else editor_missing + 1
                if editor_seen and editor_missing >= 2:
                    return {"ok": True, "changed": [], "waited": waited, "editorExited": True}
        time.sleep(min(interval, max(0.0, timeout - waited)))


ACTIONS = {"probe": probe, "claim": claim, "touch": touch, "release": release, "list": list_mirrors, "prune": prune,
           "relink": relink, "reap": reap, "written": written, "watch": watch}


def main(argv):
    action = argv[1] if len(argv) > 1 else "probe"
    params = json.loads(argv[2]) if len(argv) > 2 else {}
    handler = ACTIONS.get(action)
    if handler is None:
        print(json.dumps({"ok": False, "error": {"code": "unknown_action", "message": action}}))
        return 2
    print(json.dumps(handler(params), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
