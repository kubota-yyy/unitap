from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from .lease import resolve_session_owner
from .project import resolve_project_root


EXECUTION_HISTORY_NAME = "execution-history.jsonl"
ASYNC_JOB_HISTORY_NAME = "async-job-history.jsonl"

_SUMMARY_KEYS = (
    "backend",
    "operation",
    "action",
    "captureDir",
    "compareFailCount",
    "compareMissingReferenceCount",
    "compareWarnCount",
    "compileStarted",
    "compiled",
    "count",
    "done",
    "duplicate",
    "errorCount",
    "elapsedSeconds",
    "expectedBuildTarget",
    "firstError",
    "firstFailedStep",
    "hasErrors",
    "idle",
    "isCompiling",
    "isPlaying",
    "isUpdating",
    "jobId",
    "message",
    "matched",
    "outputDir",
    "platform",
    "port",
    "polls",
    "progressStarted",
    "profile",
    "qualityGateFailed",
    "qualityGateReasons",
    "rawSuccess",
    "reason",
    "reportDir",
    "resultJson",
    "runtimeErrorCount",
    "status",
    "staleSeconds",
    "success",
    "suiteName",
    "testCasePath",
    "timedOut",
    "total",
    "pending",
    "unitapSuccess",
    "warningCount",
)

_SINCE_PATTERN = re.compile(r"^\s*(\d+)\s*([mhdw])\s*$", re.IGNORECASE)


def _normalize_path(path: Path) -> Path:
    expanded = path.expanduser()
    try:
        return expanded.resolve()
    except OSError:
        return expanded


def resolve_unitap_dir(project_path: str | None) -> Path | None:
    root = resolve_project_root(project_path, allow_process_discovery=False)
    if root is None:
        return None
    unitap_dir = _normalize_path(root / "Library" / "Unitap")
    unitap_dir.mkdir(parents=True, exist_ok=True)
    return unitap_dir


def get_execution_history_path(project_path: str | None) -> Path | None:
    unitap_dir = resolve_unitap_dir(project_path)
    if unitap_dir is None:
        return None
    return unitap_dir / EXECUTION_HISTORY_NAME


def get_async_job_history_path(project_path: str | None) -> Path | None:
    unitap_dir = resolve_unitap_dir(project_path)
    if unitap_dir is None:
        return None
    return unitap_dir / ASYNC_JOB_HISTORY_NAME


DEFAULT_HISTORY_MAX_BYTES = 8 * 1024 * 1024


def _history_max_bytes() -> int:
    raw = os.environ.get("UNITAP_HISTORY_MAX_BYTES")
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return DEFAULT_HISTORY_MAX_BYTES


def rotated_history_path(path: Path) -> Path:
    """execution-history.jsonl -> execution-history.1.jsonl"""
    return path.with_name(f"{path.stem}.1{path.suffix}")


def rotate_jsonl_if_needed(path: Path, max_bytes: int | None = None) -> bool:
    """上限を超えた履歴を 1 世代だけ残して切り替える。0 は無制限。"""
    limit = _history_max_bytes() if max_bytes is None else max_bytes
    if limit <= 0:
        return False
    try:
        if path.stat().st_size <= limit:
            return False
    except OSError:
        return False

    from .editor_lock import _EditorOperationFileLock

    # 複数プロセスが同時に rotate すると、先に作られた新ファイルを .1 に上書きして
    # 古い履歴を失う。rotate は lock 内でサイズを取り直してから行う。
    lock_path = path.with_name(f".{path.name}.rotate.lock")
    try:
        with _EditorOperationFileLock(lock_path) as lock_file:
            if not lock_file.try_acquire():
                return False
            try:
                if path.stat().st_size <= limit:
                    return False
                os.replace(path, rotated_history_path(path))
                return True
            finally:
                lock_file.release()
    except OSError:
        return False


