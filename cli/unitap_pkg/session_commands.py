"""複数 Editor・複数セッション運用のためのコマンド (lease / editors / quit)。"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .commands import print_unitap_response
from .editor_lock import get_editor_operation_lock_snapshot
from .editor_slots import editor_slot_snapshot
from .execution_history import last_history_entry
from .heartbeat import check_heartbeat_fresh, find_heartbeat
from .identity import check_cli_identity, cli_package_root, package_git_state
from .lease import (
    DEFAULT_LEASE_TTL_SECONDS,
    EditorLeasedError,
    acquire_lease,
    lease_snapshot,
    release_lease,
    resolve_session_owner,
)
from .project import is_unity_project_root
from .unity import (
    UnityProcessListError,
    get_process_elapsed_seconds,
    get_process_rss_mb,
    kill_unity_processes,
    list_unity_processes,
)

# 最後の unitap 操作からこの時間を過ぎた Editor を、終わったセッションの置き忘れ候補にする
DEFAULT_STALE_EDITOR_MINUTES = 360


def register(subparsers, dispatch_table) -> None:
    p_lease = subparsers.add_parser(
        "lease",
        help="Reserve this project's Editor for the current session (acquire/renew/release/status)",
    )
    p_lease.add_argument("action", choices=("acquire", "renew", "release", "status"))
    p_lease.add_argument("--ttl", type=int, default=DEFAULT_LEASE_TTL_SECONDS, help="Lease lifetime in seconds (renewed by each exclusive command)")
    p_lease.add_argument("--note", default=None, help="What this session is doing (shown to waiting sessions)")
    p_lease.add_argument("--owner", default=None, help="Owner id (default: UNITAP_SESSION or the agent session id)")
    p_lease.add_argument("--force", action="store_true", help="release: remove another session's lease (only when it is gone)")
    p_lease.set_defaults(_skip_heartbeat=True)
    dispatch_table["lease"] = do_lease

    p_editors = subparsers.add_parser(
        "editors",
        help="List every running Unity Editor on this machine with heartbeat, lock and lease holders",
    )
    p_editors.set_defaults(_skip_heartbeat=True, _skip_history=True)
    dispatch_table["editors"] = do_editors

    p_doctor = subparsers.add_parser(
        "doctor",
        help="Check that this CLI is the project's own unitap copy (submodule pinned commit, dirty state, Editor link)",
    )
    p_doctor.set_defaults(_skip_heartbeat=True, _skip_history=True)
    dispatch_table["doctor"] = do_doctor

    p_quit = subparsers.add_parser(
        "quit",
        help="Quit only this project's Unity Editor (other projects' Editors are left running)",
    )
    p_quit.set_defaults(_skip_heartbeat=True)
    dispatch_table["quit"] = do_quit


def _owner_from_args(args) -> str | None:
    return (getattr(args, "owner", None) or "").strip() or resolve_session_owner()


def do_lease(args, _port=None) -> None:
    project_root = Path(args.project) if getattr(args, "project", None) else None
    if project_root is None:
        print_unitap_response(args, {"ok": False, "error": {"code": "project_not_found", "message": "Specify --project."}})
        return

    owner = _owner_from_args(args)
    if args.action == "status":
        print_unitap_response(args, {"ok": True, "result": {
            "owner": owner,
            "lease": lease_snapshot(project_root, owner),
        }})
        return

    if args.action in ("acquire", "renew") and not owner:
        print_unitap_response(args, {"ok": False, "error": {
            "code": "session_unknown",
            "message": "Cannot identify this session. Set UNITAP_SESSION=<name> or pass --owner.",
        }})
        return
    if args.ttl <= 0:
        print_unitap_response(args, {"ok": False, "error": {"code": "invalid_ttl", "message": "--ttl must be > 0"}})
        return

    try:
        if args.action == "release":
            result = release_lease(project_root, owner, force=bool(args.force))
        else:
            if args.action == "renew":
                current = lease_snapshot(project_root, owner)
                if not current or not current.get("active") or not current.get("ownedByCaller"):
                    print_unitap_response(args, {"ok": False, "error": {
                        "code": "lease_not_held",
                        "message": "This session does not hold an active lease. Use `lease acquire`.",
                        "details": {"lease": current},
                    }})
                    return
            current = lease_snapshot(project_root, owner)
            if current and current.get("active") and not current.get("ownedByCaller") and getattr(args, "wait_lock", False):
                print(
                    f"[unitap] waiting for the Editor lease held by {current.get('owner')} "
                    f"({current.get('note') or 'no note'}, {current.get('remainingSeconds')}s left)...",
                    file=sys.stderr,
                )
            result = {"lease": acquire_lease(
                project_root,
                owner,
                ttl_seconds=int(args.ttl),
                note=args.note,
                wait=bool(getattr(args, "wait_lock", False)) and args.action == "acquire",
                timeout_s=float(getattr(args, "lock_timeout", 0.0) or 0.0),
            )}
    except EditorLeasedError as ex:
        setattr(args, "_lease_wait_ms", round(float(ex.details.get("waitedSeconds", 0)) * 1000))
        print_unitap_response(args, {"ok": False, "error": {"code": ex.code, "message": ex.message, "details": ex.details}})
        return
    print_unitap_response(args, {"ok": True, "result": result})


def collect_editors() -> list[dict]:
    editors: list[dict] = []
    for proc in list_unity_processes():
        raw_path = proc.get("projectPath")
        root = Path(raw_path) if raw_path else None
        pid = int(proc["pid"]) if proc.get("pid") else None
        elapsed = get_process_elapsed_seconds(pid) if pid else None
        entry = {
            "pid": proc.get("pid"),
            "projectPath": raw_path,
            "rssMb": get_process_rss_mb(pid) if pid else None,
            "uptimeMinutes": elapsed // 60 if elapsed is not None else None,
            "batchMode": "-batchmode" in str(proc.get("command") or "").lower(),
        }
        if root is not None and is_unity_project_root(root):
            hb = find_heartbeat(str(root))
            if hb:
                entry["heartbeat"] = {
                    "fresh": check_heartbeat_fresh(hb),
                    "pidMatches": hb.get("pid") == proc.get("pid"),
                    "transportKind": hb.get("transportKind"),
                    "port": hb.get("port"),
                    "isPlaying": hb.get("isPlaying"),
                    "isCompiling": hb.get("isCompiling"),
                    "isUpdating": hb.get("isUpdating"),
                    "unityVersion": hb.get("unityVersion"),
                }
            lock = get_editor_operation_lock_snapshot(root)
            if lock and lock.get("held"):
                entry["operationLock"] = lock.get("holder")
            lease = lease_snapshot(root, resolve_session_owner())
            if lease and lease.get("active"):
                entry["lease"] = {
                    key: lease.get(key)
                    for key in ("owner", "note", "expiresAt", "remainingSeconds", "ownedByCaller")
                }
            last = last_history_entry(str(root))
            if last:
                entry["lastCommand"] = {
                    "at": last.get("timestamp"),
                    "command": last.get("command"),
                    "session": last.get("session"),
                }
                idle = _minutes_since(last.get("timestamp"))
                if idle is not None:
                    entry["idleMinutes"] = idle
        blockers = _left_open_blockers(entry, root)
        entry["staleCandidate"] = not blockers
        if blockers:
            entry["notStaleBecause"] = blockers
        editors.append(entry)
    return editors


def _stale_after_minutes() -> int:
    try:
        return max(1, int(os.environ.get("UNITAP_STALE_EDITOR_MINUTES", str(DEFAULT_STALE_EDITOR_MINUTES))))
    except ValueError:
        return DEFAULT_STALE_EDITOR_MINUTES


def _left_open_blockers(entry: dict, root: Path | None) -> list[str]:
    """終わったセッションの置き忘れとして閉じてよいかを、閉じてはいけない理由の一覧で返す (空なら候補)。

    誤って閉じないよう、unitap で起動・操作された後に長く放置された対話 Editor だけを候補にする。
    手で開いた Editor (起動後に unitap の操作が無い)、batchmode のビルド・テスト、lease・排他ロック中、
    コンパイル中は候補にしない。
    """
    blockers: list[str] = []
    if root is None or not is_unity_project_root(root):
        return ["unknown_project"]
    if entry.get("batchMode"):
        blockers.append("batch_mode")
    if entry.get("lease"):
        blockers.append("lease")
    if entry.get("operationLock"):
        blockers.append("operation_lock")
    if (entry.get("heartbeat") or {}).get("isCompiling"):
        blockers.append("compiling")
    if (entry.get("heartbeat") or {}).get("isUpdating"):
        blockers.append("updating")
    idle = entry.get("idleMinutes")
    uptime = entry.get("uptimeMinutes")
    if idle is None:
        blockers.append("no_unitap_history")
    elif uptime is None or idle >= uptime:
        # 最後の unitap 操作がこの Editor の起動より前 = 手で開いたか別の手段で起動した Editor
        blockers.append("not_used_via_unitap_since_start")
    elif idle < _stale_after_minutes():
        blockers.append("recently_used")
    return blockers


def _minutes_since(timestamp: str | None) -> int | None:
    if not timestamp:
        return None
    try:
        at = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - at).total_seconds() // 60))


def _heartbeat_pid_alive(project_root: Path) -> int | None:
    """ps に出ない時の保険。このプロジェクトの新しい heartbeat を書いた PID が生きていれば返す。"""
    hb = find_heartbeat(str(project_root))
    if not hb or not check_heartbeat_fresh(hb):
        return None
    pid = hb.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except OSError:
        pass
    return pid


def do_editors(args, _port=None) -> None:
    editors = collect_editors()
    total_rss = sum(e["rssMb"] for e in editors if isinstance(e.get("rssMb"), (int, float)))
    print_unitap_response(args, {"ok": True, "result": {
        "count": len(editors),
        "totalRssMb": round(total_rss, 1),
        "session": resolve_session_owner(),
        "editors": editors,
        "editorSlots": editor_slot_snapshot(),
    }})


def _wait_compile_before_quit(project_root: Path) -> bool:
    """quit ends in SIGTERM when Unity ignores the AppleEvent; do not cut a compile or import in half."""
    limit = float(os.environ.get("UNITAP_QUIT_COMPILE_WAIT_SECONDS", "120"))
    deadline = time.monotonic() + max(0.0, limit)
    noted = False
    while True:
        hb = find_heartbeat(str(project_root))
        if not hb or not check_heartbeat_fresh(hb):
            return not noted
        if not (hb.get("isCompiling") or hb.get("isUpdating")):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if not noted:
            print("[unitap] the Editor is compiling/importing; waiting for it before quitting", file=sys.stderr, flush=True)
            noted = True
        time.sleep(min(1.0, remaining))


def _ask_editor_exit(project_root: Path, running: list[dict]) -> list[int]:
    """Ask the Editor to call EditorApplication.Exit and wait for it to go: the AppleEvent quit is ignored.

    Returns the PIDs that exited, or [] when the Editor did not take the request (an older unitap package,
    no heartbeat, a modal dialog) so the caller falls back to the AppleEvent/SIGTERM path.
    """
    from .transport import build_request, send_request_to_current_transport

    hb = find_heartbeat(str(project_root))
    if not hb or not check_heartbeat_fresh(hb):
        return []
    try:
        response = send_request_to_current_transport(
            str(project_root), build_request("exit", {}, 5000, False), timeout_s=8,
            fallback_host="127.0.0.1", fallback_port=int(hb.get("port") or 0) or None)
    except Exception:
        return []
    if not (isinstance(response, dict) and response.get("ok")):
        return []
    deadline = time.time() + float(os.environ.get("UNITAP_EDITOR_EXIT_WAIT_SECONDS", "30"))
    while time.time() < deadline:
        try:
            if not list_unity_processes(project_root, strict=True):
                return [p.get("pid") for p in running if p.get("pid")]
        except UnityProcessListError:
            return []
        time.sleep(0.5)
    return []


def do_quit(args, _port=None) -> None:
    project_root = Path(args.project) if getattr(args, "project", None) else None
    if project_root is None:
        print_unitap_response(args, {"ok": False, "error": {"code": "project_not_found", "message": "Specify --project."}})
        return
    # 一覧を取れなかった時に「起動していない」と成功を返すと、Editor が開いたまま残る
    try:
        running = list_unity_processes(project_root, strict=True)
    except UnityProcessListError as ex:
        print_unitap_response(args, {"ok": False, "error": {"code": "process_list_failed", "message": str(ex)}})
        return
    if not running:
        hb_pid = _heartbeat_pid_alive(project_root)
        if hb_pid is not None:
            print_unitap_response(args, {"ok": False, "error": {
                "code": "unity_quit_unconfirmed",
                "message": "No Editor process matched this project, but its heartbeat is fresh and the PID is alive. Check `editors` and retry.",
                "details": {"heartbeatPid": hb_pid},
            }})
            return
        print_unitap_response(args, {"ok": True, "result": {"quit": False, "message": "Unity is not running for this project."}})
        return
    if any("-batchmode" in (proc.get("command") or "").lower().split() for proc in running):
        print_unitap_response(args, {"ok": False, "error": {
            "code": "editor_busy", "message": "Batch mode is running for this project. Editor left running.",
        }})
        return
    if not _wait_compile_before_quit(project_root):
        print_unitap_response(args, {"ok": False, "error": {
            "code": "editor_busy", "message": "Compile/import completion not confirmed. Editor left running.",
        }})
        return
    exited = _ask_editor_exit(project_root, running)
    if exited:
        print(f"Quit Unity for {project_root}: {exited} (EditorApplication.Exit)", file=sys.stderr)
        print_unitap_response(args, {"ok": True, "result": {"quit": True, "pids": exited, "projectPath": str(project_root),
                                                             "how": "editor_exit"}})
        return
    try:
        killed = kill_unity_processes(project_root, strict=True)
        remaining = list_unity_processes(project_root, strict=True)
    except UnityProcessListError as ex:
        print_unitap_response(args, {"ok": False, "error": {"code": "process_list_failed", "message": str(ex)}})
        return
    if remaining:
        print_unitap_response(args, {"ok": False, "error": {
            "code": "unity_quit_failed",
            "message": "Unity for this project is still running.",
            "details": {"remainingPids": [p.get("pid") for p in remaining]},
        }})
        return
    print(f"Quit Unity for {project_root}: {killed}", file=sys.stderr)
    print_unitap_response(args, {"ok": True, "result": {"quit": True, "pids": killed, "projectPath": str(project_root)}})


def do_doctor(args, _port=None) -> None:
    project_root = Path(args.project) if getattr(args, "project", None) else None
    identity = check_cli_identity(project_root)
    package = package_git_state(cli_package_root())
    problems: list[str] = []
    warnings: list[str] = []
    slots = editor_slot_snapshot()
    if slots["currentCount"] > slots["maxEditors"]:
        warnings.append(f"Editor limit exceeded ({slots['currentCount']}/{slots['maxEditors']}).")
    # At the limit is healthy for existing Editors, but another launch will wait.
    warnings.extend(reason for reason in slots["reasons"] if not reason.startswith("Editor limit reached"))
    if project_root is None:
        warnings.append("No Unity project resolved; pass --project to check the project link.")
    elif identity.get("projectPackage") is None:
        warnings.append("The project does not reference com.nilone.unitap in Packages/manifest.json.")
    elif identity.get("matches") is False:
        problems.append(
            f"This CLI ({identity['cliRoot']}) is not the unitap the project loads "
            f"({identity['projectPackage'].get('root')}). Use the project's own wrapper/submodule."
        )
    if package.get("layout") == "submodule" and package.get("matchesPinned") is False:
        problems.append(
            f"Submodule checkout {str(package.get('head'))[:10]} differs from the commit pinned by the parent repo "
            f"{str(package.get('pinned'))[:10]}. Run `git submodule update --init` or commit the new pointer."
        )
    if package.get("layout") == "standalone-clone":
        warnings.append("unitap is a standalone clone, not a submodule pinned by the project repository.")
    if package.get("dirty"):
        warnings.append("unitap has uncommitted changes.")
    if project_root is not None:
        from .clone import assets_missing_meta_in_git

        no_meta = assets_missing_meta_in_git(project_root)
        if no_meta:
            warnings.append(
                f"{len(no_meta)} committed asset(s) have no .meta in git (e.g. {', '.join(no_meta[:3])}): each clone "
                "and mirror gives them its own GUID. Commit the .meta files."
            )
    heartbeat = None
    if project_root is not None:
        hb = find_heartbeat(str(project_root))
        if hb:
            heartbeat = {"fresh": check_heartbeat_fresh(hb), "pid": hb.get("pid"), "unityVersion": hb.get("unityVersion")}
    payload = {
        "ok": not problems,
        "result": {
            "healthy": not problems,
            "problems": problems,
            "warnings": warnings,
            "identity": identity,
            "package": package,
            "heartbeat": heartbeat,
            "editorSlots": slots,
            "python": sys.version.split()[0],
        },
    }
    if problems:
        payload["error"] = {"code": "unitap_doctor_failed", "message": "; ".join(problems)}
    print_unitap_response(args, payload)
