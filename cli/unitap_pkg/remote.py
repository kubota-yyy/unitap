"""Run unitap on whichever Mac of the pool has room (hosts.json), with the local working tree mirrored there.

Agents keep calling the project's `scripts/unitap`. With `--host auto` (the default inside a Claude Code /
Codex session once ~/.unitap/hosts.json exists) a command that would start Unity work stays on this Mac while
it has a free Editor slot, and otherwise goes to the pool Mac with the most room. The choice is remembered per
agent session and project ("placement"), so the following commands of that session (status, wait_result,
quit, ...) reach the same Editor without repeating the flag.

Before each command that reads the project, the working tree (uncommitted and untracked files included) is
rsynced into the session's mirror on that Mac; Library stays warm there. Paths in the output that point into
the mirror are rewritten to the local tree, and the files they name (QA runs, reports) are copied back when
they are not tracked by git.
"""
from __future__ import annotations

import contextlib
import fcntl
import fnmatch
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import remote_helper

HOSTS_FILE_ENV = "UNITAP_HOSTS_FILE"
HOST_ENV = "UNITAP_HOST"
PROJECT_CONFIG = "unitap-remote.json"
PLACEMENT_TTL_SECONDS = 12 * 3600
MIN_LOCAL_FREE_PERCENT = 20.0
MIN_REMOTE_FREE_PERCENT = 25.0
ACTIVE_USER_SECONDS = 600
REMOTE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=15",
               "-o", "ServerAliveCountMax=4"]
MAX_PULLED_PATHS = 20
# The mirror Editor's own state; copying it back would mix two Editors' Library/transport files.
EDITOR_STATE_DIRS = {"Library", "Temp", "Logs", "obj", "UserSettings", "Packages", "ProjectSettings"}

# Never forwarded: they manage placement or this Mac's own records.
LOCAL_ONLY_COMMANDS = {"hosts", "remote", "clone", "test_runs", "commands", "describe"}
# Never forwarded either: they talk to a phone or tablet plugged into this Mac (project extensions such as
# RWD's device_agent_ios_*), which the mirror's Mac cannot see.
LOCAL_ONLY_PREFIXES = ("device_agent_",)
# Without a placement these run here; they never start new Unity work, so they never pick a host.
NO_PLACEMENT_COMMANDS = {
    "editors", "doctor", "lease", "heartbeat", "status", "quit", "stop", "cancel", "read_console", "clear_console",
    "wait_result", "wait_idle", "wait_fsm", "focus", "dismiss_dialogs", "tool_list", "diagnose", "capture",
    "capture_editor", "undo", "redo",
}
# Forwarded without syncing the tree first (they only observe the running Editor).
NO_SYNC_COMMANDS = NO_PLACEMENT_COMMANDS
# Session ids for placements: the agent session first, so helper scripts with their own UNITAP_SESSION
# (admin/check.py, ...) inside one agent session reuse that session's Editor.
_AGENT_SESSION_KEYS = (
    ("CLAUDE_CODE_SESSION_ID", "claude"),
    ("CODEX_THREAD_ID", "codex"),
    ("CODEX_SESSION_ID", "codex"),
    ("ANTIGRAVITY_CONVERSATION_ID", "agy"),
    ("STARSESSION_SESSION_ID", "starsession"),
)
PASS_THROUGH_ENV = ("UNITAP_TEST_TRIGGER", "UNITAP_ALLOW_SUBSECOND_WAIT_IDLE", "UNITAP_TRANSPORT_PREFERENCE")

DEFAULT_EXCLUDES = (
    "/Library/", "/Temp/", "/Logs/", "/obj/", "/.tmp/", "/Build/", "/Builds/", "/IOS_Distribution*/",
    "/.vs/", "/.idea/", "/*.csproj", "/*.sln", ".git", ".DS_Store", "/.unitap-mirror.json",
    "/UserSettings/",
)
# Written by the mirror's own Editor: copied once with a new mirror, then never synced or deleted. A clone
# without UserSettings made `rsync --delete` remove the Editor's folder, and Unity stopped on "Moving file
# failed ... UserSettings/EditorUserSettings.asset" (eipoc, 2026-11-01).
FIRST_COPY_ONLY = ("/UserSettings/",)
LIBRARY_EXCLUDES = (
    "/Bee/", "/PlayerDataCache/", "/Unitap/", "/Search/", "/ArtifactDB-lock", "/SourceAssetDB-lock",
    "/EditorInstance.json", "/il2cpp_cache/", "/BuildPlayerData/", "/BuildCache/",
)


class RemoteError(RuntimeError):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.details = code, message, details or {}


# --- configuration -------------------------------------------------------------------------------------

def hosts_file() -> Path:
    return Path(os.environ.get(HOSTS_FILE_ENV) or (Path.home() / ".unitap" / "hosts.json")).expanduser()