def append_jsonl_entry(path: Path | None, payload: dict) -> None:
    if path is None:
        return

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        rotate_jsonl_if_needed(path)
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with path.open("a", encoding="utf-8") as fp:
            fp.write(line)
            fp.write("\n")
    except OSError:
        return


def _extract_tool_exec_context(params: dict) -> dict:
    tool_name = params.get("tool")
    nested = params.get("params")
    if not isinstance(nested, dict):
        nested = {}

    context = {
        "tool": tool_name if isinstance(tool_name, str) else None,
        "action": nested.get("action") if isinstance(nested.get("action"), str) else None,
        "suiteName": nested.get("suiteName") if isinstance(nested.get("suiteName"), str) else None,
        "testCasePath": nested.get("testCasePath") if isinstance(nested.get("testCasePath"), str) else None,
        "profile": nested.get("profile") if isinstance(nested.get("profile"), str) else None,
        "contextParam": nested.get("contextParam") if isinstance(nested.get("contextParam"), str) else None,
        "menuPath": nested.get("menuPath") if isinstance(nested.get("menuPath"), str) else None,
    }
    return context


def extract_command_context_from_args(args) -> dict:
    command = str(getattr(args, "command", "") or "")
    context = {
        "command": command,
        "tool": None,
        "action": None,
        "suiteName": None,
        "testCasePath": None,
        "profile": None,
        "contextParam": None,
        "menuPath": None,
        "requestParams": {},
    }

    if command == "tool_exec":
        tool_name = str(getattr(args, "tool", "") or "")
        raw_params = getattr(args, "params", "{}")
        try:
            parsed = json.loads(raw_params)
        except (TypeError, json.JSONDecodeError):
            parsed = {"_raw": raw_params}
        if not isinstance(parsed, dict):
            parsed = {"_raw": parsed}
        context["requestParams"] = {"tool": tool_name or None, "params": parsed}
        context.update(_extract_tool_exec_context(context["requestParams"]))
        if context["tool"] is None:
            context["tool"] = tool_name or None
        return context

    if command in ("unicli", "exec", "eval"):
        operation = getattr(args, "operation", None)
        forwarded = getattr(args, "unicli_args", [])
        context["requestParams"] = {
            "backend": "unicli", "operation": operation,
            "timeoutMs": getattr(args, "timeout_ms", None),
            "commandName": forwarded[0] if operation == "exec" and forwarded else None,
        }
        return context

    if command == "execute_menu":
        context["menuPath"] = getattr(args, "menuPath", None)
        context["requestParams"] = {"menuPath": context["menuPath"]}
        return context

    if command == "wait_result":
        context["requestParams"] = {
            key: getattr(args, attr, None) for key, attr in (
                ("done", "done"), ("fail", "fail"), ("progress", "progress"),
                ("after", "after"), ("startTimeout", "start_timeout"), ("stall", "stall"),
                ("timeout", "timeout"), ("pollInterval", "poll_interval"),
                ("requirePlaying", "require_playing"), ("ignoreErrors", "ignore_errors"),
            )
        }
        return context

    if command == "launch":
        context["requestParams"] = {
            "restart": bool(getattr(args, "restart", False)),
            "forceRestart": bool(getattr(args, "force_restart", False)),
            "noKill": bool(getattr(args, "no_kill", False)),
            "killProjectOnly": bool(getattr(args, "kill_project_only", False)),
            "killAll": bool(getattr(args, "kill_all", False)),
            "noWait": bool(getattr(args, "no_wait", False)),
            "waitTimeout": getattr(args, "wait_timeout", None),
            "ignoreCompilerErrors": bool(getattr(args, "ignore_compiler_errors", False)),
            "noIgnoreCompilerErrors": bool(getattr(args, "no_ignore_compiler_errors", False)),
        }
        return context

    if command in ("clone", "remote", "lease"):
        # Without the sub-action the history showed 8,000 bare "remote" rows and could not tell a
        # `remote pull` poll from a `remote place`, nor a failed `clone remove` from `clone create`.
        action = getattr(args, "action", None)
        context["action"] = action if isinstance(action, str) else None
        params = {"action": context["action"]}
        for key, attr in (("name", "name"), ("dest", "dest"), ("force", "force"), ("paths", "paths"),
                          ("ttl", "ttl"), ("note", "note")):
            value = getattr(args, attr, None)
            if value not in (None, False, [], ""):
                params[key] = value
        context["requestParams"] = params
        return context

    request_params = {}
    for key in ("suiteName", "testCasePath", "profile", "contextParam", "pack"):
        value = getattr(args, key, None)
        if value is not None:
            request_params[key] = value

    context["suiteName"] = request_params.get("suiteName")
    context["testCasePath"] = request_params.get("testCasePath")
    context["profile"] = request_params.get("profile")
    context["contextParam"] = request_params.get("contextParam")
    if command in ("run_automate_test", "run_playmode_test"):
        context["tool"] = command
    elif command in ("run_automate_batch", "run_automate_pack"):
        context["tool"] = "run_automate_test"
    context["requestParams"] = request_params
    return context


