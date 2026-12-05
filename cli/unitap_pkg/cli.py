import argparse
import contextlib
import json
import math
import os
import sys
import time
from pathlib import Path

from .constants import (
    EDITOR_LOG_FALLBACK_COMMANDS,
    CONNECTION_RETRY_MAX,
    LIVENESS_RECONNECT_RETRY_MAX,
)
from .editor_log import (
    find_project_root,
    read_compile_errors,
    summarize_project_editor_activity,
    try_editor_log_fallback,
)
from .editor_lock import (
    EditorOperationBusyError,
    build_editor_lock_metadata,
    command_requires_editor_lock,
    editor_operation_lock,
    get_editor_operation_lock_snapshot,
)
from .heartbeat import check_heartbeat_fresh, find_heartbeat
from .project import ProjectResolutionError, resolve_project_root
from .runtime_diagnostics import classify_unity_unavailability
from .transport import wait_for_connection
from .unity import (
    EditorDialogBlocking, check_known_dialogs, dismiss_known_dialogs_once,
    dismiss_startup_dialogs_async, focus_unity_editor, is_unity_process_running,
    merge_dialog_result,
)
from .execution_history import record_execution_history
from .unicli_bridge import prepare_unicli, register as register_unicli
from .discovery import register as register_discovery
from .session_commands import register as register_session_commands
from .clone import register as register_clone
from .test_runs import register as register_test_runs
from . import remote as remote_pool
from .identity import ALLOW_FOREIGN_ENV, check_cli_identity, foreign_cli_allowed
from .lease import (
    EditorLeasedError,
    clear_play_owner,
    record_play_owner,
    resolve_session_owner,
    touch_lease_if_owned,
    wait_for_foreign_lease,
)
from .commands import (
    do_capture,
    do_capture_editor,
    do_compile_check,
    do_focus,
    do_launch,
    do_play,
    do_sync_command,
    do_wait_fsm,
    do_wait_idle,
    do_wait_result,
    print_unitap_response,
)

# Extension point: loaded if unitap_ext package is available on sys.path
_ext_module = None
try:
    import unitap_ext as _ext_module
except ImportError:
    pass
except Exception as e:
    print(f"Warning: unitap_ext found but failed to load: {e}", file=sys.stderr)


def _print_cli_error(args, code: str, message: str, details: dict | None = None) -> None:
    error_payload = {
        "ok": False,
        "error": {
            "code": code,
            "message": message,
        },
    }
    if details:
        error_payload["error"]["details"] = details
    error_payload = merge_dialog_result(args, error_payload)
    setattr(args, "_last_unitap_response", error_payload)
    if args.json:
        print(json.dumps(error_payload, indent=2, ensure_ascii=False))
    else:
        print(f"Error [{code}]: {message}", file=sys.stderr)


def _is_unity_running_for_project(project_root: Path | None) -> bool:
    if project_root is not None:
        return is_unity_process_running(project_root)
    return is_unity_process_running()


def _known_dialog_dismiss_timeout_seconds(args) -> int:
    override = os.environ.get("UNITAP_DIALOG_DISMISS_TIMEOUT_SECONDS")
    if override:
        try:
            return max(1, int(override))
        except ValueError:
            pass

    timeout_ms = getattr(args, "timeout", None)
    if isinstance(timeout_ms, int) and timeout_ms > 0:
        return max(300, min(3600, int(timeout_ms / 1000) + 300))

    return 1800


def _append_wait_meta(
    args,
    reason: str,
    started_at: float,
    recovered: bool,
    max_retries: int | None = None,
    auto_focus_attempted: bool | None = None,
    auto_focus_succeeded: bool | None = None,
) -> None:
    elapsed = max(0.0, time.time() - started_at)
    meta = getattr(args, "_wait_meta", None)
    if not isinstance(meta, dict):
        meta = {
            "waitedForReconnect": False,
            "waitReconnectSeconds": 0.0,
            "waitReconnectEvents": [],
        }

    events = list(meta.get("waitReconnectEvents", []))
    event = {
        "reason": reason,
        "elapsedSeconds": round(elapsed, 3),
        "recovered": bool(recovered),
    }
    if max_retries is not None:
        event["maxRetries"] = int(max_retries)
    if auto_focus_attempted is not None:
        event["autoFocusAttempted"] = bool(auto_focus_attempted)
    if auto_focus_succeeded is not None:
        event["autoFocusSucceeded"] = bool(auto_focus_succeeded)
    events.append(event)

    total = float(meta.get("waitReconnectSeconds", 0.0)) + elapsed
    meta["waitedForReconnect"] = True
    meta["waitReconnectSeconds"] = round(total, 3)
    meta["waitReconnectEvents"] = events
    meta["waitReconnectReason"] = reason
    meta["waitReconnectRecovered"] = bool(recovered)
    meta["waitReconnectEventCount"] = len(events)
    if auto_focus_attempted is not None:
        meta["waitReconnectAutoFocusAttempted"] = bool(
            meta.get("waitReconnectAutoFocusAttempted", False) or auto_focus_attempted
        )
    if auto_focus_succeeded is not None:
        meta["waitReconnectAutoFocusSucceeded"] = bool(
            meta.get("waitReconnectAutoFocusSucceeded", False) or auto_focus_succeeded
        )

    setattr(args, "_wait_meta", meta)


def _print_unity_unavailability(args, process_running: bool, *, state: str | None = None) -> None:
    diagnosis = classify_unity_unavailability(
        process_running,
        summarize_project_editor_activity(getattr(args, "project", None)),
        state=state,
    )
    details = dict(diagnosis.get("details") or {})
    if getattr(args, "project", None):
        details.setdefault("projectPath", args.project)
    _print_cli_error(args, diagnosis["code"], diagnosis["message"], details or None)


def _record_command_history(args, started_at: float) -> None:
    if bool(getattr(args, "_skip_history", False)):
        return
    record_execution_history(
        project_path=getattr(args, "project", None),
        args=args,
        response=getattr(args, "_last_unitap_response", None),
        started_at_epoch=started_at,
        completed_at_epoch=time.time(),
        exit_code=getattr(args, "_command_exit_code", None),
    )