def load_hosts() -> dict:
    """{name: config}. A host without "ssh" is reached locally only when it is this Mac."""
    try:
        data = json.loads(hosts_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    hosts = data.get("hosts") if isinstance(data, dict) else None
    return {str(k).lower(): (v if isinstance(v, dict) else {}) for k, v in (hosts or {}).items()}


def local_host_name() -> str:
    return socket.gethostname().split(".")[0].lower()


def placement_session(environ: dict | None = None) -> str | None:
    env = os.environ if environ is None else environ
    for key, prefix in _AGENT_SESSION_KEYS:
        value = (env.get(key) or "").strip()
        if value:
            return f"{prefix}:{value}"
    value = (env.get("UNITAP_SESSION") or "").strip()
    return value or None


def agent_session_present(environ: dict | None = None) -> bool:
    env = os.environ if environ is None else environ
    return any((env.get(key) or "").strip() for key, _ in _AGENT_SESSION_KEYS)


def requested_host(args, environ: dict | None = None) -> str | None:
    env = os.environ if environ is None else environ
    value = getattr(args, "host", None) or (env.get(HOST_ENV) or "").strip() or None
    return value.lower() if value else None


# --- project layout --------------------------------------------------------------------------------------

def _file_package_targets(project: Path) -> list[Path]:
    try:
        deps = json.loads((project / "Packages" / "manifest.json").read_text(encoding="utf-8")).get("dependencies") or {}
    except (OSError, ValueError, AttributeError):
        return []
    targets = []
    for ref in deps.values():
        if isinstance(ref, str) and ref.startswith("file:"):
            raw = ref[len("file:"):]
            target = (Path(raw) if Path(raw).is_absolute() else project / "Packages" / raw).resolve()
            if target.exists():
                targets.append(target)
    return targets


def project_layout(project: Path) -> dict:
    """What to mirror: the project, `file:` packages outside it and the project's extra entries.

    anchor = the common parent, so the mirror keeps every relative reference. key groups clones of one
    project (`nek-unity--duo-walk` -> `nek-unity`, `rwd--daily-release` -> `rwd`) so they share warm mirrors.
    """
    project = Path(project).resolve()
    config = {}
    try:
        loaded = json.loads((project / PROJECT_CONFIG).read_text(encoding="utf-8"))
        config = loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        pass
    items: list[Path] = [project]
    for target in _file_package_targets(project):
        if target != project and project not in target.parents:
            items.append(target)
    for entry in config.get("sync") or []:
        target = (project / str(entry)).resolve()
        if target.exists() and target not in items:
            items.append(target)
    anchor = Path(os.path.commonpath([str(p if p.is_dir() else p.parent) for p in items]))
    key = re.sub(r"--.*$", "", anchor.name) or anchor.name
    key = re.sub(r"[^A-Za-z0-9._-]", "_", key)[:64] or "project"
    return {
        "project": project,
        "anchor": anchor,
        "key": key,
        "projectRel": os.path.relpath(project, anchor),
        "items": [{"path": p, "rel": os.path.relpath(p, anchor), "dir": p.is_dir()} for p in items],
        "excludes": list(DEFAULT_EXCLUDES) + [str(x) for x in config.get("exclude") or []],
        "shared": _shared_entries(project, anchor, config.get("shared") or []),
    }


def _shared_entries(project: Path, anchor: Path, raw: list) -> list[dict]:
    """Folders beside the anchor that every clone shares (RWD ../rwd-remote-asset: generated master and bundles).

    They land beside the mirrors on the pool Mac (~/.unitap/remote/<key>/<name>), where `../<name>` from a
    mirror root resolves, and are synced once per change instead of with every mirror. `only` keeps the
    subfolders to send; `{version}` in it comes from `versionFrom` (a regex over a project file).
    """
    entries = []
    for value in raw:
        entry = value if isinstance(value, dict) else {"path": value}
        source = (project / str(entry["path"])).resolve()
        rel = os.path.relpath(source, anchor)
        parts = Path(rel).parts
        if len(parts) != 2 or parts[0] != "..":
            raise RemoteError("shared_not_beside_anchor",
                              f"shared entry '{entry['path']}' must be a folder beside {anchor}", {"resolved": str(source)})
        only = [str(p) for p in entry.get("only") or []]
        version_from = entry.get("versionFrom")
        if version_from:
            text = (project / version_from["file"]).read_text(encoding="utf-8")
            match = re.search(version_from["pattern"], text, re.MULTILINE)
            if not match:
                raise RemoteError("shared_version_not_found",
                                  f"'{version_from['pattern']}' not found in {version_from['file']}", {})
            version = match.group(1)
            if version_from.get("slug"):
                version = re.sub(r"[^A-Za-z0-9]", "-", version).lower()
            only = [p.replace("{version}", version) for p in only]
        entries.append({"path": source, "rel": rel, "only": only})
    return entries


def _shared_state_file() -> Path:
    return Path.home() / ".unitap" / "remote-shared.json"


def _shared_fingerprint(folders: list[Path]) -> str:
    import hashlib

    digest = hashlib.sha1()
    for folder in folders:
        for current, dirs, names in os.walk(folder):
            dirs.sort()
            for name in sorted(names):
                stat = os.stat(os.path.join(current, name))
                digest.update(f"{os.path.relpath(os.path.join(current, name), folder.parent)}\0{stat.st_size}\0"
                              f"{stat.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def sync_shared(layout: dict, target: str, root: str) -> list[str]:
    """Send the shared folders that changed since they last reached this host; report the ones missing here."""
    synced = []
    state_file = _shared_state_file()
    for entry in layout.get("shared") or []:
        names = entry["only"] or [None]
        folders = [entry["path"] / n if n else entry["path"] for n in names]
        missing = [str(f) for f in folders if not f.is_dir()]
        if missing:
            print(f"[unitap] ERROR shared folder missing on this Mac, the mirror cannot use it: {', '.join(missing)}",
                  file=sys.stderr, flush=True)
        folders = [f for f in folders if f.is_dir()]
        if not folders:
            continue
        dest = os.path.normpath(f"{root}/{entry['rel']}")
        key = f"{target}:{dest}"
        fingerprint = _shared_fingerprint(folders)
        try:
            known = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            known = {}
        if known.get(key) == fingerprint:
            continue
        subprocess.run(["ssh", *SSH_OPTIONS, target, shlex.join(["mkdir", "-p", dest])], check=True,
                       capture_output=True, timeout=60)
        print(f"[unitap] sending shared {entry['rel']} to {target} ({', '.join(f.name for f in folders)})",
              file=sys.stderr, flush=True)
        for folder in folders:
            remote = f"{target}:{dest}" + (f"/{folder.name}/" if folder != entry["path"] else "/")
            _rsync(["-a", "--delete", "--exclude=.DS_Store", str(folder) + "/", remote])
        known[key] = fingerprint
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(known, indent=1), encoding="utf-8")
        synced.append(entry["rel"])
    return synced


def entry_rel(layout: dict) -> str:
    """The CLI entry script the remote runs: the same wrapper as here (RWD loads unitap_ext through it)."""
    anchor = layout["anchor"]
    candidates = [Path(sys.argv[0]).resolve()]
    from .identity import cli_package_root
    candidates.append(cli_package_root() / "cli" / "unitap.py")
    for candidate in candidates:
        if candidate.is_file() and anchor in candidate.parents:
            return os.path.relpath(candidate, anchor)
    raise RemoteError("remote_entry_outside_mirror", "The unitap CLI is not inside the mirrored project tree.",
                      {"argv0": sys.argv[0], "anchor": str(anchor)})


# --- placements (per agent session and project, on this Mac) ---------------------------------------------

def _placements_path() -> Path:
    return Path.home() / ".unitap" / "remote-placements.json"


@contextlib.contextmanager
def _placements_locked():
    path = _placements_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        now = time.time()
        data = {k: v for k, v in data.items()
                if isinstance(v, dict) and now - float(v.get("updatedAt") or 0) < PLACEMENT_TTL_SECONDS}
        yield data
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)


def _placement_key(session: str, project: Path) -> str:
    return f"{session}|{Path(project).resolve()}"


def get_placement(session: str | None, project: Path) -> dict | None:
    if not session:
        return None
    with _placements_locked() as data:
        value = data.get(_placement_key(session, project))
    return dict(value) if value else None


def save_placement(session: str, project: Path, placement: dict) -> None:
    with _placements_locked() as data:
        data[_placement_key(session, project)] = dict(placement, updatedAt=time.time())


def drop_placement(session: str | None, project: Path) -> dict | None:
    if not session:
        return None
    with _placements_locked() as data:
        return data.pop(_placement_key(session, project), None)


# --- probing and choosing ---------------------------------------------------------------------------------

def _cache_helper(source: str) -> None:
    """Keep the latest helper at ~/.unitap/remote_helper.py for the launchd reaper.

    launchd jobs may not read the external volume the checkouts live on ("Operation not permitted"), so the
    30-minute reap (~/.agent-rules/unitap/reap-pool.py) sends this cached copy instead of running unitap.
    """
    cache = Path.home() / ".unitap" / "remote_helper.py"
    try:
        if not cache.is_file() or cache.read_text(encoding="utf-8") != source:
            cache.parent.mkdir(parents=True, exist_ok=True)
            staged = cache.with_name(cache.name + ".tmp")
            staged.write_text(source, encoding="utf-8")
            os.replace(staged, cache)
    except OSError:
        pass