def summarize_result_payload(result) -> dict | None:
    if not isinstance(result, dict):
        return None

    summary: dict[str, object] = {}
    for key in _SUMMARY_KEYS:
        value = result.get(key)
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool)):
            summary[key] = value
            continue
        if isinstance(value, list) and all(isinstance(item, (str, int, float, bool)) for item in value):
            summary[key] = value

    data = result.get("data")
    if isinstance(data, dict):
        for key in ("action", "currentAction", "currentStep", "message", "status", "suiteName", "testCasePath"):
            value = data.get(key)
            if value is not None and key not in summary and isinstance(value, (str, int, float, bool)):
                summary[key] = value

    return summary or None


# `remote` and `clone` answer with plain top-level fields; where the work went and how long it took are worth keeping.
_PLACEMENT_KEYS = ("where", "host", "label", "syncSeconds", "created", "waited", "editorExited")


def summarize_placement_payload(response: dict) -> dict | None:
    summary = {key: response[key] for key in _PLACEMENT_KEYS
               if isinstance(response.get(key), (str, int, float, bool))}
    for key in ("changed", "pulled", "notPulled"):
        if isinstance(response.get(key), list):
            summary[f"{key}Count"] = len(response[key])
    result = response.get("result")
    if isinstance(result, dict) and isinstance(result.get("seconds"), dict):
        summary["seconds"] = result["seconds"]
    return summary or None