def _should_skip_tool_exec_history(args) -> bool:
    if os.environ.get("UNITAP_HISTORY_INCLUDE_POLLING"):
        return False

    if getattr(args, "tool", None) != "run_automate_test":
        return False

    try:
        params = json.loads(getattr(args, "params", "{}"))
    except (TypeError, json.JSONDecodeError):
        return False
    if not isinstance(params, dict):
        return False

    return params.get("action") in {"status", "ready"}


def _should_skip_polling_history(args) -> bool:
    if os.environ.get("UNITAP_HISTORY_INCLUDE_POLLING"):
        return False
    return getattr(args, "command", None) in {"status", "heartbeat"}


# project 未指定でも動く (実行中 Editor からの推測もしない) コマンド
_PROJECT_OPTIONAL_COMMANDS = ("commands", "describe", "editors", "doctor", "test_runs", "hosts", "remote")
# CLI と対象プロジェクトの unitap コピーの一致確認を省くコマンド (診断・探索用)
_IDENTITY_CHECK_EXEMPT_COMMANDS = ("commands", "describe", "editors", "doctor", "test_runs", "hosts", "remote")
# Unity のダイアログ監視 (osascript) を起動しないコマンド
_NO_DIALOG_WATCH_COMMANDS = (
    "focus", "unicli", "exec", "eval", "commands", "describe", "editors", "lease", "clone", "quit", "doctor", "dismiss_dialogs",
    "test_runs", "hosts", "remote",
)


def _enforce_session_lease(args, project_root: Path, started_at: float) -> None:
    """他セッションが lease を持つ間は排他コマンドを待たせる (または editor_leased で失敗)。"""
    if getattr(args, "ignore_lease", False):
        return
    owner = resolve_session_owner()
    try:
        waited = wait_for_foreign_lease(
            project_root,
            owner,
            wait=bool(args.wait_lock),
            timeout_s=float(args.lock_timeout),
        )
    except EditorLeasedError as ex:
        setattr(args, "_lease_wait_ms", round(float(ex.details.get("waitedSeconds", 0)) * 1000))
        _print_cli_error(args, ex.code, ex.message, ex.details)
        setattr(args, "_command_exit_code", 1)
        _record_command_history(args, started_at)
        sys.exit(1)
    if waited >= 1.0:
        print(f"[unitap] waited {waited:.0f}s for another session's Editor lease", file=sys.stderr)
    setattr(args, "_lease_wait_ms", int(waited * 1000))
    touch_lease_if_owned(project_root, owner)


def _update_play_owner(args, project_root: Path | None) -> None:
    if project_root is None:
        return
    command = getattr(args, "command", None)
    if command == "play":
        record_play_owner(project_root, resolve_session_owner())
    elif command in ("stop", "quit"):
        clear_play_owner(project_root)
    elif command == "launch":
        response = getattr(args, "_last_unitap_response", None)
        if isinstance(response, dict) and response.get("launched"):
            clear_play_owner(project_root)