def call_helper(config: dict, action: str, params: dict, timeout: float = 60) -> dict:
    target = config.get("ssh")
    if not target:
        return remote_helper.ACTIONS[action](params)
    source = Path(remote_helper.__file__).read_text(encoding="utf-8")
    _cache_helper(source)
    command = f"PATH={REMOTE_PATH} python3 - {shlex.quote(action)} {shlex.quote(json.dumps(params))}"
    try:
        result = subprocess.run(["ssh", *SSH_OPTIONS, target, command], input=source, capture_output=True,
                                text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": {"code": "host_timeout", "message": f"{target}: no answer in {timeout:g}s"}}
    except OSError as ex:
        return {"ok": False, "error": {"code": "ssh_failed", "message": str(ex)}}
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    try:
        data = json.loads(lines[-1]) if lines else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {"ok": False, "error": {"code": "host_unreachable" if result.returncode == 255 else "helper_failed",
                                       "message": (result.stderr or result.stdout).strip()[-400:] or f"exit {result.returncode}"}}
    return data


def _minutes(text: str) -> int | None:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", str(text or "").strip())
    return int(match.group(1)) * 60 + int(match.group(2)) if match else None


def reserved_now(config: dict, now: time.struct_time | None = None) -> dict | None:
    now = now or time.localtime()
    current = now.tm_hour * 60 + now.tm_min
    for window in config.get("reserved") or []:
        start, end = _minutes(window.get("from")), _minutes(window.get("to"))
        if start is None or end is None:
            continue
        inside = start <= current < end if start <= end else (current >= start or current < end)
        if inside:
            return window
    return None


def evaluate(name: str, config: dict, probe: dict, *, version: str | None, session: str | None,
             is_local: bool, now: time.struct_time | None = None) -> dict:
    """Eligibility and score of one host for starting a new Editor."""
    reasons, notes = [], []
    if not probe.get("ok"):
        return {"host": name, "eligible": False, "score": None,
                "reasons": [(probe.get("error") or {}).get("message") or "unreachable"], "notes": []}
    memory = probe.get("memory") or {}
    free_percent = memory.get("freePercent")
    free_slots = int(probe.get("freeSlots") or 0)
    window = reserved_now(config, now)
    if window and not is_local:
        reasons.append(f"reserved {window.get('from')}-{window.get('to')}: {window.get('why', '')}".strip())
    if version and version not in (probe.get("unityVersions") or []):
        reasons.append(f"Unity {version} not installed")
    if free_slots < 1:
        reason = f"no free Editor slot ({probe.get('editorCount')}/{probe.get('maxEditors')})"
        # Show Editors whose owner is gone so a waiting session cleans up instead of waiting (2026-12-18: two such
        # Editors held eipoc for 3.5 days while sessions waited).
        gone = [m.get("label") for m in probe.get("mirrors") or [] if m.get("editorPids") and not m.get("ownerActive")]
        if gone:
            reason += f"; owner gone: {', '.join(map(str, gone))} (unitap remote reap --target-host {name})"
        reasons.append(reason)
    minimum = MIN_LOCAL_FREE_PERCENT if is_local else MIN_REMOTE_FREE_PERCENT
    if free_percent is None or free_percent < minimum:
        reasons.append(f"memory free {free_percent}% < {minimum:g}%")
    if config.get("disabled"):
        reasons.append("disabled in hosts.json")
    score = free_slots * 10 + (free_percent or 0) / 10 + float(config.get("priority") or 0) * 5
    idle = probe.get("idleSeconds")
    if config.get("interactive") and idle is not None and idle < ACTIVE_USER_SECONDS:
        notes.append(f"someone is using it (idle {idle}s); Editor windows open on its screen")
        if config.get("avoidWhenActive"):
            reasons.append("in use by a person")
        score -= 15
    mirrors = probe.get("mirrors") or []
    if any((m.get("owner") or {}).get("session") == session for m in mirrors if session):
        score += 5
        notes.append("this session already has a mirror here")
    elif any(m.get("libraryReady") for m in mirrors):
        score += 3
        notes.append("warm mirror available")
    if is_local:
        score += 20  # no sync, results already here
    return {"host": name, "eligible": not reasons, "score": round(score, 2), "reasons": reasons, "notes": notes}


def probe_hosts(hosts: dict, *, key: str | None, timeout: float = 15) -> dict:
    local = local_host_name()

    def one(item):
        name, config = item
        params = {"key": key, "maxEditors": config.get("maxEditors")}
        if name == local or not config.get("ssh"):
            if name != local:
                return name, {"ok": False, "error": {"message": "no ssh target in hosts.json"}}
            return name, remote_helper.probe(params)
        return name, call_helper(config, "probe", params, timeout=timeout)

    with ThreadPoolExecutor(max_workers=max(1, len(hosts))) as pool:
        return dict(pool.map(one, hosts.items()))


def rank_hosts(hosts: dict, probes: dict, *, version: str | None, session: str | None) -> list[dict]:
    local = local_host_name()
    ranked = [evaluate(name, hosts[name], probes[name], version=version, session=session, is_local=name == local)
              for name in hosts]
    ranked.sort(key=lambda r: (not r["eligible"], -(r["score"] or -1e9)))
    return ranked


def _project_version(project: Path) -> str | None:
    try:
        text = (project / "ProjectSettings" / "ProjectVersion.txt").read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"m_EditorVersion:\s*(\S+)", text)
    return match.group(1) if match else None


def local_has_room(project: Path) -> tuple[bool, str]:
    """True when this Mac should take the work: its Editor for the project already runs, or a slot is free."""
    from .editor_slots import editor_slot_snapshot
    from .lease import lease_is_active, read_lease, resolve_session_owner
    from .unity import _is_same_project_path, list_unity_processes

    try:
        running = any(_is_same_project_path(p.get("projectPath"), project) for p in list_unity_processes())
    except Exception:  # noqa: BLE001 - a failed ps must not block the command
        running = False
    if running:
        lease = read_lease(project)
        if lease_is_active(lease) and lease.get("owner") != resolve_session_owner():
            return False, f"this project's Editor here is leased by {lease.get('owner')}"
        return True, "this project's Editor already runs here"
    snapshot = editor_slot_snapshot(project)
    free = (snapshot.get("memory") or {}).get("freePercent")
    if snapshot.get("available") and free is not None and free >= MIN_LOCAL_FREE_PERCENT:
        return True, "free Editor slot here"
    return False, "; ".join(snapshot.get("reasons") or []) or f"memory free {free}%"


def decide(args, project: Path) -> dict | None:
    """The placement to forward this command to, or None to run it here."""
    command = getattr(args, "command", None)
    if command in LOCAL_ONLY_COMMANDS or (command or "").startswith(LOCAL_ONLY_PREFIXES):
        return None
    hosts = load_hosts()
    local = local_host_name()
    wanted = requested_host(args)
    if wanted is None:
        if not hosts or not agent_session_present():
            return None
        wanted = "auto"
    if wanted in ("local", local):
        return None
    session = placement_session() or f"pid:{os.getppid()}"
    placement = get_placement(session, project)
    if wanted == "auto":
        if placement and placement.get("host") in hosts:
            return placement
        if command in NO_PLACEMENT_COMMANDS:
            return None
        room, why = local_has_room(project)
        if room:
            return None
        layout = project_layout(project)
        others = {k: v for k, v in hosts.items() if k != local}
        if not others:
            return None
        probes = probe_hosts(others, key=layout["key"])
        ranked = rank_hosts(others, probes, version=_project_version(project), session=session)
        best = next((r for r in ranked if r["eligible"]), None)
        if best is None:
            print("[unitap] no pool Mac has room (" + "; ".join(f"{r['host']}: {', '.join(r['reasons'])}" for r in ranked)
                  + f"); staying here ({why})", file=sys.stderr, flush=True)
            return None
        print(f"[unitap] this Mac is busy ({why}); running on {best['host']}"
              + (f" ({'; '.join(best['notes'])})" if best["notes"] else ""), file=sys.stderr, flush=True)
        return {"host": best["host"], "label": None, "session": session}
    if wanted not in hosts:
        raise RemoteError("unknown_host", f"Host '{wanted}' is not in {hosts_file()}", {"hosts": sorted(hosts)})
    if placement and placement.get("host") == wanted:
        return placement
    return {"host": wanted, "label": None, "session": session}


# --- transfer and execution -------------------------------------------------------------------------------

def _rsync_shell() -> str:
    return "ssh " + " ".join(SSH_OPTIONS)


def _rsync(args: list[str], timeout: float = 3600) -> None:
    result = subprocess.run(["rsync", "-e", _rsync_shell(), *args], capture_output=True, text=True, timeout=timeout)
    if result.returncode not in (0, 24):  # 24: files vanished during transfer (Editor writes); harmless
        raise RemoteError("rsync_failed", (result.stderr or result.stdout).strip()[-600:] or f"rsync exit {result.returncode}",
                          {"args": args[-2:]})