def build_execution_history_entry(
    *,
    project_path: str | None,
    args,
    response: dict | None,
    started_at_epoch: float,
    completed_at_epoch: float | None = None,
    exit_code: int | None = None,
) -> dict | None:
    path = get_execution_history_path(project_path)
    if path is None:
        return None

    completed_at_epoch = completed_at_epoch if completed_at_epoch is not None else time.time()
    started_at = datetime.fromtimestamp(started_at_epoch, tz=timezone.utc)
    completed_at = datetime.fromtimestamp(completed_at_epoch, tz=timezone.utc)
    context = extract_command_context_from_args(args)

    ok = exit_code in (None, 0)
    error_code = None
    error_message = None
    processing_time_ms = None
    transport_kind = None
    editor = None
    result_summary = None

    if isinstance(response, dict):
        if isinstance(response.get("ok"), bool):
            ok = bool(response.get("ok")) and exit_code in (None, 0)
        error = response.get("error")
        if isinstance(error, dict):
            error_code = error.get("code")
            error_message = error.get("message")
        processing_time_ms = response.get("processingTimeMs")
        transport_kind = response.get("transportKind")
        response_editor = response.get("editor")
        if isinstance(response_editor, dict):
            editor = {
                key: response_editor.get(key)
                for key in ("isPlaying", "isCompiling", "isUpdating", "activeScene")
                if response_editor.get(key) is not None
            } or None
        result_summary = summarize_result_payload(response.get("result"))
        if context["command"] in ("remote", "clone"):
            result_summary = {**(result_summary or {}), **(summarize_placement_payload(response) or {})} or None

    if not ok and not error_code and exit_code not in (None, 0):
        error_code = "system_exit"
        error_message = f"Exited with status {exit_code}"

    lock_metadata = getattr(args, "_lock_metadata", None)
    lock_wait_ms = lock_metadata.get("lockWaitMs") if isinstance(lock_metadata, dict) else None
    lease_wait_ms = getattr(args, "_lease_wait_ms", None)
    # Set by the Mac that forwarded this command, in front of which it synced its tree.
    try:
        remote_sync_seconds = float(os.environ["UNITAP_REMOTE_SYNC_SECONDS"])
    except (KeyError, ValueError):
        remote_sync_seconds = None

    return {
        "source": "unitap_cli",
        "timestamp": completed_at.isoformat(),
        "startedAt": started_at.isoformat(),
        "completedAt": completed_at.isoformat(),
        "durationMs": round((completed_at_epoch - started_at_epoch) * 1000),
        "projectPath": project_path,
        "ok": ok,
        "exitCode": exit_code if exit_code is not None else (0 if ok else 1),
        "errorCode": error_code,
        "errorMessage": error_message,
        "processingTimeMs": processing_time_ms,
        "transportKind": transport_kind,
        "editor": editor,
        "resultSummary": result_summary,
        "session": resolve_session_owner(),
        "callerPid": os.getppid(),
        "lockWaitMs": lock_wait_ms,
        "leaseWaitMs": lease_wait_ms,
        "remoteOrigin": os.environ.get("UNITAP_REMOTE_ORIGIN"),
        "remoteSyncSeconds": remote_sync_seconds,
        **context,
    }


def record_execution_history(
    *,
    project_path: str | None,
    args,
    response: dict | None,
    started_at_epoch: float,
    completed_at_epoch: float | None = None,
    exit_code: int | None = None,
) -> None:
    entry = build_execution_history_entry(
        project_path=project_path,
        args=args,
        response=response,
        started_at_epoch=started_at_epoch,
        completed_at_epoch=completed_at_epoch,
        exit_code=exit_code,
    )
    if entry is None:
        return
    append_jsonl_entry(get_execution_history_path(project_path), entry)


def iter_jsonl_entries(path: Path | None):
    if path is None or not path.exists():
        return
    try:
        with path.open("r", encoding="utf-8") as fp:
            for line in fp:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict):
                    yield data
    except OSError:
        return


_NON_EDITOR_COMMANDS = frozenset({"editors", "doctor", "commands", "describe", "clone"})


def last_history_entry(project_path: str | None, tail_bytes: int = 65536) -> dict | None:
    """Editor を最後に操作した履歴 (終わったセッションが Editor を開いたまま残していないかの判断用)。

    一覧・診断・clone 作成は Editor を使っていないので数えない。
    """
    path = get_execution_history_path(project_path)
    if path is None or not path.exists():
        return None
    try:
        with path.open("rb") as fp:
            fp.seek(0, os.SEEK_END)
            size = fp.tell()
            fp.seek(max(0, size - tail_bytes))
            lines = fp.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        raw = line.strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("command") not in _NON_EDITOR_COMMANDS:
            return data
    return None


def parse_since_to_epoch(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None

    match = _SINCE_PATTERN.match(text)
    if match:
        amount = int(match.group(1))
        unit = match.group(2).lower()
        seconds_per_unit = {
            "m": 60,
            "h": 3600,
            "d": 86400,
            "w": 7 * 86400,
        }
        return time.time() - amount * seconds_per_unit[unit]

    normalized = text.replace("Z", "+00:00")
    for candidate in (normalized, f"{normalized}T00:00:00+09:00", f"{normalized}T00:00:00+00:00"):
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None