def build_parser():
    """Build the same parser for execution, help and agent discovery."""
    parser = argparse.ArgumentParser(description="Unitap - Unity Editor control CLI")
    parser.add_argument("--project", help="Unity project path", default=None)
    parser.add_argument("--json", action="store_true", help="Output raw JSON")
    parser.add_argument(
        "--brief",
        action="store_true",
        help="Implies --json: print one line with ok, the error and the result's plain fields only "
             "(no long lists); progress stays on stderr",
    )
    parser.add_argument(
        "--wait-lock",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Wait for the editor operation lock (default: enabled; use --no-wait-lock to fail immediately)",
    )
    parser.add_argument(
        "--lock-timeout",
        type=float,
        default=30.0,
        help="Maximum seconds to wait for each lock/lease (default: 30; increase explicitly for a planned wait)",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Where to run: auto (a pool Mac with room, see `hosts`), local, or a name from ~/.unitap/hosts.json. "
        "Default: $UNITAP_HOST, else auto inside Claude Code/Codex sessions when hosts.json exists, else local",
    )
    parser.add_argument(
        "--ignore-lease",
        action="store_true",
        help="Run exclusive commands even while another session holds this project's Editor lease",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # --- Core commands ---
    subparsers.add_parser("status", help="Read Editor play/compile/update state")
    p_play = subparsers.add_parser("play", help="Enter Play Mode, optionally wait for FSM state and capture")
    p_play.add_argument("--wait-idle-first", action="store_true", help="Run wait_idle before sending play")
    p_play.add_argument("--idle-timeout", type=int, default=30000, help="Timeout for --wait-idle-first in ms")
    p_play.add_argument(
        "--wait-idle-required",
        action="store_true",
        help="Treat wait_idle timeout as error when used with --wait-idle-first",
    )
    p_play.add_argument("--wait-fsm-gameobject", default=None, help="Target GameObject path for FSM wait")
    p_play.add_argument("--wait-fsm-name", default=None, help="FSM name for wait")
    p_play.add_argument("--wait-fsm-state", default=None, help="Target FSM state to wait for")
    p_play.add_argument("--wait-fsm-timeout", type=float, default=20.0, help="FSM wait timeout in seconds")
    p_play.add_argument("--wait-fsm-poll", type=float, default=0.2, help="FSM poll interval in seconds")
    p_play.add_argument("--wait-fsm-required", action="store_true", help="Fail when FSM wait times out")
    p_play.add_argument("--capture-output", default=None, help="Capture GameView to path after play")
    p_play.add_argument("--capture-supersize", type=int, default=1, help="Capture resolution multiplier")
    subparsers.add_parser("stop", help="Exit Play Mode")

    p_menu = subparsers.add_parser("execute_menu", help="Execute a Unity menu item by menuPath")
    p_menu.add_argument("--menuPath", required=True)
    p_menu.add_argument("--timeout-ms", type=int, default=180000, help="Request timeout in ms")
    p_menu.add_argument(
        "--allow-repeat",
        action="store_true",
        help="Run a QA menu again although the project is unchanged since its last run "
             "(only when that run ended without a result)",
    )

    subparsers.add_parser("refresh", help="Refresh the AssetDatabase")

    p_reimport = subparsers.add_parser(
        "reimport",
        help="Re-import specific assets/folders (lighter than Reimport All).",
    )
    p_reimport.add_argument(
        "--paths",
        required=True,
        nargs="+",
        help="One or more asset paths (Assets/... or absolute under project root, folder ok).",
    )
    p_reimport.add_argument(
        "--no-recursive",
        dest="recursive",
        action="store_false",
        default=True,
        help="When the path is a folder, do not recurse into subassets (default: recurse).",
    )

    subparsers.add_parser("focus", help="Bring Unity Editor to front")

    p_idle = subparsers.add_parser("wait_idle", help="Wait for compilation and asset imports to finish")
    p_idle.add_argument("--timeout", type=int, default=30000)
    p_idle.set_defaults(auto_focus_on_stall=True)
    p_idle.add_argument(
        "--auto-focus-on-stall",
        dest="auto_focus_on_stall",
        action="store_true",
        help="Try focusing Unity when wait_idle appears stalled (default: enabled)",
    )
    p_idle.add_argument(
        "--no-auto-focus-on-stall",
        dest="auto_focus_on_stall",
        action="store_false",
        help="Disable auto focus recovery for wait_idle stall handling",
    )
    p_idle.add_argument(
        "--stall-focus-interval-ms",
        type=int,
        default=6000,
        help="Minimum interval between focus attempts while waiting for reconnect (ms)",
    )

    p_wait_fsm = subparsers.add_parser("wait_fsm", help="Wait until FSM reaches target state")
    p_wait_fsm.add_argument("--gameObject", required=True, help="Target GameObject path")
    p_wait_fsm.add_argument("--fsmName", required=True, help="FSM name")
    p_wait_fsm.add_argument("--state", required=True, help="Target state name")
    p_wait_fsm.add_argument("--timeout", type=float, default=20.0, help="Timeout in seconds")
    p_wait_fsm.add_argument("--poll-interval", type=float, default=0.2, help="Poll interval in seconds")

    p_wait_result = subparsers.add_parser(
        "wait_result",
        help="Wait for a QA script's done/fail file; stop early on console errors, Play Mode exit or stale progress",
    )
    p_wait_result.add_argument("--done", default=None, help="File the script writes when it finished")
    p_wait_result.add_argument("--run-dir", default=None, help="QA run folder: fills --done/--fail/--progress with its done.txt/failure.txt/progress.txt")
    p_wait_result.add_argument("--fail", default=None, help="File the script writes on failure (its text is returned)")
    p_wait_result.add_argument("--progress", default=None, help="File the script appends to while it runs")
    p_wait_result.add_argument("--after", type=float, default=None, help="Only accept markers modified at/after this Unix timestamp; record it before starting QA")
    p_wait_result.add_argument("--start-timeout", type=float, default=0, help="Fail if no fresh progress appears within this many seconds (requires --after and --progress)")
    p_wait_result.add_argument("--stall", type=float, default=0, help="Fail when --progress is not updated for this many seconds")
    p_wait_result.add_argument("--require-playing", action="store_true", help="Fail as soon as Play Mode is not running")
    p_wait_result.add_argument("--ignore-errors", action="store_true", help="Do not stop on new console errors/exceptions")
    p_wait_result.add_argument("--timeout", type=float, default=300.0, help="Last-resort timeout in seconds")
    p_wait_result.add_argument("--poll-interval", type=float, default=2.0, help="Poll interval in seconds")

    p_console = subparsers.add_parser("read_console", help="Read and filter captured Unity console messages")
    p_console.add_argument("--type", default=None, help="error|warning|log")
    p_console.add_argument("--limit", type=int, default=200)
    p_console.add_argument("--since-last-clear", action="store_true",
                           help="Only include logs recorded after the last clear_console")
    p_console.add_argument("--since", default=None,
                           help="Only include logs since ISO8601 timestamp (e.g. 2026-02-15T00:00:00Z)")

    subparsers.add_parser("clear_console", help="Clear captured console messages")
    subparsers.add_parser("cancel", help="Request cancellation of the current Unitap async job")
    subparsers.add_parser("tool_list", help="Discover registered project tools and their parameter schemas")

    p_exec = subparsers.add_parser("tool_exec", help="Execute a project tool with JSON parameters and optional polling")
    p_exec.add_argument("--tool", required=True)
    p_exec.add_argument("--params", default="{}", help="JSON params")
    p_exec.add_argument("--timeout-ms", type=int, default=30000, help="Request timeout in ms")
    p_exec.add_argument(
        "--history",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Record this tool_exec in execution history. Status polling is skipped by default.",
    )
    p_exec.add_argument(
        "--wait",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "When the tool returns _mcp_status=pending, poll action=status until completion. "
            "Defaults to enabled for run_automate_test; use --no-wait to fire and forget."
        ),
    )
    p_exec.add_argument(
        "--wait-timeout",
        type=int,
        default=1800,
        help="Total seconds to wait for pending tool completion (default: 1800).",
    )
    p_exec.add_argument(
        "--wait-poll-interval",
        type=float,
        default=0.0,
        help="Override poll interval in seconds (0 = use _mcp_poll_interval from response, min 0.5).",
    )

    p_compile = subparsers.add_parser("compile_check", help="Compile and check for errors")
    p_compile.add_argument("--timeout", type=int, default=90000, help="Timeout in ms")
    p_compile.add_argument("--max-retries", type=int, default=3, dest="max_retries",
                           help="Max retries when timed out while still compiling (default: 3)")
    p_compile.add_argument(
        "--stop-foreign-play",
        action="store_true",
        help="Stop Play Mode even when another session started it (default: fail with play_mode_in_use)",
    )
    p_compile.set_defaults(focus_unity=True, auto_focus_on_stall=True)
    p_compile.add_argument(
        "--focus-unity",
        dest="focus_unity",
        action="store_true",
        help="Focus Unity before compile_check and retry once on timeout while compiling (default: enabled)",
    )
    p_compile.add_argument(
        "--no-focus-unity",
        dest="focus_unity",
        action="store_false",
        help="Disable Unity focusing during compile_check",
    )
    p_compile.add_argument(
        "--focus-wait-ms",
        type=int,
        default=350,
        help="Wait after focusing Unity (ms)",
    )
    p_compile.add_argument(
        "--auto-focus-on-stall",
        dest="auto_focus_on_stall",
        action="store_true",
        help="Try focusing Unity when compile_check appears stalled (default: enabled)",
    )
    p_compile.add_argument(
        "--no-auto-focus-on-stall",
        dest="auto_focus_on_stall",
        action="store_false",
        help="Disable auto focus recovery for compile_check stall handling",
    )
    p_compile.add_argument(
        "--stall-focus-interval-ms",
        type=int,
        default=6000,
        help="Minimum interval between focus attempts while waiting for reconnect (ms)",
    )

    p_save = subparsers.add_parser("save_scene", help="Save current or all scenes")
    p_save.add_argument("--all", action="store_true", help="Save all open scenes")

    subparsers.add_parser("undo", help="Undo last action")
    subparsers.add_parser("redo", help="Redo last undone action")

    subparsers.add_parser("diagnose", help="Diagnose editor issues")

    p_capture = subparsers.add_parser("capture", help="Capture GameView screenshot")
    p_capture.add_argument("--output", default="/tmp/unity_gameview.png", help="Output file path")
    p_capture.add_argument("--superSize", type=int, default=1, help="Resolution multiplier (1-4)")
    p_capture.add_argument("--timeout", type=float, default=10.0, help="File write timeout in seconds")

    p_capture_editor = subparsers.add_parser("capture_editor", help="Capture an EditorWindow screenshot")
    p_capture_editor.add_argument("--output", default="/tmp/unity_editor_window.png", help="Output file path")
    p_capture_editor.add_argument("--window", default=None,
                                  help="Window title/type hint (e.g. Inspector, PlayMaker Editor)")
    p_capture_editor.add_argument("--window-title", default=None,
                                  help="Window title substring filter")
    p_capture_editor.add_argument("--window-type", default=None,
                                  help="EditorWindow type name/full name filter")
    p_capture_editor.add_argument("--index", type=int, default=0,
                                  help="Match index when multiple windows are found")
    p_capture_editor.add_argument("--menu-path", default=None,
                                  help="MenuItem path to open the window when not found")
    p_capture_editor.add_argument("--no-focus", action="store_true",
                                  help="Do not focus the target window before capture")
    p_capture_editor.add_argument("--no-open", action="store_true",
                                  help="Do not auto-open windowType when not found")

    subparsers.add_parser("heartbeat", help="Show heartbeat info")

    p_launch = subparsers.add_parser("launch", help="Launch Unity Editor")
    p_launch.add_argument("--no-kill", action="store_true", help="Don't kill this project's existing Unity process")
    p_launch.add_argument(
        "--kill-project-only",
        action="store_true",
        help="(deprecated) Default behavior now: only this project's Unity is terminated",
    )
    p_launch.add_argument(
        "--kill-all",
        action="store_true",
        help="Also terminate Unity Editors of OTHER projects (may break other sessions; opt-in only)",
    )
    p_launch.add_argument(
        "--restart",
        action="store_true",
        help="Restart Unity only when needed (stale/frozen heartbeat or a different Unity version than ProjectVersion.txt)",
    )
    p_launch.add_argument("--force-restart", action="store_true", help="With --restart: restart even when Unity is healthy")
    p_launch.add_argument(
        "--ignore-compiler-errors",
        action="store_true",
        help="(deprecated) -ignoreCompilerErrors はデフォルトで付与される. 互換用に残置",
    )
    p_launch.add_argument(
        "--no-ignore-compiler-errors",
        action="store_true",
        help="-ignoreCompilerErrors と Safe Mode 自動 Ignore を無効化する",
    )
    p_launch.add_argument("--no-wait", action="store_true", help="Don't wait for startup confirmation")
    p_launch.add_argument("--wait-timeout", type=int, default=180, help="Startup wait timeout in seconds")
    p_launch.add_argument("--wait-slot-timeout", type=float, default=1800, help="Wait for a machine-wide Editor/memory slot in seconds (default: 1800)")
    p_launch.add_argument("--no-wait-slot", action="store_true", help="Fail immediately if the Editor count or memory guard blocks startup")

    subparsers.add_parser("dismiss_dialogs", help="Scan all Editors once and dismiss known native dialogs (macOS)")

    # --- Dispatch table ---
    dispatch_table = {
        "launch": lambda args, port: do_launch(args),
        "focus": lambda args, port: do_focus(args),
        "wait_idle": do_wait_idle,
        "wait_fsm": do_wait_fsm,
        "wait_result": do_wait_result,
        "play": do_play,
        "compile_check": do_compile_check,
        "capture": do_capture,
        "capture_editor": do_capture_editor,
    }

    register_unicli(subparsers, dispatch_table)
    register_session_commands(subparsers, dispatch_table)
    register_clone(subparsers, dispatch_table)
    register_test_runs(subparsers, dispatch_table)
    remote_pool.register(subparsers, dispatch_table)

    # --- Extension registration ---
    if _ext_module and hasattr(_ext_module, "register"):
        try:
            _ext_module.register(subparsers, dispatch_table)
        except Exception as e:
            print(f"Warning: unitap_ext.register() failed: {e}", file=sys.stderr)

    register_discovery(subparsers, dispatch_table, parser)
    return parser, dispatch_table


