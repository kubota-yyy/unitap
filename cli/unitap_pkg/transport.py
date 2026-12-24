import json
import os
import socket
import struct
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .constants import (
    CONNECTION_RETRY_INTERVAL,
    CONNECTION_RETRY_MAX,
    DEFAULT_TIMEOUT_MS,
    HEADER_SIZE,
    LIVENESS_RECONNECT_RETRY_MAX,
    POLL_INTERVAL,
    TCP_TEST_TIMEOUT,
)
from .editor_log import find_project_root, parse_project_editor_log_snapshot, read_compile_errors
from .heartbeat import check_heartbeat_fresh, find_heartbeat
from .unity import EditorDialogBlocking, is_unity_process_running


class _NotSent(ConnectionError):
    """The editor could not have received this request."""


class TransportError(ConnectionError):
    """A request that failed for good, with the code to report."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def response(self) -> dict:
        return {"ok": False, "error": {"code": self.code, "message": self.message}}


class OutcomeUnknown(TransportError):
    """The Editor may have received the request, so it was not sent again."""


class UnitapExit(SystemExit):
    """sys.exit(1) that keeps the reason, so --json and the execution history can report it."""

    def __init__(self, error: TransportError):
        super().__init__(1)
        self.response = error.response()


def _fail(error: TransportError, exit_on_error: bool, cause: Exception | None = None):
    if not exit_on_error:
        raise error from cause
    print(f"Error [{error.code}]: {error.message}", file=sys.stderr)
    raise UnitapExit(error) from cause


def _connect(sock, address):
    try:
        sock.connect(address)
    except OSError as ex:
        raise _NotSent(str(ex)) from ex


def send_request(host: str, port: int, request: dict, timeout_s: float = 30) -> dict:
    """TCP 接続してリクエストを送信し、レスポンスを受信"""
    payload = json.dumps(request).encode("utf-8")
    header = struct.pack(">q", len(payload))

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout_s)
    try:
        _connect(sock, (host, port))
        sock.sendall(header + payload)

        # レスポンスヘッダ受信
        resp_header = recv_exact(sock, HEADER_SIZE)
        resp_len = struct.unpack(">q", resp_header)[0]
        if resp_len <= 0 or resp_len > 64 * 1024 * 1024:
            raise RuntimeError(f"Invalid response frame size: {resp_len}")

        resp_payload = recv_exact(sock, resp_len)
        return json.loads(resp_payload.decode("utf-8"))
    finally:
        sock.close()


def send_pipe_request(pipe_socket_path: str, request: dict, timeout_s: float = 30) -> dict:
    """Unix domain socket 経由で Unitap pipe transport に送信する"""
    if not pipe_socket_path:
        raise _NotSent("Pipe socket path is missing")

    payload = json.dumps(request).encode("utf-8")
    header = struct.pack("<i", len(payload))

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout_s)
    try:
        _connect(sock, pipe_socket_path)
        sock.sendall(header + payload)

        ack = recv_exact(sock, 1)
        if ack != b"\x01":
            raise RuntimeError(f"Invalid pipe ack: {ack!r}")

        resp_header = recv_exact(sock, 4)
        resp_len = struct.unpack("<i", resp_header)[0]
        if resp_len <= 0 or resp_len > 64 * 1024 * 1024:
            raise RuntimeError(f"Invalid response frame size: {resp_len}")

        resp_payload = recv_exact(sock, resp_len)
        return json.loads(resp_payload.decode("utf-8"))
    finally:
        sock.close()


def send_file_request(file_transport_directory: str, request: dict, timeout_s: float = 30) -> dict:
    """ファイル transport に request を置き、response を待つ"""
    if not file_transport_directory:
        raise _NotSent("File transport directory is missing")

    root = Path(file_transport_directory)
    requests_dir = root / "requests"
    responses_dir = root / "responses"
    if not requests_dir.exists() or not responses_dir.exists():
        raise _NotSent(f"File transport directory is not ready: {file_transport_directory}")

    request_id = str(request.get("requestId") or uuid.uuid4())
    request_path = requests_dir / f"{request_id}.json"
    temp_path = requests_dir / f".{request_id}.{uuid.uuid4().hex}.tmp"
    response_path = responses_dir / f"{request_id}.json"

    payload = json.dumps(request, ensure_ascii=False)
    if response_path.exists():
        try:
            response_path.unlink()
        except OSError:
            pass

    temp_path.write_text(payload, encoding="utf-8")
    temp_path.replace(request_path)

    deadline = time.time() + timeout_s
    last_error = None
    while time.time() < deadline:
        if response_path.exists():
            try:
                raw = response_path.read_text(encoding="utf-8")
                response = json.loads(raw)
                try:
                    response_path.unlink()
                except OSError:
                    pass
                return response
            except (OSError, json.JSONDecodeError) as ex:
                last_error = ex
        time.sleep(0.05)

    # タイムアウト時はリクエストファイルを削除する。
    # 残しておくとドメインリロード後に Unity が古いリクエストを処理してしまい、
    # 例えば status ポーリングが "completed" 状態を読んで state ファイルを消去し、
    # 本来のポーリングが "状態が見つかりません" になる問題が発生する。
    try:
        if request_path.exists():
            request_path.unlink()
    except OSError:
        pass

    if last_error is not None:
        raise TimeoutError(f"Timed out waiting for file response ({last_error})")
    raise TimeoutError("Timed out waiting for file response")


def recv_exact(sock: socket.socket, count: int) -> bytes:
    """指定バイト数を確実に受信"""
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise ConnectionError("Connection closed")
        buf.extend(chunk)
    return bytes(buf)


def build_request(command: str, params: dict | None = None, timeout_ms: int = DEFAULT_TIMEOUT_MS, retryable: bool = True) -> dict:
    """リクエスト JSON を構築"""
    return {
        "version": 1,
        "requestId": str(uuid.uuid4()),
        "idempotencyKey": str(uuid.uuid4()),
        "command": command,
        "params": params or {},
        "createdAtUtc": datetime.now(timezone.utc).isoformat(),
        "timeoutMs": timeout_ms,
        "retryable": retryable,
    }


def _heartbeat_transport_kind(heartbeat: dict | None) -> str:
    if not isinstance(heartbeat, dict):
        return "tcp"
    kind = str(heartbeat.get("transportKind") or "tcp").strip().lower()
    return kind or "tcp"


def _heartbeat_pipe_socket_path(heartbeat: dict) -> str | None:
    socket_path = heartbeat.get("pipeSocketPath")
    if isinstance(socket_path, str) and socket_path.strip():
        return socket_path.strip()

    pipe_name = heartbeat.get("pipeName")
    if not isinstance(pipe_name, str) or not pipe_name.strip():
        return None
    return str(Path(tempfile.gettempdir()) / f"CoreFxPipe_{pipe_name.strip()}")


def send_request_via_heartbeat(
    heartbeat: dict,
    request: dict,
    timeout_s: float = 30,
    fallback_host: str = "127.0.0.1",
    fallback_port: int | None = None,
) -> dict:
    kind = _heartbeat_transport_kind(heartbeat)
    if kind == "pipe":
        pipe_socket_path = _heartbeat_pipe_socket_path(heartbeat)
        return send_pipe_request(pipe_socket_path, request, timeout_s)
    if kind == "file":
        return send_file_request(heartbeat.get("fileTransportDirectory"), request, timeout_s)

    port_value = heartbeat.get("port", fallback_port)
    if not port_value:
        raise _NotSent("TCP port is unavailable")
    host_value = str(heartbeat.get("host") or fallback_host)
    return send_request(host_value, int(port_value), request, timeout_s)


def send_request_to_current_transport(
    project_path: str | None,
    request: dict,
    timeout_s: float = 30,
    fallback_host: str = "127.0.0.1",
    fallback_port: int | None = None,
) -> dict:
    heartbeat = find_heartbeat(project_path) if project_path else None
    if heartbeat:
        return send_request_via_heartbeat(
            heartbeat,
            request,
            timeout_s=timeout_s,
            fallback_host=fallback_host,
            fallback_port=fallback_port,
        )

    if not fallback_port:
        raise _NotSent("Unitap heartbeat not found and TCP fallback port is unavailable")
    return send_request(fallback_host, int(fallback_port), request, timeout_s)


def wait_for_connection(
    project_path: str | None,
    max_retries: int = CONNECTION_RETRY_MAX,
    require_tcp: bool = False,
    on_wait_retry=None,
    on_dialog_check=None,
) -> dict | None:
    """heartbeat が fresh になるまで待機し、接続情報を返す。
    require_tcp=True の場合、現在の transport で request/response が確認できるまで待機する。"""
    ever_seen_heartbeat = False
    for i in range(max_retries):
        if i > 0:
            time.sleep(CONNECTION_RETRY_INTERVAL)

        if on_dialog_check:
            on_dialog_check()
        hb = find_heartbeat(project_path)
        if hb:
            ever_seen_heartbeat = True

        if on_wait_retry:
            try:
                on_wait_retry(i, max_retries, hb)
            except Exception:
                pass

        if not hb or not check_heartbeat_fresh(hb):
            # heartbeat を一度も観測していない場合、Unity プロセスの存在を確認
            # 起動直後のレースを避けるため最低2回はチェック
            if not ever_seen_heartbeat and not hb and i >= 2:
                root = find_project_root(project_path)
                if root and not is_unity_process_running(root):
                    print(f"  Unity process not found, aborting wait ({i+1}/{max_retries})", file=sys.stderr)
                    return None
            state = "not responding" if hb else "not found"
            print(f"  waiting for Unity... ({state}, {i+1}/{max_retries})", file=sys.stderr)
            continue

        if hb.get("isCompiling"):
            if require_tcp:
                # ドメインリロード完了後、heartbeat更新前に transport が復帰している可能性
                try:
                    test_req = build_request("status", {}, 1000)
                    send_request_via_heartbeat(hb, test_req, timeout_s=1)
                    return hb
                except Exception:
                    pass  # transport未復帰 → 次のループへ
            print(f"  waiting for Unity... (domain reload, {i+1}/{max_retries})", file=sys.stderr)
            continue

        if not require_tcp:
            return hb

        # 現在の transport で接続を確認
        try:
            test_req = build_request("status", {}, TCP_TEST_TIMEOUT * 1000)
            send_request_via_heartbeat(hb, test_req, timeout_s=TCP_TEST_TIMEOUT)
            return hb
        except Exception:
            print(f"  waiting for Unity... (transport not ready, {i+1}/{max_retries})", file=sys.stderr)
            continue
    return None


def send_with_retry(
    host: str,
    port: int,
    request: dict,
    timeout_s: float,
    project_path: str | None,
    exit_on_error: bool = True,
    on_dialog_check=None,
) -> dict:
    """現在の transport で送信。Connection refused/closed 時にドメインリロード待ちでリトライ"""
    current_port = port

    for attempt in range(3):
        if attempt:
            request = dict(request, requestId=str(uuid.uuid4()), idempotencyKey=str(uuid.uuid4()))
        if on_dialog_check:
            on_dialog_check()
        try:
            return send_request_to_current_transport(
                project_path,
                request,
                timeout_s=timeout_s,
                fallback_host=host,
                fallback_port=current_port,
            )
        except (OSError, RuntimeError) as e:
            if not request.get("retryable", True) and not isinstance(e, _NotSent):
                message = f"{request.get('command')} outcome unknown ({e}); not replayed. Check the Editor before retrying."
                _fail(OutcomeUnknown("outcome_unknown", message), exit_on_error, e)
            if attempt == 2:
                break
            if attempt == 0:
                hb = find_heartbeat(project_path)
                if not hb:
                    # heartbeat 不在でも、起動直後は Unitap 側初期化遅延の可能性があるため短時間待つ
                    recovered_hb = wait_for_connection(
                        project_path,
                        max_retries=LIVENESS_RECONNECT_RETRY_MAX,
                        require_tcp=True,
                        **({"on_dialog_check": on_dialog_check} if on_dialog_check else {}),
                    )
                    if recovered_hb:
                        if recovered_hb.get("port"):
                            current_port = int(recovered_hb["port"])
                        continue

                    root = find_project_root(project_path)
                    process_running = is_unity_process_running(root) if root else is_unity_process_running()
                    # 診断情報をローカルデータから出力（TCP通信なし）
                    diag_hb = find_heartbeat(project_path)
                    diag_parts = [f"heartbeat={'found' if diag_hb else 'not found'}"]
                    if diag_hb:
                        diag_parts.append(f"fresh={check_heartbeat_fresh(diag_hb)}")
                        diag_parts.append(f"isCompiling={diag_hb.get('isCompiling')}")
                    diag_parts.append(f"process={'running' if process_running else 'not found'}")
                    print(f"  diagnostic: {', '.join(diag_parts)}", file=sys.stderr)
                    if process_running:
                        error = TransportError("unity_running_but_unitap_unavailable",
                                               f"{e} (Unity process is running but Unitap is unavailable)")
                    else:
                        error = TransportError("unity_not_running", f"{e} (Unity not running)")
                    _fail(error, exit_on_error, e)
            print(f"Connection lost ({e}), waiting for domain reload to complete...", file=sys.stderr)

        # transport接続確認込みで復帰を待つ。
        # 動画収録など Play Mode 入り直後の初回 domain reload が長い用途では、
        # 呼び出し側が UNITAP_RECONNECT_RETRY_MAX で待機時間を拡張できる。
        reconnect_max_retries = CONNECTION_RETRY_MAX
        env_retries = os.environ.get("UNITAP_RECONNECT_RETRY_MAX")
        if env_retries:
            try:
                reconnect_max_retries = max(reconnect_max_retries, int(env_retries))
            except ValueError:
                pass
        hb = wait_for_connection(project_path, max_retries=reconnect_max_retries, require_tcp=True,
                                 **({"on_dialog_check": on_dialog_check} if on_dialog_check else {}))
        if not hb:
            _fail(TransportError("reconnect_failed", "Unity did not recover in time"), exit_on_error)

        if hb.get("port"):
            current_port = int(hb["port"])

    _fail(TransportError("reconnect_failed", "Unity did not recover after retries"), exit_on_error)


def extract_wait_idle_state(result: dict, project_path: str | None) -> tuple[bool, bool]:
    is_compiling = bool(result.get("isCompiling"))
    is_updating = bool(result.get("isUpdating"))
    if "isCompiling" in result and "isUpdating" in result:
        return is_compiling, is_updating

    hb = find_heartbeat(project_path)
    if hb:
        try:
            status_req = build_request("status", {}, 5000)
            status_resp = send_request_via_heartbeat(hb, status_req, timeout_s=5)
            if status_resp.get("ok"):
                status_result = status_resp.get("result", {})
                return bool(status_result.get("isCompiling")), bool(status_result.get("isUpdating"))
        except Exception:
            pass
        fallback_compiling = bool(hb.get("isCompiling"))
        return fallback_compiling, fallback_compiling

    snapshot = parse_project_editor_log_snapshot(project_path)
    if snapshot:
        return bool(snapshot.get("isCompiling")), bool(snapshot.get("isCompiling"))

    return False, False


def _foreign_play_owner(project_path: str | None) -> dict | None:
    if not project_path:
        return None
    from .lease import foreign_play_owner, resolve_session_owner

    return foreign_play_owner(Path(project_path), resolve_session_owner())


def _started_job_id(project_path: str | None, command: str, sent_at: float) -> str | None:
    """The job in async-job.json that this start request created, or a running one it would have joined."""
    root = find_project_root(project_path)
    if not root:
        return None
    try:
        job = json.loads((Path(root) / "Library" / "Unitap" / "async-job.json").read_text(encoding="utf-8"))
        if job.get("command") != command or not job.get("jobId"):
            return None
        if job.get("status") == "running":
            return job["jobId"]
        # .NET writes seven fraction digits; Python before 3.11 reads at most six.
        started = datetime.fromisoformat(str(job.get("startedAtUtc"))[:19]).replace(tzinfo=timezone.utc).timestamp()
    except (OSError, ValueError, AttributeError):
        return None
    return job["jobId"] if started >= int(sent_at) else None


def _start_async_job(host, port, command, params, request_timeout_ms, request_timeout_s, project_path, deadline,
                     on_dialog_check=None) -> dict:
    """Start the job once, however long the Editor takes to answer.

    compile_check refreshes the AssetDatabase before it answers, which often outlasts the short answer wait. The
    Editor saves the job it started, so follow that job. Ask again only when the Editor answers other requests and
    has no such job (the start request never reached it).
    """
    dialog_options = {"on_dialog_check": on_dialog_check} if on_dialog_check else {}
    while True:
        if on_dialog_check:
            on_dialog_check()
        sent_at = time.time()
        try:
            resp = send_with_retry(
                host, port, build_request(command, params, request_timeout_ms, False),
                timeout_s=request_timeout_s, project_path=project_path, exit_on_error=False, **dialog_options,
            )
        except OutcomeUnknown as ex:
            print(f"[unitap] {command} has not answered yet; waiting for its job...", file=sys.stderr, flush=True)
            last_error = ex
        except TransportError as ex:
            return ex.response()
        else:
            code = (resp.get("error") or {}).get("code")
            if code != "timeout" or time.time() >= deadline:
                return resp
            last_error = resp["error"].get("message") or "the Editor reported a timeout"
        while True:
            if on_dialog_check:
                on_dialog_check()
            job_id = _started_job_id(project_path, command, sent_at)
            if job_id:
                return {"ok": True, "result": {"jobId": job_id, "status": "running"}}
            if time.time() >= deadline:
                return {"ok": False, "error": {
                    "code": "start_timeout", "message": f"{command} did not start in time ({last_error})"}}
            try:
                answered = send_request_to_current_transport(
                    project_path, build_request("status", {}, 5000), timeout_s=5,
                    fallback_host=host, fallback_port=port,
                )
            except (OSError, RuntimeError):
                root = find_project_root(project_path)
                heartbeat = find_heartbeat(project_path)
                if root and not (heartbeat and check_heartbeat_fresh(heartbeat)) and not is_unity_process_running(root):
                    return {"ok": False, "error": {
                        "code": "unity_not_running", "message": f"Unity exited before {command} started"}}
            else:
                # The Editor runs one request at a time: a status answer means the start request is not running.
                if answered.get("ok") and not _started_job_id(project_path, command, sent_at):
                    break
            time.sleep(0.5)


def poll_async_job(
    host: str,
    port: int,
    command: str,
    params: dict,
    timeout_ms: int,
    project_path: str | None,
    *,
    stop_foreign_play: bool = False,
    on_dialog_check=None,
) -> dict:
    """非同期ジョブを開始→ポーリング→完了結果を返す"""
    current_port = port
    dialog_options = {"on_dialog_check": on_dialog_check} if on_dialog_check else {}
    started_at = time.time()
    request_timeout_ms = max(30000, min(int(timeout_ms), 120000))
    request_timeout_s = request_timeout_ms / 1000.0 + 5.0
    if on_dialog_check:
        # メインスレッドがダイアログで止まっても、同期走査へ短時間で戻る。
        request_timeout_s = min(request_timeout_s, 5.0)

    def start_job() -> dict:
        return _start_async_job(host, current_port, command, params, request_timeout_ms, request_timeout_s,
                                project_path, time.time() + max(timeout_ms / 1000.0, 20.0), on_dialog_check)

    # 1. ジョブ開始リクエスト
    resp = start_job()
    # precondition_failed (PlayMode中) はリカバリパスへ
    if not resp.get("ok") and (resp.get("error") or {}).get("code") != "precondition_failed":
        return resp

    result = resp.get("result") or {}
    error = resp.get("error") or {}

    # PlayMode中の場合（compile_check）— precondition_failed エラーまたは result.isPlaying
    if result.get("isPlaying") or error.get("code") == "precondition_failed":
        play_owner = None if stop_foreign_play else _foreign_play_owner(project_path)
        if play_owner:
            return {
                "ok": False,
                "error": {
                    "code": "play_mode_in_use",
                    "message": (
                        f"Play Mode was started by another session ({play_owner.get('owner')}). "
                        f"{command} will not stop it. Wait for that session, work in a clone "
                        "(`unitap clone create`), or pass --stop-foreign-play."
                    ),
                    "details": {"playOwner": play_owner},
                },
            }
        print("Play mode detected, stopping and retrying...", file=sys.stderr)
        try:
            stop_req = build_request("stop", {}, 10000, False)
            send_with_retry(
                host,
                current_port,
                stop_req,
                timeout_s=15,
                project_path=project_path,
                exit_on_error=False,
                **dialog_options,
            )
        except EditorDialogBlocking:
            raise
        except Exception:
            pass
        hb = wait_for_connection(project_path, require_tcp=True, **dialog_options)
        if not hb:
            return {"ok": False, "error": {"code": "reconnect_failed", "message": "Failed to reconnect after stopping Play mode"}}
        if hb.get("port"):
            current_port = int(hb["port"])
        # リトライ
        resp = start_job()
        if not resp.get("ok"):
            return resp
        result = resp.get("result", {})

    # ジョブが即座に完了した場合（not_found 等）
    if result.get("status") != "running":
        if command == "wait_idle":
            wait_result = dict(result)
            is_compiling, is_updating = extract_wait_idle_state(wait_result, project_path)
            wait_result["isCompiling"] = is_compiling
            wait_result["isUpdating"] = is_updating
            wait_result["idle"] = not is_compiling and not is_updating
            wait_result.setdefault("status", "completed")
            resp["result"] = wait_result
        return resp

    job_id = result.get("jobId")
    if not job_id:
        return resp

    # 2. ポーリングループ
    deadline = time.time() + timeout_ms / 1000 + 10
    poll_params = {**params, "jobId": job_id}

    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)

        if on_dialog_check:
            on_dialog_check()
        poll_req = build_request(command, poll_params, request_timeout_ms, False)
        try:
            resp = send_request_to_current_transport(
                project_path,
                poll_req,
                timeout_s=request_timeout_s,
                fallback_host=host,
                fallback_port=current_port,
            )
        except (ConnectionRefusedError, ConnectionError, ConnectionResetError, socket.timeout) as ex:
            # ドメインリロード中: プロセス生存 + heartbeat を複合判定してから復帰待ち
            print(f"Connection lost during poll ({ex}), checking Unity state...", file=sys.stderr)
            poll_hb = find_heartbeat(project_path)
            root = find_project_root(project_path)
            process_alive = is_unity_process_running(root) if root else is_unity_process_running()
            if not process_alive and (not poll_hb or not check_heartbeat_fresh(poll_hb)):
                print("Unity process not found and heartbeat stale, falling back to local data", file=sys.stderr)
                break
            remaining = max(int((deadline - time.time()) / CONNECTION_RETRY_INTERVAL), 1)
            hb = wait_for_connection(project_path, max_retries=min(remaining, CONNECTION_RETRY_MAX), require_tcp=True,
                                     **dialog_options)
            if hb:
                if hb.get("port"):
                    current_port = int(hb["port"])
                continue
            print("Unity reconnect timed out during poll, will determine final state from heartbeat/log", file=sys.stderr)
            break
        except OSError as ex:
            print(f"Socket error during poll ({ex}), retrying...", file=sys.stderr)
            continue
        except RuntimeError as ex:
            print(f"Protocol error during poll ({ex}), retrying...", file=sys.stderr)
            continue

        if not resp.get("ok"):
            error = resp.get("error", {}) if isinstance(resp, dict) else {}
            if error.get("code") == "timeout":
                continue
            return resp

        poll_result = resp.get("result", {})
        if poll_result.get("status") == "not_found" and command in ("wait_idle", "compile_check"):
            # ドメインリロード直後は async-job 復元前に一時的に not_found が返ることがある。
            # 即座に終端扱いすると compile_check が途中状態で抜けるため、期限までは再ポーリングする。
            continue
        if poll_result.get("status") != "running":
            if command == "wait_idle":
                wait_result = dict(poll_result)
                is_compiling, is_updating = extract_wait_idle_state(wait_result, project_path)
                wait_result["isCompiling"] = is_compiling
                wait_result["isUpdating"] = is_updating
                wait_result["idle"] = not is_compiling and not is_updating
                resp["result"] = wait_result
            return resp

    elapsed_ms = int((time.time() - started_at) * 1000)
    if command == "wait_idle":
        is_compiling, is_updating = extract_wait_idle_state({}, project_path)
        return {
            "ok": True,
            "result": {
                "status": "completed",
                "timedOut": True,
                "elapsedMs": elapsed_ms,
                "idle": not is_compiling and not is_updating,
                "isCompiling": is_compiling,
                "isUpdating": is_updating,
                "source": "async-job poll timeout",
            },
        }

    # compile_check のタイムアウト時: compile-errors.json / Editor.log から状態を補完する
    is_compiling, is_updating = extract_wait_idle_state({}, project_path)
    snapshot = parse_project_editor_log_snapshot(project_path)
    session_state = str(snapshot.get("sessionState", "")).lower() if snapshot else ""
    compile_started = bool(
        is_compiling
        or is_updating
        or session_state in ("running", "success", "failed")
    )
    compile_finished = bool(
        session_state in ("success", "failed")
        and not is_compiling
        and not is_updating
    )
    fallback_result = {
        "status": "completed",
        "timedOut": not compile_finished,
        "compiled": compile_finished,
        "idle": not is_compiling and not is_updating,
        "isCompiling": is_compiling,
        "isUpdating": is_updating,
        "compileStarted": compile_started,
        "compileStartObservedAtMs": 0 if compile_started else None,
        "hasErrors": False,
        "errors": [],
        "warnings": [],
        "errorCount": 0,
        "warningCount": 0,
        "elapsedMs": elapsed_ms,
        "source": "editor_log (async job timed out)" if snapshot else "async-job poll timeout",
    }
    compile_errors = read_compile_errors(project_path)
    if compile_errors:
        error_entries = [e for e in compile_errors if e.get("level") == "error"]
        warning_entries = [e for e in compile_errors if e.get("level") == "warning"]
        if error_entries:
            fallback_result["hasErrors"] = True
            fallback_result["compiled"] = compile_finished or (not is_compiling and not is_updating)
            fallback_result["errorCount"] = len(error_entries)
            fallback_result["warningCount"] = len(warning_entries)
            fallback_result["errors"] = [{"message": e.get("message", ""), "file": e.get("file", ""), "line": e.get("line", 0)} for e in error_entries]
            fallback_result["warnings"] = [{"message": e.get("message", ""), "file": e.get("file", ""), "line": e.get("line", 0)} for e in warning_entries]
            fallback_result["source"] = "compile-errors.json (async job timed out)"
    return {"ok": True, "result": fallback_result}