def anchor_links(layout: dict) -> list[list[str]]:
    """The project's symlinks that point into the anchor by absolute path: [path under the project, target under the anchor].

    rsync copies a link's text as is, so every sync turned these back into links to this Mac's paths until the
    helper relinked them. In between, the mirror's running Editor met missing files and stopped on "Opening file
    failed" (RWD MasterDB -> rwd-master on eipoc, 2026-11-01). They are now left out of rsync and kept by relink.
    """
    anchor = str(layout["anchor"]).rstrip("/")
    project = layout["project"]
    links = []
    for top in ("Assets", "Packages", "ProjectSettings"):
        base = project / top
        if not base.is_dir():
            continue
        for folder, dirs, names in os.walk(base, followlinks=False):
            for name in [*dirs, *names]:
                path = os.path.join(folder, name)
                if not os.path.islink(path):
                    continue
                target = os.readlink(path)
                if target.startswith(anchor + "/") and not any(c in path for c in "*?[\\"):
                    links.append([os.path.relpath(path, project), target[len(anchor) + 1:]])
    return links


@contextlib.contextmanager
def _rsync_listing(paths):
    with tempfile.NamedTemporaryFile(mode="w", prefix="unitap-rsync-", suffix=".txt", encoding="utf-8") as listing:
        listing.writelines(path + "\n" for path in paths)
        listing.flush()
        yield listing.name


def sync_tree(layout: dict, target: str, root: str, links: list[list[str]] | None = None) -> list[str]:
    synced = []
    for item in layout["items"]:
        remote = f"{target}:{root}/{item['rel']}"
        if item["dir"]:
            excludes = layout["excludes"] if item["path"] == layout["project"] else [".git", ".DS_Store"]
            args = ["-a", "--delete", *[f"--exclude={e}" for e in excludes]]
            # Excluded entries are neither copied nor deleted, so the relinked mirror links stay put.
            omit = links if item["path"] == layout["project"] else None
            with (_rsync_listing("/" + rel for rel, _ in omit) if omit else contextlib.nullcontext()) as listing:
                if listing:
                    args.append(f"--exclude-from={listing}")
                _rsync([*args, str(item["path"]) + "/", remote + "/"])
        else:
            _rsync(["-a", str(item["path"]), remote])
        synced.append(item["rel"])
    return synced