_BRIEF_TEXT_LIMIT = 400
_BRIEF_LIST_LIMIT = 10


def _brief_value(value):
    if isinstance(value, str):
        return value if len(value) <= _BRIEF_TEXT_LIMIT else value[:_BRIEF_TEXT_LIMIT] + "…"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list) and all(isinstance(v, (str, int, float, bool)) for v in value):
        shown = [_brief_value(v) for v in value[:_BRIEF_LIST_LIMIT]]
        return shown + ([f"…{len(value) - _BRIEF_LIST_LIMIT} more"] if len(value) > _BRIEF_LIST_LIMIT else [])
    if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
        # e.g. `editors`: one flat row per item, plain fields only
        rows = [{k: (v[:120] + "…" if isinstance(v, str) and len(v) > 120 else v) for k, v in item.items()
                 if isinstance(v, (str, int, float, bool))} for item in value[:_BRIEF_LIST_LIMIT]]
        return rows + ([f"…{len(value) - _BRIEF_LIST_LIMIT} more"] if len(value) > _BRIEF_LIST_LIMIT else [])
    return _OMIT


_OMIT = object()


def brief_payload(data):
    """One-line digest of a unitap JSON response: agents piped --json into tail or python 3,000+ times."""
    if not isinstance(data, dict):
        return data
    out = {}
    for key, value in data.items():
        if key == "result" and isinstance(value, dict):
            plain = {k: _brief_value(v) for k, v in value.items()}
            out[key] = {k: v for k, v in plain.items() if v is not _OMIT}
            omitted = sorted(k for k, v in plain.items() if v is _OMIT)
            if omitted:
                out[key]["omitted"] = omitted
        elif key == "error" and isinstance(value, dict):
            error = {k: value.get(k) for k in ("code", "message") if value.get(k) is not None}
            details = value.get("details") if isinstance(value.get("details"), dict) else {}
            for k in ("hint", "override", "didYouMean"):
                if details.get(k) is not None:
                    error[k] = _brief_value(details[k])
            out[key] = error
        elif key == "remote" and isinstance(value, dict):
            out[key] = {k: _brief_value(v) for k, v in value.items()
                        if k in ("host", "label", "pulled", "notPulled", "wroteBack", "writeBackConflicts")}
        else:
            brief = _brief_value(value)
            if brief is not _OMIT:
                out[key] = brief
    return out


def _fill_wait_result_args(args) -> list[str]:
    """Fill what a wait_result call left out instead of refusing it (7 refusals in the history, 11/20-12/05)."""
    notes = []
    run_dir = getattr(args, "run_dir", None)
    if run_dir:
        for name, file in (("done", "done.txt"), ("fail", "failure.txt"), ("progress", "progress.txt")):
            if not getattr(args, name):
                setattr(args, name, os.path.join(run_dir, file))
    if (args.stall or args.start_timeout) and not args.progress and args.done:
        sibling = os.path.join(os.path.dirname(os.path.abspath(args.done)), "progress.txt")
        if os.path.exists(sibling):
            args.progress = sibling
            notes.append(f"--progress {sibling} (next to --done)")
        else:
            if args.stall:
                notes.append("--stall ignored: no --progress file")
            if args.start_timeout:
                notes.append("--start-timeout ignored: no --progress file")
            args.stall = args.start_timeout = 0
    if args.start_timeout and args.after is None:
        args.after = time.time()
        notes.append(f"--after {args.after:.0f} (now)")
    return notes


def main():
    if "--brief" in sys.argv[1:]:
        _main_brief()
        return
    _main_with_dialog_guard()


def _main_brief():
    """Run with --json and print the digest of whatever JSON the command wrote."""
    import io

    # Accepted anywhere (also after the subcommand); the command itself runs as plain --json.
    sys.argv = [sys.argv[0], "--json", *[a for a in sys.argv[1:] if a not in ("--brief", "--json")]]
    buffer = io.StringIO()
    real_stdout = sys.stdout
    try:
        with contextlib.redirect_stdout(buffer):
            _main_with_dialog_guard()
    finally:
        text = buffer.getvalue()
        try:
            digest = json.dumps(brief_payload(json.loads(text)), ensure_ascii=False)
        except ValueError:
            digest = text.rstrip("\n")
        if digest:
            print(digest, file=real_stdout, flush=True)


def _main_with_dialog_guard():
    try:
        _main()
    except EditorDialogBlocking as ex:
        args = ex.args_namespace
        setattr(args, "_command_exit_code", 1)
        setattr(args, "_last_unitap_response", ex.response)
        print(json.dumps(ex.response, indent=2, ensure_ascii=False))
        _record_command_history(args, getattr(args, "_command_started_at", time.time()))
        sys.exit(1)