def _tar_copy(source: Path, target: str, dest: str, excludes: list[str], timeout: float) -> None:
    """One tar stream over ssh: far faster than openrsync for a fresh copy of many small files (Library)."""
    patterns = [f"--exclude=./{e.strip('/')}" if e.startswith("/") else f"--exclude={e.strip('/')}" for e in excludes]
    pack = subprocess.Popen(["tar", "-cf", "-", *patterns, "-C", str(source), "."], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    unpack = subprocess.run(["ssh", *SSH_OPTIONS, target, shlex.join(["mkdir", "-p", dest]) + " && "
                             + shlex.join(["tar", "-xf", "-", "-C", dest])], stdin=pack.stdout,
                            capture_output=True, text=True, timeout=timeout)
    pack.stdout.close()
    _, pack_err = pack.communicate(timeout=60)
    if unpack.returncode != 0:
        raise RemoteError("copy_failed", (unpack.stderr or "").strip()[-600:] or f"remote tar exit {unpack.returncode}",
                          {"source": str(source)})
    if pack.returncode not in (0, 1):  # 1: a file changed while it was read (Editor running here)
        raise RemoteError("copy_failed", pack_err.decode(errors="replace").strip()[-600:], {"source": str(source)})


def seed_library(layout: dict, target: str, root: str) -> bool:
    library = layout["project"] / "Library"
    if not library.is_dir():
        return False
    _tar_copy(library, target, f"{root}/{layout['projectRel']}/Library", list(LIBRARY_EXCLUDES), timeout=7200)
    return True


def rewrite_args(argv: list[str], anchor: Path, root: str) -> list[str]:
    """Drop --project/--host (the remote gets its own) and point absolute local tree paths into the mirror."""
    out, skip = [], False
    anchor_text = str(anchor)
    for token in argv:
        if skip:
            skip = False
            continue
        if token in ("--project", "--host"):
            skip = True
            continue
        if token.startswith("--project=") or token.startswith("--host="):
            continue
        if anchor_text in token:
            token = re.sub(re.escape(anchor_text) + r"(?![\w.-])", root, token)
        out.append(token)
    return out


def _git_value(path: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def _tracked(path: Path) -> bool:
    parent = path if path.is_dir() else path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return _git_value(parent, "ls-files", "--error-unmatch", "--", str(path)) is not None


def pull_paths(layout: dict, target: str, root: str, rels: list[str]) -> tuple[list[str], list[str]]:
    """Copy mirror paths back to the same place in the local tree; never over git-tracked files."""
    pulled, skipped = [], []
    item_rels = [Path(i["rel"]) for i in layout["items"]]
    project_parts = Path(layout.get("projectRel") or ".").parts
    project_parts = () if project_parts in ((), (".",)) else project_parts
    for rel in rels[:MAX_PULLED_PATHS]:
        rel = os.path.normpath(rel.strip("/")) if rel.strip("/") else ""
        rel_path = Path(rel)
        inside_project = (rel_path.parts[len(project_parts):]
                          if rel_path.parts[:len(project_parts)] == project_parts else ())
        if (not rel or rel == "." or rel.startswith("..")
                or any(rel_path == i or rel_path in i.parents for i in item_rels)
                or (inside_project and inside_project[0] in EDITOR_STATE_DIRS)):
            skipped.append(rel)
            continue
        local = layout["anchor"] / rel
        if _tracked(local):
            skipped.append(rel)
            continue
        local.parent.mkdir(parents=True, exist_ok=True)
        try:
            _rsync(["-a", f"{target}:{root}/{rel}", str(local.parent) + "/"], timeout=1800)
            pulled.append(str(local))
        except RemoteError:
            skipped.append(rel)
    return pulled, skipped


WRITE_BACK_LIMIT = 300


def _tracked_in_head(project: Path, rels: list[str]) -> set[str]:
    if not rels:
        return set()
    try:
        result = subprocess.run(["git", "-C", str(project), "ls-files", "-z", "--", *rels],
                                capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return set(rels)  # unknown: treat as tracked, so nothing deleted here comes back
    if result.returncode != 0:
        return set(rels)
    return {os.fsdecode(p) for p in result.stdout.split(b"\0") if p}


def _guids_used_elsewhere(project: Path, metas: dict[str, str], ignore: set[str] | frozenset = frozenset()) -> list[str]:
    """The new .meta paths whose GUID some other .meta in this tree (tracked or not) already uses.

    `ignore`: .meta files about to be removed here because the mirror's Editor moved them away.
    """
    if not metas:
        return []
    patterns = []
    for guid in sorted(set(metas.values())):
        patterns += ["-e", f"guid: {guid}"]
    try:
        # submodule.recurse=true (common in these repos) makes git refuse --untracked
        result = subprocess.run(["git", "-c", "submodule.recurse=false", "-C", str(project), "grep", "-lz",
                                 "--untracked", "-F", *patterns,
                                 "--", "*.meta"], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return list(metas)  # cannot tell: treat all as moved, so nothing is duplicated
    if result.returncode not in (0, 1):
        return list(metas)
    # NUL separation keeps non-ASCII paths intact. Only a meta's own GUID counts, not references.
    used = {_meta_guid_here(project / path) for path in result.stdout.split("\0") if path and path not in ignore}
    return [rel for rel, guid in metas.items() if guid in used]


MIRROR_DELETE_LIMIT = 100
UNITY_HIDDEN = re.compile(r"^\.|~$")


def _newest_local_change(path: Path) -> float:
    """Newest mtime/ctime under path; ctime catches a file moved or copied here with its old mtime."""
    def stamp(p: Path) -> float:
        st = p.lstat()
        return max(st.st_mtime, st.st_ctime)
    newest = stamp(path)
    if path.is_dir() and not path.is_symlink():
        def unreadable(error):
            raise error
        for folder, dirs, names in os.walk(path, onerror=unreadable):
            for name in dirs + names:
                newest = max(newest, stamp(Path(folder) / name))
    return newest


def _meta_guid_here(path: Path) -> str | None:
    return remote_helper._meta_guid(str(path))


def _sync_excluded(rel: str, excludes: list[str]) -> bool:
    """Whether the sync leaves rel (project-relative) out, so its absence in the mirror means nothing."""
    parts = rel.split("/")
    for raw in excludes:
        pattern = raw.strip("/")
        if not pattern:
            continue
        if raw.startswith("/"):
            if fnmatch.fnmatch(rel, pattern) or rel.startswith(pattern + "/"):
                return True
        elif any(fnmatch.fnmatch(part, pattern) for part in parts):
            return True
    return False


def _asset_path(rel: str) -> str:
    return rel.removesuffix(".meta")


def _under_asset(rel: str, blocked: set[str]) -> bool:
    return _asset_path(rel) in blocked or any(str(parent) in blocked for parent in Path(rel).parents)


def mirror_deletions(project: Path, dirs: list[dict], origin_at: float, excludes: list[str] | None = None) -> dict:
    """What the mirror's Editor deleted or moved under Assets/, from the listings of the folders it changed.

    An entry here that the mirror's folder lacks was deleted there, unless it changed here after the mirror
    was last brought level (then it is new here, or edited here, and stays). A mirror entry this folder lacks
    is brought back only when its .meta has the GUID of one deleted here: the Editor moved it.
    """
    gone, kept, protected, arrived_metas, arrived_dirs = [], [], set(), {}, set()
    for folder in dirs:
        rel_dir = folder.get("rel") or ""
        if not (rel_dir == "Assets" or rel_dir.startswith("Assets/")) or folder.get("truncated"):
            continue
        local_dir = project / rel_dir
        if not local_dir.is_dir() or local_dir.is_symlink():
            continue
        mirror = {e["name"]: e for e in folder.get("entries") or [] if isinstance(e, dict) and e.get("name")}
        try:
            here = [n for n in os.listdir(local_dir) if not UNITY_HIDDEN.search(n)]
        except OSError:
            continue
        for name in here:
            if name in mirror:
                continue
            path = local_dir / name
            rel = f"{rel_dir}/{name}"
            asset = _asset_path(rel)
            try:
                if _sync_excluded(rel, excludes or []) or path.is_symlink() or _newest_local_change(path) > origin_at:
                    protected.add(asset)
                else:
                    gone.append(rel)
            except OSError:
                protected.add(asset)
        for name, entry in mirror.items():
            if name.endswith(".meta") and entry.get("guid"):
                arrived_metas[f"{rel_dir}/{name}"] = entry["guid"]
            if name not in here and entry.get("dir"):
                arrived_dirs.add(f"{rel_dir}/{name}")
    # Treat a Unity asset and its .meta as one unit, even if only one side changed here.
    sources = {}
    for rel in gone:
        if rel.endswith(".meta"):
            guid = _meta_guid_here(project / rel)
            if guid:
                sources[guid] = _asset_path(rel)
    for asset in protected:
        guid = _meta_guid_here(project / (asset + ".meta"))
        if guid:
            sources[guid] = asset
    moved_in = []
    for rel, guid in arrived_metas.items():
        source = sources.get(guid)
        if source is None:
            continue
        target = _asset_path(rel)
        if (source in protected or os.path.lexists(project / target) or os.path.lexists(project / rel)
                or _sync_excluded(target, excludes or []) or _sync_excluded(rel, excludes or [])):
            protected.add(source)
            kept.append(rel)
        else:
            moved_in.extend([rel, target])
    gone = [rel for rel in gone if _asset_path(rel) not in protected]
    return {"delete": gone, "kept": kept, "movedIn": moved_in,
            "movedInDirs": [rel for rel in moved_in if rel in arrived_dirs]}


def _to_trash(project: Path, rels: list[str], key: str) -> tuple[list[str], str | None]:
    if not rels:
        return [], None
    trash = Path.home() / ".unitap" / "write-back-trash" / f"{time.strftime('%Y%m%d-%H%M%S')}-{key}"
    moved = []
    for rel in rels:
        source = project / rel
        if not source.exists() and not source.is_symlink():
            continue
        dest = trash / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(source), str(dest))
            moved.append(rel)
        except OSError:
            continue
    return moved, str(trash)


def write_back(layout: dict, state: dict, config: dict, session: str) -> dict:
    """Bring back what the mirror's Editor wrote under Assets/ before the next sync deletes it.

    A file comes back when this tree has not changed it since the mirror was last marked (or does not
    have it and git does not track it, i.e. it is new: a .meta for a new script). Files changed on both
    sides are listed as conflicts and left alone. ProjectSettings/Packages are only listed.
    """
    project = layout["project"]
    now = time.time()
    found = call_helper(config, "written", {
        "key": layout["key"], "label": state["label"], "session": session, "projectRel": layout["projectRel"],
        "sourcePath": str(project), "originAt": now,
    }, timeout=300)
    files = (found.get("files") or []) if found.get("ok") else []
    dirs = (found.get("dirs") or []) if found.get("ok") else []
    origin_at = found.get("originAt")
    report: dict = {}
    if (not files and not dirs) or origin_at is None:
        return report
    removed = mirror_deletions(project, dirs, float(origin_at), layout.get("excludes") or [])
    if len(removed["delete"]) > MIRROR_DELETE_LIMIT:
        report["mirrorDeletesSkipped"] = (f"{len(removed['delete'])} entries deleted or moved in the mirror; too "
                                          f"many to apply safely, e.g. {removed['delete'][0]}")
        removed = {"delete": [], "kept": removed["kept"], "movedIn": [], "movedInDirs": []}
    blocked = {_asset_path(rel) for rel in removed["kept"]}
    candidates, others, conflicts = [], [], []
    for item in files:
        rel = item["rel"]
        if not rel.startswith("Assets/"):
            others.append(rel)
            continue
        if blocked and _under_asset(rel, blocked):
            continue
        local = project / rel
        try:
            stat = local.stat()
        except OSError:
            stat = None
        if stat is not None:
            if stat.st_size == item["size"] and abs(stat.st_mtime - item["mtime"]) < 1:
                continue  # already the same
            if max(stat.st_mtime, stat.st_ctime) > float(origin_at):
                conflicts.append(rel)
                continue
        candidates.append(rel)
    candidates.extend(rel for rel in removed["movedIn"] if rel not in candidates)
    missing = [rel for rel in candidates if not (project / rel).exists()]
    deleted_here = _tracked_in_head(project, missing)
    blocked.update(_asset_path(rel) for rel in deleted_here)
    pull = [rel for rel in candidates if not blocked or not _under_asset(rel, blocked)]
    # A new .meta whose GUID another .meta here already has means the mirror's Editor moved or renamed the
    # asset; bringing back only the new path would leave two assets with one GUID.
    guids = {item["rel"]: item.get("guid") for item in files if item.get("guid")}
    new_metas = {rel: guids[rel] for rel in pull if rel.endswith(".meta") and rel in guids and rel in missing}
    moved = _guids_used_elsewhere(project, new_metas, ignore=set(removed["delete"]))
    if moved:
        blocked.update(_asset_path(rel) for rel in moved)
        pull = [rel for rel in pull if not _under_asset(rel, blocked)]
        report["mirrorMoves"] = sorted(moved)[:MAX_PULLED_PATHS]
        print(f"[unitap] the {state['host']} Editor seems to have moved {len(moved)} asset(s) (same GUID at a new "
              f"path, e.g. {sorted(moved)[0]}); not brought back, move them here yourself", file=sys.stderr, flush=True)
    if not set(removed["movedIn"]).issubset(pull):
        # A destination deleted here or ambiguous GUID invalidates the move. Keep both sides untouched.
        skipped = {_asset_path(rel) for rel in removed["movedIn"]}
        pull = [rel for rel in pull if not _under_asset(rel, skipped)]
        removed["delete"] = []
        report["mirrorDeletesSkipped"] = "A move destination conflicts with local files; no mirror removals applied."
    if len(pull) > WRITE_BACK_LIMIT:
        report["writeBackSkipped"] = (f"{len(pull)} files written in the mirror; too many to bring back safely. "
                                      "Check what the menu did, then `remote pull <paths>`.")
        pull = []
        removed["delete"] = []  # a move's new place did not come back, so keep its old one
    pulled_ok = not pull
    if pull:
        try:
            with _rsync_listing(pull) as listing:
                # -r: a folder the Editor moved comes back with its contents
                _rsync(["-a", "-r", f"--files-from={listing}", f"{state['target']}:{state['root']}/{layout['projectRel']}/",
                        str(project) + "/"], timeout=1800)
            report["wroteBack"] = pull[:MAX_PULLED_PATHS] + ([f"...{len(pull) - MAX_PULLED_PATHS} more"]
                                                             if len(pull) > MAX_PULLED_PATHS else [])
            print(f"[unitap] brought back {len(pull)} file(s) the {state['host']} Editor wrote, e.g. {pull[0]}",
                  file=sys.stderr, flush=True)
            pulled_ok = True
        except RemoteError as ex:
            report["writeBackError"] = str(ex)
    if removed["delete"] and pulled_ok:
        # Into a trash folder, not unlinked: the one step here that removes files in this tree.
        deleted, trash = _to_trash(project, removed["delete"], layout["key"])
        if deleted:
            report["deletedHere"] = deleted[:MAX_PULLED_PATHS] + ([f"...{len(deleted) - MAX_PULLED_PATHS} more"]
                                                                 if len(deleted) > MAX_PULLED_PATHS else [])
            report["trash"] = trash
            print(f"[unitap] the {state['host']} Editor deleted or moved {len(deleted)} entr(y/ies); removed here too "
                  f"(kept in {trash}), e.g. {deleted[0]}", file=sys.stderr, flush=True)
    if removed["kept"]:
        report["mirrorDeletesKept"] = removed["kept"][:MAX_PULLED_PATHS]
        print(f"[unitap] the {state['host']} Editor moved {len(removed['kept'])} asset(s) that changed here too; moved "
              f"neither, e.g. {removed['kept'][0]}", file=sys.stderr, flush=True)
    if conflicts:
        report["writeBackConflicts"] = conflicts[:MAX_PULLED_PATHS]
        print(f"[unitap] {len(conflicts)} file(s) changed both here and in the {state['host']} mirror; kept this "
              f"tree's copy, e.g. {conflicts[0]}", file=sys.stderr, flush=True)
    if others:
        report["mirrorOnlyChanges"] = others[:MAX_PULLED_PATHS]
        print(f"[unitap] the {state['host']} Editor changed {len(others)} file(s) outside Assets/ (not brought back; "
              f"the next sync restores this tree's copy), e.g. {others[0]}", file=sys.stderr, flush=True)
    return report


def _mirror_paths_in(text: str, root: str) -> list[str]:
    found = []
    # JSON 文字列の中の改行は "\n"（バックスラッシュ + n）で届くので、バックスラッシュでもパスを切る
    for match in re.finditer(re.escape(root) + r"(/[^\s\"'<>|,;\]\)\}\\]*)", text):
        rel = match.group(1).rstrip(".:")
        if rel not in found:
            found.append(rel)
    return found


def _claim(config: dict, layout: dict, placement: dict, session: str) -> dict:
    mkdirs = sorted({str(Path(i["rel"]).parent) if not i["dir"] else i["rel"] for i in layout["items"]})
    claim = call_helper(config, "claim", {
        "key": layout["key"], "session": session, "origin": local_host_name(), "sourcePath": str(layout["project"]),
        "label": placement.get("label"), "projectRel": layout["projectRel"], "entryRel": entry_rel(layout),
        "mkdirs": mkdirs, "clearOnSeed": [os.path.join(layout["projectRel"], ".tmp")],
    }, timeout=1800)
    if not claim.get("ok"):
        error = claim.get("error") or {}
        raise RemoteError(error.get("code") or "claim_failed", error.get("message") or "Could not claim a mirror",
                          {"host": placement.get("host")})
    return claim


def prepare(placement: dict, layout: dict, *, sync: bool) -> dict:
    """Claim the session's mirror on the placement host and bring the tree (and first Library) over."""
    hosts = load_hosts()
    host = placement["host"]
    config = hosts.get(host) or {}
    target = config.get("ssh")
    if not target:
        raise RemoteError("host_not_remote", f"Host '{host}' has no ssh target in {hosts_file()}")
    session = placement.get("session") or placement_session() or f"pid:{os.getppid()}"
    claim = _claim(config, layout, placement, session)
    root = claim["root"]
    state = {"host": host, "target": target, "label": claim["label"], "root": root, "session": session,
             "created": claim.get("created"), "seeded": claim.get("seeded"), "reaped": claim.get("reaped") or []}
    touch = {"key": layout["key"], "label": claim["label"], "session": session}
    if sync or claim.get("created"):
        started = time.time()
        if claim.get("created") and not claim.get("seeded"):
            print(f"[unitap] first use of {host} for {layout['key']}: copying the project and its Library "
                  "(several minutes once)", file=sys.stderr, flush=True)
            for item in layout["items"]:
                if item["dir"]:  # bulk first copy; the rsync below then only checks
                    excludes = ([e for e in layout["excludes"] if e not in FIRST_COPY_ONLY]
                                if item["path"] == layout["project"] else [".git", ".DS_Store"])
                    _tar_copy(item["path"], target, f"{root}/{item['rel']}", excludes, timeout=7200)
        if not claim.get("created"):
            # Before rsync --delete makes the mirror match this tree again.
            state.update(write_back(layout, state, config, session))
        wanted = anchor_links(layout)
        sync_tree(layout, target, root, wanted)
        links = call_helper(config, "relink", {"root": root, "projectRel": layout["projectRel"],
                                               "source": str(layout["anchor"]), "links": wanted}, timeout=300)
        if not links.get("ok"):
            raise RemoteError("relink_failed", str((links.get("error") or {}).get("message") or links), {"host": host})
        if links.get("danglingCount"):
            print(f"[unitap] {links['danglingCount']} symlink(s) in the {host} mirror point outside the mirrored tree "
                  f"and dangle there, e.g. {links['dangling'][0]}; add their target to the project's sync list",
                  file=sys.stderr, flush=True)
        state["relinked"] = links.get("relinked", 0)
        # Start the mark here: what the Editor writes from now on is what write_back brings back.
        call_helper(config, "written", {"key": layout["key"], "label": claim["label"], "session": session,
                                        "projectRel": layout["projectRel"], "sourcePath": str(layout["project"]),
                                        "originAt": time.time(), "markOnly": True}, timeout=60)
        shared = sync_shared(layout, target, root)
        if shared:
            state["sharedSynced"] = shared
        if not claim.get("libraryReady"):
            seed_library(layout, target, root)
            touch["libraryReady"] = True
        touch["lastSyncAt"] = time.time()
        state["syncSeconds"] = round(time.time() - started, 2)
    call_helper(config, "touch", touch)
    save_placement(session, layout["project"], {"host": host, "label": claim["label"], "root": root,
                                                "session": session, "key": layout["key"]})
    return state


def _remote_env(layout: dict, state: dict) -> list[str]:
    from .lease import GONE_SESSION_ENV, SESSION_PROCESS_ENV, resolve_session_owner, session_process
    env = {
        "PATH": REMOTE_PATH,
        HOST_ENV: "local",
        "UNITAP_REMOTE_ORIGIN": local_host_name(),
        "UNITAP_REMOTE_MIRROR": f"{state['host']}:{state['label']}",
        "UNITAP_SESSION": resolve_session_owner() or state["session"],
    }
    if state.get("syncSeconds") is not None:
        env["UNITAP_REMOTE_SYNC_SECONDS"] = str(state["syncSeconds"])  # for the execution history
    process = session_process()
    if process:
        env[SESSION_PROCESS_ENV] = process
    if state.get("goneSession"):
        env[GONE_SESSION_ENV] = state["goneSession"]
    if (load_hosts().get(state["host"]) or {}).get("interactive"):
        env["UNITAP_NO_FOCUS"] = "1"  # a person uses that screen: never bring the Editor to the front
    commit = _git_value(layout["project"], "rev-parse", "--short=12", "HEAD")
    branch = _git_value(layout["project"], "rev-parse", "--abbrev-ref", "HEAD")
    if commit:
        env["UNITAP_SOURCE_COMMIT"] = commit
    if branch:
        env["UNITAP_SOURCE_BRANCH"] = branch
    for key in PASS_THROUGH_ENV:
        if os.environ.get(key):
            env[key] = os.environ[key]
    return [f"{k}={v}" for k, v in env.items()]


def run_remote(layout: dict, state: dict, argv: list[str]) -> tuple[int, str]:
    root = state["root"]
    command = ["env", *_remote_env(layout, state), "python3", f"{root}/{entry_rel(layout)}",
               "--project", f"{root}/{layout['projectRel']}", *rewrite_args(argv, layout["anchor"], root)]
    process = subprocess.run(["ssh", *SSH_OPTIONS, state["target"], shlex.join(command)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
    return process.returncode, process.stdout


def _gone_holder(stdout: str) -> str | None:
    """The session whose lease refused this command there, when its process ran on this Mac and has ended."""
    from .lease import holder_is_gone
    try:
        error = json.loads(stdout).get("error") or {}
    except (ValueError, AttributeError):
        return None
    holder = (error.get("details") or {}).get("holder") if error.get("code") == "editor_leased" else None
    return holder.get("owner") if holder_is_gone(holder) else None


def explicit_paths(args, layout: dict, root: str) -> tuple[list[str], list[tuple[str, Path]]]:
    """Path options to append for the mirror (the last one wins), and [(file there, where it belongs here)].

    The command runs from another folder on the other Mac, so a relative path named a file there that never
    existed: all 66 `wait_result --done .tmp/...` calls timed out (2026-12-05..24, 4.7 h). An output outside the
    mirrored tree cannot be written there at all, so it goes through the mirror and is copied to its place here.
    """
    options, deliveries = [], []
    if args.command == "wait_result":
        for name in ("done", "fail", "progress"):
            if getattr(args, name, None):
                options += [f"--{name}", str(getattr(args, name))]
    option = {"capture": "output", "capture_editor": "output", "play": "capture_output"}.get(args.command)
    raw = getattr(args, option, None) if option else None
    if raw:
        local = Path(os.path.abspath(raw))
        flag = "--" + option.replace("_", "-")
        if local.resolve().is_relative_to(layout["anchor"]):
            options += [flag, str(local.resolve())]
        else:
            there = os.path.normpath(os.path.join(
                root, layout["projectRel"], ".tmp", "unitap-output", f"{uuid.uuid4().hex[:8]}-{local.name}"))
            options += [flag, there]
            deliveries.append((there, local))
    return options, deliveries


def forward(args, placement: dict, project: Path, argv: list[str] | None = None) -> int:
    """Run this unitap invocation in the placement's mirror and print its (path-rewritten) output."""
    from . import qa_repeat
    from .lease import resolve_session_owner

    argv = list(sys.argv[1:] if argv is None else argv)
    layout = project_layout(project)
    command = args.command
    menu = getattr(args, "menuPath", None) if command == "execute_menu" else None
    if menu and qa_repeat.is_qa_menu(menu, project):
        # The mirror has no .git, so the repeat guard runs here against the real tree.
        from .commands import _check_qa_repeat
        _check_qa_repeat(args, menu)
        if "--allow-repeat" not in argv:
            argv.append("--allow-repeat")
    state = prepare(placement, layout, sync=command not in NO_SYNC_COMMANDS)
    root = state["root"]
    options, deliveries = explicit_paths(args, layout, root)
    code, stdout = run_remote(layout, state, argv + options)
    gone = _gone_holder(stdout) if code else None
    if gone:  # only this Mac can see that process, so the pool Mac learns it here; the refused command had not started
        code, stdout = run_remote(layout, {**state, "goneSession": gone}, argv + options)
    if code == 255 and not stdout.strip():
        raise RemoteError("remote_connection_failed", f"ssh to {state['host']} failed; whether {command} ran there is "
                          "unknown. Check with `status` before repeating it.", {"host": state["host"]})
    delivered, undelivered = [], []
    for there, local in deliveries:
        stdout = stdout.replace(there, str(local))
        if code == 0:
            local.parent.mkdir(parents=True, exist_ok=True)
            try:
                _rsync(["-a", "--remove-source-files", f"{state['target']}:{there}", str(local)], timeout=600)
                delivered.append(str(local))
            except RemoteError:
                undelivered.append(str(local))
    pulled, skipped = pull_paths(layout, state["target"], root, _mirror_paths_in(stdout, root))
    pulled, skipped = delivered + pulled, undelivered + skipped
    if command not in NO_SYNC_COMMANDS:
        # e.g. a menu that regenerates tracked settings: show its files here right away, not only at the next sync.
        try:
            after = write_back(layout, state, load_hosts().get(state["host"]) or {}, state["session"])
        except RemoteError as ex:
            after = {"writeBackError": str(ex)}
        for field, value in after.items():
            if isinstance(value, list):
                state[field] = list(state.get(field) or []) + value
            else:
                state[field] = value
    text = stdout.replace(root, str(layout["anchor"]))
    info = {"host": state["host"], "label": state["label"], "mirror": root, "localTree": str(layout["anchor"])}
    for field in ("syncSeconds", "created", "seeded", "reaped", "wroteBack", "writeBackConflicts",
                  "writeBackSkipped", "writeBackError", "mirrorOnlyChanges", "mirrorMoves", "deletedHere", "trash",
                  "mirrorDeletesKept", "mirrorDeletesSkipped"):
        if state.get(field):
            info[field] = state[field]
    if pulled:
        info["pulled"] = pulled
    if skipped:
        info["notPulled"] = skipped
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        data["remote"] = info
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        sys.stdout.write(text)
        print("[unitap] ran on " + json.dumps(info, ensure_ascii=False), file=sys.stderr)
    if code == 0 and menu and isinstance(data, dict) and data.get("ok"):
        qa_repeat.record_run(project, menu, resolve_session_owner())
    return code


# --- commands: hosts / remote --------------------------------------------------------------------------

def _emit(args, payload: dict, code: int = 0) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    setattr(args, "_last_unitap_response", payload)
    if code:
        sys.exit(code)


def _project_from_args(args) -> Path | None:
    return Path(args.project).resolve() if getattr(args, "project", None) else None


def do_hosts(args, _port=None) -> None:
    hosts = load_hosts()
    if not hosts:
        _emit(args, {"ok": False, "error": {"code": "no_hosts", "message": f"No hosts configured: {hosts_file()}"}}, 1)
    project = _project_from_args(args)
    key = project_layout(project)["key"] if project else None
    version = _project_version(project) if project else None
    session = placement_session()
    probes = probe_hosts(hosts, key=key)
    ranked = rank_hosts(hosts, probes, version=version, session=session)
    rows = []
    for rank in ranked:
        probe = probes.get(rank["host"]) or {}
        memory = probe.get("memory") or {}
        rows.append({
            **rank,
            "reachable": bool(probe.get("ok")),
            "cpuCount": probe.get("cpuCount"),
            "memoryGiB": round((memory.get("physicalBytes") or 0) / 1024 ** 3),
            "freePercent": memory.get("freePercent"),
            "swapUsedGiB": round((memory.get("swapUsedBytes") or 0) / 1024 ** 3, 1),
            "loadAverage": probe.get("loadAverage"),
            "editors": probe.get("editorCount"),
            "maxEditors": probe.get("maxEditors"),
            "idleSeconds": probe.get("idleSeconds"),
            "unityVersions": probe.get("unityVersions"),
            "mirrors": [{k: m.get(k) for k in ("label", "ownerActive", "editorPids", "libraryReady")}
                        for m in probe.get("mirrors") or []],
        })
    placement = get_placement(session, project) if project and session else None
    # Same order as `decide`: this Mac while it has room, then the best other Mac.
    local = local_host_name()
    local_ok = any(r["host"] == local and r["eligible"] for r in ranked)
    best = local if local_ok else next((r["host"] for r in ranked if r["eligible"]), None)
    _emit(args, {"ok": True, "local": local_host_name(), "projectVersion": version, "recommended": best,
                 "placement": placement, "hosts": rows})


def do_remote(args, _port=None) -> None:
    project = _project_from_args(args)
    action = args.action
    hosts = load_hosts()
    if action == "reap":
        # Every pool Mac but this one (its Editors are not mirrors): quit Editors whose session forgot `release`.
        local = local_host_name()
        names = [args.target_host] if args.target_host else [h for h, c in hosts.items() if c.get("ssh") and h != local]
        results = {}
        for name in names:
            try:
                results[name] = call_helper(hosts.get(name) or {}, "reap", {"dryRun": args.dry_run}, timeout=600)
            except RemoteError as error:  # a Mac asleep or off the network: try again next round
                results[name] = {"ok": False, "error": {"code": error.code, "message": str(error)}}
        _emit(args, {"ok": True, "result": results})
        return
    if action == "prune":
        names = [args.target_host] if args.target_host else [h for h, c in hosts.items() if c.get("ssh")]
        results = {name: call_helper(hosts.get(name) or {}, "prune", {"days": args.days, "dryRun": args.dry_run},
                                     timeout=600) for name in names}
        _emit(args, {"ok": all(r.get("ok") for r in results.values()), "result": results})
        return
    if project is None:
        _emit(args, {"ok": False, "error": {"code": "project_not_found", "message": "Unity project not found"}}, 1)
    session = placement_session() or f"pid:{os.getppid()}"
    placement = get_placement(session, project)
    if action == "place":
        # Decide now, as `launch` would, so a script can take its lease where the Editor will run.
        import argparse
        chosen = decide(argparse.Namespace(command="launch", host=getattr(args, "host", None)), project)
        if chosen is None:
            _emit(args, {"ok": True, "where": local_host_name(), "placement": None})
            return
        state = prepare(chosen, project_layout(project), sync=True)
        _emit(args, {"ok": True, "where": state["host"], "placement": get_placement(state["session"], project),
                     "syncSeconds": state.get("syncSeconds"), "created": state.get("created")})
        return
    if action == "status":
        detail = None
        if placement:
            listing = call_helper(hosts.get(placement["host"]) or {}, "list", {"key": placement.get("key")}, timeout=30)
            mirrors = (listing.get("mirrors") or {}).get(placement.get("key")) or []
            detail = next((m for m in mirrors if m.get("label") == placement.get("label")), None)
        _emit(args, {"ok": True, "session": session, "placement": placement, "mirror": detail,
                     "where": placement["host"] if placement else local_host_name()})
        return
    if placement is None:
        _emit(args, {"ok": True, "placement": None, "message": "No remote placement for this session; nothing to do"})
        return
    layout = project_layout(project)
    config = hosts.get(placement["host"]) or {}
    target = config.get("ssh")
    mirror_state = {"host": placement["host"], "label": placement["label"], "root": placement.get("root"),
                    "target": target}
    if action == "release":
        # Last chance: the next session to claim this mirror syncs its own tree over it.
        written_back = {}
        if target and placement.get("root"):
            try:
                written_back = write_back(layout, mirror_state, config, placement.get("session") or session)
            except RemoteError as ex:
                written_back = {"writeBackError": str(ex)}
        result = call_helper(config, "release", {"key": layout["key"], "label": placement["label"], "session": session,
                                                 "quit": not args.keep_editor}, timeout=300)
        if result.get("ok"):
            drop_placement(session, project)
        failure = {} if result.get("ok") else {
            "error": result.get("error") or {"code": "release_failed", "message": "The mirror was not released"}}
        _emit(args, {"ok": bool(result.get("ok")), "host": placement["host"], "label": placement["label"],
                     "result": result, **failure, **written_back}, 0 if result.get("ok") else 1)
        return
    if action == "sync":
        state = prepare(placement, layout, sync=True)
        _emit(args, {"ok": True, "host": state["host"], "label": state["label"], "syncSeconds": state.get("syncSeconds")})
        return
    if action == "pull":
        root = placement["root"]
        rels = []
        for raw in args.paths or []:
            path = Path(raw)
            path = (path if path.is_absolute() else Path.cwd() / path).resolve()
            try:
                rels.append(os.path.relpath(path, layout["anchor"]))
            except ValueError:
                continue
        if not args.paths:
            # No paths: bring back what the Editor wrote under Assets/ (tracked or new files, .meta included).
            _emit(args, {"ok": True, "host": placement["host"],
                         **write_back(layout, mirror_state, config, placement.get("session") or session)})
            return
        rels = [r for r in rels if not r.startswith("..")]
        waited = {}
        wait = float(getattr(args, "wait_change", 0) or 0)
        if wait > 0 and rels:
            # Block in the mirror until one of the paths differs from this copy, then fetch only those: one
            # call instead of a `remote pull` every second (check.py, 58% of the history).
            baseline = {rel: remote_helper.signature(str(layout["anchor"] / rel)) for rel in rels}
            found = call_helper(config, "watch", {"root": root, "baseline": baseline, "timeout": wait},
                                timeout=wait + 60)
            if not found.get("ok"):
                _emit(args, {"ok": False, "host": placement["host"], "error": found.get("error")}, 1)
            waited = {"changed": found.get("changed") or [], "waited": found.get("waited")}
            if found.get("editorExited"):
                # Fetch what is there and fail: nothing will write the file any more.
                pulled, skipped = pull_paths(layout, target, root, rels)
                _emit(args, {"ok": False, "host": placement["host"], "pulled": pulled, "notPulled": skipped, **waited,
                             "editorExited": True,
                             "error": {"code": "editor_exited", "message": f"The Editor on {placement['host']} exited "
                                       "while waiting; the awaited file did not change."}}, 1)
            rels = waited["changed"]
        pulled, skipped = pull_paths(layout, target, root, rels)
        _emit(args, {"ok": True, "host": placement["host"], "pulled": pulled, "notPulled": skipped, **waited})
        return


def register(subparsers, dispatch_table) -> None:
    p_hosts = subparsers.add_parser("hosts", help="Show free Editor slots, memory and load of every pool Mac (hosts.json)")
    p_hosts.set_defaults(_skip_heartbeat=True)
    dispatch_table["hosts"] = do_hosts

    p_remote = subparsers.add_parser(
        "remote", help="This session's placement on a pool Mac: place/status/release/sync/pull/prune; reap quits forgotten Editors")
    p_remote.add_argument("action", choices=("place", "status", "release", "sync", "pull", "prune", "reap"))
    p_remote.add_argument("paths", nargs="*", help="pull: local paths to fetch from the mirror")
    p_remote.add_argument("--keep-editor", action="store_true", help="release: leave the remote Editor running")
    p_remote.add_argument("--wait-change", type=float, default=0, metavar="SECONDS",
                          help="pull: wait in the mirror until a path differs from this copy (at most SECONDS), "
                               "then fetch the changed ones")
    p_remote.add_argument("--days", type=float, default=14, help="prune: remove mirrors unused this many days")
    p_remote.add_argument("--dry-run", action="store_true", help="prune/reap: list only")
    p_remote.add_argument("--target-host", default=None, help="prune/reap: only this host")
    p_remote.set_defaults(_skip_heartbeat=True)
    dispatch_table["remote"] = do_remote