def _main():
    parser, dispatch_table = build_parser()
    args = parser.parse_args()
    setattr(args, "_last_unitap_response", None)
    setattr(args, "_command_exit_code", None)
    command_started_at = time.time()
    args._command_started_at = command_started_at

    if args.command == "dismiss_dialogs":
        result = dismiss_known_dialogs_once()
        print_unitap_response(args, {"ok": result.get("ok", True), "result": result,
                                     **({"error": result["error"]} if "error" in result else {})})
        return

    if args.command == "tool_exec":
        if getattr(args, "history", None) is False:
            setattr(args, "_skip_history", True)
        elif getattr(args, "history", None) is None and _should_skip_tool_exec_history(args):
            setattr(args, "_skip_history", True)
    elif _should_skip_polling_history(args):
        setattr(args, "_skip_history", True)

    # --- Validation ---
    if args.command == "read_console" and args.since_last_clear and args.since:
        print("Error: --since-last-clear and --since cannot be used together", file=sys.stderr)
        sys.exit(1)

    if args.command == "tool_exec" and args.timeout_ms <= 0:
        print("Error: --timeout-ms must be > 0", file=sys.stderr)
        sys.exit(1)
    if args.command == "execute_menu" and args.timeout_ms <= 0:
        _print_cli_error(args, "invalid_timeout", "--timeout-ms must be > 0")
        sys.exit(1)
    if args.command == "launch" and args.force_restart and not args.restart:
        _print_cli_error(args, "invalid_launch_args", "--force-restart requires --restart")
        sys.exit(1)

    if args.command == "play":
        if args.idle_timeout < 0:
            print("Error: --idle-timeout must be >= 0", file=sys.stderr)
            sys.exit(1)
        if args.wait_fsm_timeout <= 0:
            print("Error: --wait-fsm-timeout must be > 0", file=sys.stderr)
            sys.exit(1)
        if args.wait_fsm_poll <= 0:
            print("Error: --wait-fsm-poll must be > 0", file=sys.stderr)
            sys.exit(1)
        if args.capture_supersize < 1:
            print("Error: --capture-supersize must be >= 1", file=sys.stderr)
            sys.exit(1)
        fsm_wait_values = [args.wait_fsm_gameobject, args.wait_fsm_name, args.wait_fsm_state]
        if any(v is not None for v in fsm_wait_values) and not all(v is not None for v in fsm_wait_values):
            print(
                "Error: --wait-fsm-gameobject, --wait-fsm-name, and --wait-fsm-state must all be specified together",
                file=sys.stderr,
            )
            sys.exit(1)

    if args.command == "wait_fsm":
        if args.timeout <= 0:
            print("Error: --timeout must be > 0", file=sys.stderr)
            sys.exit(1)
        if args.poll_interval <= 0:
            print("Error: --poll-interval must be > 0", file=sys.stderr)
            sys.exit(1)

    if args.command in ("wait_idle", "compile_check"):
        if args.timeout <= 0:
            _print_cli_error(args, "invalid_timeout", "--timeout must be > 0")
            sys.exit(1)
        if (
            args.command == "wait_idle"
            and args.timeout < 1000
            and not os.environ.get("UNITAP_ALLOW_SUBSECOND_WAIT_IDLE")
        ):
            _print_cli_error(
                args,
                "invalid_timeout_unit",
                "wait_idle --timeout はミリ秒です。秒指定のつもりなら 30000 のように指定してください。",
                {"timeoutMs": args.timeout},
            )
            sys.exit(1)
        if args.stall_focus_interval_ms < 0:
            _print_cli_error(args, "invalid_stall_focus_interval", "--stall-focus-interval-ms must be >= 0")
            sys.exit(1)
    if args.command == "wait_result":
        for name in ("timeout", "poll_interval", "stall", "start_timeout"):
            value = getattr(args, name)
            if not math.isfinite(value) or (value <= 0 if name in ("timeout", "poll_interval") else value < 0):
                _print_cli_error(args, "invalid_wait_result_args", f"--{name.replace('_', '-')} must be finite and "
                                 + ("> 0" if name in ("timeout", "poll_interval") else ">= 0"))
                sys.exit(1)
        if args.after is not None and (not math.isfinite(args.after) or not 0 <= args.after <= 253402300799):
            _print_cli_error(args, "invalid_wait_result_args", "--after must be a valid nonnegative Unix timestamp")
            sys.exit(1)
        notes = _fill_wait_result_args(args)
        if not args.done:
            _print_cli_error(args, "invalid_wait_result_args", "wait_result needs --done <file> or --run-dir <QA run folder>")
            sys.exit(1)
        for note in notes:
            print(f"[unitap] wait_result: {note}", file=sys.stderr)
        args._wait_result_notes = notes
    if not math.isfinite(args.lock_timeout) or args.lock_timeout <= 0:
        print("Error: --lock-timeout must be > 0", file=sys.stderr)
        sys.exit(1)

    try:
        resolved_project = resolve_project_root(
            args.project,
            allow_process_discovery=args.command not in _PROJECT_OPTIONAL_COMMANDS,
        )
    except ProjectResolutionError as ex:
        _print_cli_error(args, ex.code, ex.message, ex.details)
        sys.exit(1)

    if resolved_project:
        args.project = str(resolved_project)

    if args.command not in _IDENTITY_CHECK_EXEMPT_COMMANDS and not foreign_cli_allowed():
        identity = check_cli_identity(resolved_project)
        if identity.get("matches") is False:
            # Agents pointing another checkout's scripts/unitap at a clone hit this ~27 times (2026-11-20..12-05)
            # and always reran with the clone's own copy; run it for them.
            own_root = (identity.get("projectPackage") or {}).get("root")
            own_entry = Path(own_root) / "cli" / "unitap.py" if own_root else None
            if own_entry is not None and own_entry.is_file() and not os.environ.get("UNITAP_REEXEC_FROM"):
                print(f"[unitap] running the project's own unitap: {own_entry}", file=sys.stderr, flush=True)
                import subprocess

                # A child, not exec: an older copy may not know newer options (--brief is already applied here).
                child = subprocess.run(
                    [sys.executable, str(own_entry), *sys.argv[1:]],
                    stdout=subprocess.PIPE, text=True,
                    env={**os.environ, "UNITAP_REEXEC_FROM": str(identity.get("cliRoot"))},
                )
                sys.stdout.write(child.stdout)
                sys.stdout.flush()
                sys.exit(child.returncode)
            _print_cli_error(
                args,
                "unitap_copy_mismatch",
                "This unitap CLI is not the copy the project's Unity loads. Use the project's own unitap "
                "(its submodule / wrapper) so the CLI and Editor code match.",
                {
                    "cliRoot": identity.get("cliRoot"),
                    "projectPackage": identity.get("projectPackage"),
                    "override": f"{ALLOW_FOREIGN_ENV}=1",
                },
            )
            sys.exit(1)

    # Run on another Mac of the pool when this one is busy (or the session is already placed there).
    if resolved_project is not None:
        try:
            placement = remote_pool.decide(args, resolved_project)
            if placement is not None:
                code = remote_pool.forward(args, placement, resolved_project)
                setattr(args, "_command_exit_code", code)
                sys.exit(code)
        except remote_pool.RemoteError as ex:
            _print_cli_error(args, ex.code, ex.message, ex.details)
            setattr(args, "_command_exit_code", 1)
            sys.exit(1)

    # Missing external backends cannot use the Editor. Report before any lease/lock wait.
    if args.command in ("unicli", "exec", "eval"):
        _, failure = prepare_unicli(args.project, args.operation, args.unicli_args, args.timeout_ms)
        if failure is not None:
            error = failure["error"]
            _print_cli_error(args, error["code"], error["message"], error.get("details"))
            setattr(args, "_command_exit_code", 1)
            _record_command_history(args, command_started_at)
            sys.exit(1)

    # Unity may show native modal dialogs while compiling, refreshing, or
    # reloading scenes. Keep the known-dialog dismisser alive around editor
    # commands, not only immediately after launching Unity.
    if args.command not in _NO_DIALOG_WATCH_COMMANDS:
        dismiss_startup_dialogs_async(timeout_seconds=_known_dialog_dismiss_timeout_seconds(args))

    lock_context = contextlib.nullcontext()
    if command_requires_editor_lock(args):
        if resolved_project is None:
            _print_cli_error(
                args,
                "project_not_found",
                "Unity project not found for editor operation lock.",
                {"command": args.command},
            )
            sys.exit(1)
        metadata = build_editor_lock_metadata(args, resolved_project)
        setattr(args, "_lock_metadata", metadata)
        lock_context = editor_operation_lock(
            resolved_project,
            metadata,
            wait=bool(args.wait_lock),
            timeout_s=float(args.lock_timeout),
        )
        _enforce_session_lease(args, resolved_project, command_started_at)

    # Commands that don't need heartbeat
    if args.command == "launch":
        # 複数 session から同時に launch --restart が飛んでくると、デフォルトの
        # --wait-lock のせいで「前の launch を待ってからまた
        # kill→relaunch」と再起動ループになる。launch だけは wait=False で扱い、
        # 既に launch 中ならその場で alreadyRestarting を返してスキップする。
        def _emit_already_restarting(holder: dict | None) -> None:
            payload = {
                "ok": True,
                "launched": False,
                "alreadyRestarting": True,
                "message": "Unity launch is already in progress for this project. Skipped to avoid concurrent restarts.",
                "projectPath": str(resolved_project) if resolved_project else None,
                "holder": holder,
            }
            setattr(args, "_last_unitap_response", payload)
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            setattr(args, "_command_exit_code", 0)
            _record_command_history(args, command_started_at)

        if resolved_project is not None:
            pre_snapshot = get_editor_operation_lock_snapshot(resolved_project)
            if pre_snapshot and pre_snapshot.get("held"):
                pre_holder = pre_snapshot.get("holder") or {}
                if pre_holder.get("command") == "launch":
                    _emit_already_restarting(pre_holder)
                    return

        if resolved_project is not None:
            launch_metadata = build_editor_lock_metadata(args, resolved_project)
            setattr(args, "_lock_metadata", launch_metadata)
            launch_lock_context = editor_operation_lock(
                resolved_project,
                launch_metadata,
                wait=False,
                timeout_s=0.0,
            )
        else:
            launch_lock_context = contextlib.nullcontext()

        try:
            with launch_lock_context:
                dispatch_table["launch"](args, None)
            setattr(args, "_command_exit_code", 0)
            _update_play_owner(args, resolved_project)
        except EditorOperationBusyError as ex:
            details = ex.details if isinstance(ex.details, dict) else {}
            busy_holder = details.get("holder") if isinstance(details, dict) else None
            if isinstance(busy_holder, dict) and busy_holder.get("command") == "launch":
                _emit_already_restarting(busy_holder)
                return
            _print_cli_error(args, ex.code, ex.message, ex.details)
            setattr(args, "_command_exit_code", 1)
            _record_command_history(args, command_started_at)
            sys.exit(1)
        _record_command_history(args, command_started_at)
        return

    if args.command == "focus":
        dispatch_table["focus"](args, None)
        setattr(args, "_command_exit_code", 0)
        _record_command_history(args, command_started_at)
        return

    if getattr(args, "_skip_heartbeat", False):
        handler = dispatch_table.get(args.command)
        if handler is None:
            _print_cli_error(args, "unknown_command", f"Unknown command: {args.command}")
            setattr(args, "_command_exit_code", 1)
            _record_command_history(args, command_started_at)
            sys.exit(1)
        try:
            with lock_context:
                handler(args, None)
            setattr(args, "_command_exit_code", 0)
            _update_play_owner(args, resolved_project)
        except EditorOperationBusyError as ex:
            _print_cli_error(args, ex.code, ex.message, ex.details)
            setattr(args, "_command_exit_code", 1)
            _record_command_history(args, command_started_at)
            sys.exit(1)
        except SystemExit as ex:
            code = ex.code if isinstance(ex.code, int) else (0 if ex.code is None else 1)
            setattr(args, "_command_exit_code", code)
            _record_command_history(args, command_started_at)
            raise
        _record_command_history(args, command_started_at)
        return

    # --- Pre-heartbeat hooks (extensions can add watchdog recovery here) ---
    pre_heartbeat_hook = None
    if _ext_module and hasattr(_ext_module, "pre_heartbeat_hook"):
        pre_heartbeat_hook = _ext_module.pre_heartbeat_hook

    # Heartbeat check
    heartbeat = find_heartbeat(args.project)
    if not heartbeat or not check_heartbeat_fresh(heartbeat) or heartbeat.get("isCompiling"):
        check_known_dialogs(args)
    project_root = find_project_root(args.project)

    if not heartbeat:
        if pre_heartbeat_hook:
            heartbeat = pre_heartbeat_hook(args, project_root)

        process_running = _is_unity_running_for_project(project_root)
        if not heartbeat and process_running:
            print("Unity process detected but heartbeat is missing, waiting for Unitap reconnect...", file=sys.stderr)
            reconnect_started_at = time.time()
            heartbeat = wait_for_connection(
                args.project,
                max_retries=LIVENESS_RECONNECT_RETRY_MAX,
                require_tcp=True,
                on_dialog_check=lambda: check_known_dialogs(args),
            )
            _append_wait_meta(
                args,
                reason="missing_heartbeat_reconnect",
                started_at=reconnect_started_at,
                recovered=bool(heartbeat),
                max_retries=LIVENESS_RECONNECT_RETRY_MAX,
            )

        if heartbeat:
            pass
        elif try_editor_log_fallback(args, "heartbeat not found"):
            return
        elif process_running:
            _print_unity_unavailability(args, True, state="missing_heartbeat")
            sys.exit(1)
        else:
            _print_unity_unavailability(args, False, state="missing_heartbeat")
            sys.exit(1)

    if args.command == "heartbeat":
        fresh = check_heartbeat_fresh(heartbeat)
        heartbeat["fresh"] = fresh
        compile_errors = read_compile_errors(args.project)
        if compile_errors:
            error_entries = [e for e in compile_errors if e.get("level") == "error"]
            if error_entries:
                heartbeat["compileErrors"] = error_entries
                heartbeat["compileErrorCount"] = len(error_entries)
        heartbeat = merge_dialog_result(args, heartbeat)
        setattr(args, "_last_unitap_response", {"ok": True, "result": heartbeat})
        setattr(args, "_command_exit_code", 0 if fresh else 1)
        print(json.dumps(heartbeat, indent=2))
        _record_command_history(args, command_started_at)
        sys.exit(0 if fresh else 1)

    # Stale/compiling heartbeat recovery
    if not check_heartbeat_fresh(heartbeat) or heartbeat.get("isCompiling"):
        state = "compiling" if heartbeat.get("isCompiling") else "stale"

        # Extension hook for stale heartbeat recovery
        stale_hook = None
        if _ext_module and hasattr(_ext_module, "stale_heartbeat_hook"):
            stale_hook = _ext_module.stale_heartbeat_hook
        if stale_hook:
            recovered_hb = stale_hook(args, project_root, heartbeat, state)
            if recovered_hb:
                heartbeat = recovered_hb
                state = "fresh"

        if state == "fresh":
            pass
        if state == "compiling":
            print("Unity is reloading scripts, waiting...", file=sys.stderr)
        elif state == "stale":
            print("Unity heartbeat is stale, waiting...", file=sys.stderr)
        if state in ("stale", "compiling"):
            if args.command in EDITOR_LOG_FALLBACK_COMMANDS:
                if state == "stale":
                    max_retries = 3
                else:
                    max_retries = 10
            else:
                max_retries = CONNECTION_RETRY_MAX
            should_auto_focus = (
                args.command in ("compile_check", "wait_idle")
                and bool(getattr(args, "auto_focus_on_stall", False))
            )
            auto_focus_attempted = False
            auto_focus_succeeded = False
            focus_interval_ms = max(0, int(getattr(args, "stall_focus_interval_ms", 6000)))
            last_focus_at = -1.0

            def maybe_focus(reason: str, force: bool = False) -> None:
                nonlocal auto_focus_attempted, auto_focus_succeeded, last_focus_at
                if not should_auto_focus:
                    return
                now = time.monotonic()
                if not force and focus_interval_ms > 0 and last_focus_at >= 0:
                    elapsed_ms = (now - last_focus_at) * 1000.0
                    if elapsed_ms < focus_interval_ms:
                        return
                last_focus_at = now
                auto_focus_attempted = True
                if focus_unity_editor(project_root, log_failures=True):
                    auto_focus_succeeded = True
                    print(f"[unitap] Unity focused ({reason}).", file=sys.stderr)

            wait_retry_hook = None
            if should_auto_focus:
                maybe_focus(f"{state} reconnect pre-wait", force=True)

                def wait_retry_hook(attempt_index: int, _max_retries: int, _heartbeat: dict | None) -> None:
                    if attempt_index <= 0:
                        return
                    maybe_focus(f"{state} reconnect retry {attempt_index + 1}/{_max_retries}")

            reconnect_started_at = time.time()
            heartbeat = wait_for_connection(
                args.project,
                max_retries=max_retries,
                require_tcp=True,
                on_wait_retry=wait_retry_hook,
                on_dialog_check=lambda: check_known_dialogs(args),
            )
            _append_wait_meta(
                args,
                reason=f"{state}_reconnect",
                started_at=reconnect_started_at,
                recovered=bool(heartbeat),
                max_retries=max_retries,
                auto_focus_attempted=auto_focus_attempted if should_auto_focus else None,
                auto_focus_succeeded=auto_focus_succeeded if should_auto_focus else None,
            )
            if not heartbeat:
                if try_editor_log_fallback(args, f"heartbeat is {state} and TCP is unavailable"):
                    return
                compile_errors = read_compile_errors(args.project)
                if compile_errors:
                    error_entries = [e for e in compile_errors if e.get("level") == "error"]
                    if error_entries:
                        result = {
                            "compiled": True,
                            "hasErrors": True,
                            "errorCount": len(error_entries),
                            "errors": [{"message": e.get("message", ""), "file": e.get("file", ""), "line": e.get("line", 0)} for e in error_entries],
                            "source": "compile-errors.json (TCP unavailable)"
                        }
                        print(json.dumps(result, indent=2, ensure_ascii=False))
                        sys.exit(1)
                process_running = _is_unity_running_for_project(project_root)
                if process_running:
                    _print_unity_unavailability(args, True, state=state)
                else:
                    _print_unity_unavailability(args, False, state=state)
                sys.exit(1)

    port = int(heartbeat.get("port") or 0)

    # --- Command dispatch ---
    handler = dispatch_table.get(args.command)
    if handler:
        try:
            with lock_context:
                handler(args, port)
            setattr(args, "_command_exit_code", 0)
            _update_play_owner(args, resolved_project)
        except EditorOperationBusyError as ex:
            _print_cli_error(args, ex.code, ex.message, ex.details)
            setattr(args, "_command_exit_code", 1)
            _record_command_history(args, command_started_at)
            sys.exit(1)
        except SystemExit as ex:
            code = ex.code if isinstance(ex.code, int) else (0 if ex.code is None else 1)
            setattr(args, "_command_exit_code", code)
            _record_command_history(args, command_started_at)
            raise
        _record_command_history(args, command_started_at)
        return

    # Fallback: sync command (extensions can override via _sync_command key)
    sync_handler = dispatch_table.get("_sync_command", do_sync_command)
    try:
        with lock_context:
            sync_handler(args, port)
        setattr(args, "_command_exit_code", 0)
        _update_play_owner(args, resolved_project)
    except EditorOperationBusyError as ex:
        _print_cli_error(args, ex.code, ex.message, ex.details)
        setattr(args, "_command_exit_code", 1)
        _record_command_history(args, command_started_at)
        sys.exit(1)
    except SystemExit as ex:
        code = ex.code if isinstance(ex.code, int) else (0 if ex.code is None else 1)
        setattr(args, "_command_exit_code", code)
        _record_command_history(args, command_started_at)
        raise
    _record_command_history(args, command_started_at)
