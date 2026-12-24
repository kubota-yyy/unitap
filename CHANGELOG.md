# Changelog

## [Unreleased]

- From the execution history (2026-12-05..24, three Macs, 35,682 rows):
  - `compile_check` / `wait_idle` follow the job the Editor saved when the start request is answered late (a long `AssetDatabase.Refresh`); since requests are no longer replayed this had failed 72 times after about 11 s. The start is sent again only when the Editor answers `status` and has no such job.
  - `wait_result` settles relative paths before the command goes to a pool Mac, where they pointed into the home folder (all 66 such waits timed out, 4.7 h), and ends with `editor_exited` when the Editor is gone. `remote pull --wait-change` does the same.
  - `capture` / `capture_editor` / `play --capture-output` on a pool Mac bring the image back to the requested path even when it is outside the mirrored tree (default `/tmp/...` included).
  - Failures keep their reason: transport failures print a JSON error with `--json`, and the history records their code, failures before the command ran (no heartbeat, no pool Mac), `remote release` errors, the sync time and origin of forwarded commands and the duration of each `clone create` step. An error while an Editor starts is no longer reported as `editor_slot_unavailable`.
  - `clone create` cleans up after a failure and retries a submodule without hardlinks; `clone remove` accepts `--name`, removes a create that was killed halfway and, with `--force`, a folder git no longer lists. Folders are cloned with one `clonefile(2)` call (NEK's Library: 24.6 s -> 1.2 s).
  - `refresh` / `reimport` wait up to 300 s instead of 30 s.
  - A lease can name the process its session lives in (`UNITAP_SESSION_PID`) and ends when that process has gone, also on a pool Mac; a killed script used to hold the Editor until the TTL (about 60 refusals). `lease acquire` says who holds the Editor.

- Share the CLI command guard and history path. Check the lease again inside the operation lock and reject competing reservations. Parse spaced project paths consistently on local and remote Macs.
- Retry a mutating request only when delivery has not started. Keep batch Editors and unfinished imports running. Remote cleanup respects active commands and leases and verifies exit before handing a mirror to another session.
- Keep locally changed assets and their metadata together on mirror moves. Check non-ASCII GUID holders and close temporary rsync listings after each transfer.

- From the execution history (2026-11-20..12-05, three Macs): `quit` no longer waits 60s after an AppleEvent that Unity ignores (every quit took ~61s); it waits 15s, or not at all when the AppleEvent fails, then SIGTERM. QA control menus (`/Stop`, `/Cancel`, `/Dump`, plus `controlMenus` regexes in the project's `unitap-qa.json`) are exempt from `qa_repeat_unchanged`. `clone remove` no longer refuses over untracked `.meta` files Unity wrote for committed assets (reported as `discardedUnityMetas`) and names the files when it does refuse; `clone create` warns about committed assets without a committed `.meta`. Remote mirrors bring back what their Editor wrote under `Assets/` (after syncing commands, before the next sync, on `remote release` and bare `remote pull`) instead of letting `rsync --delete` drop it; local edits win and are listed as `writeBackConflicts`. `editor_leased` names the holder, note and seconds left. A CLI from another checkout re-execs the project's own unitap instead of failing with `unitap_copy_mismatch`. `--brief` prints a one-line digest. History rows for `clone`/`remote`/`lease` record their action.
- Follow-ups: `quit` first asks the Editor to `EditorApplication.Exit` (new `exit` Editor command; a few seconds instead of the AppleEvent/SIGTERM path, `result.how: editor_exit`). Remote write-back also applies what the mirror's Editor deleted or moved under `Assets/` (folder listings + `.meta` GUIDs; removed files go to `~/.unitap/write-back-trash/`, entries changed here after the sync or excluded from it stay). `remote pull --wait-change SECONDS` blocks in the mirror until a path differs from the local copy, replacing one-second polling. `wait_result` fills `--run-dir` markers, a missing `--progress` (next to `--done`) and `--after` (now) instead of refusing the call.

- Run on whichever Mac has room: `hosts` probes every Mac in `~/.unitap/hosts.json` (free Editor slots, memory, load, a person at the screen, Unity versions, warm mirrors); with `--host auto` (the default inside Claude Code / Codex sessions once hosts.json exists) work stays on this Mac while it has a slot and otherwise goes to the best pool Mac, where the working tree is rsynced into a per-session mirror with a warm Library. The placement sticks to the agent session, output paths are rewritten and their files pulled back, and `remote place|status|release|sync|pull|prune` manage it. `launch` over ssh starts the Editor in the GUI session through launchd; `UNITAP_NO_FOCUS` keeps it from taking the screen of a Mac someone is using. `test_runs` take the commit from `UNITAP_SOURCE_COMMIT` when the mirror has no git.
- Add `test_runs record|list|summary`: every project's test runner (EditMode, screenshot QA, Automate packs) writes one normalized line per run to this Mac's `~/.unitap/test-runs.jsonl` (`UNITAP_TEST_RUNS_PATH`), recorded under the source project even when run in a clone, so dashboards read one file per Mac. `--from-json` reads a runner's summary.json; Python runners can call `unitap_pkg.test_runs.record_test_run`.
- `quit` no longer reports "Unity is not running" when the process table could not be read (slow `ps` under load is retried, then fails with `process_list_failed`) or when a fresh heartbeat PID is still alive (`unity_quit_unconfirmed`). `editors` shows each Editor's last command, session and `idleMinutes` so Editors left open by finished sessions are easy to spot; the agent guide asks agents to quit their Editors when work ends.
- `editors` adds `uptimeMinutes`, `batchMode` and `staleCandidate` (with `notStaleBecause`): only an interactive Editor used through unitap since it started, idle for 6 hours (`UNITAP_STALE_EDITOR_MINUTES`) and not leased, locked, compiling or in batch mode is a candidate, so an Editor opened by hand or a batch build is never offered for closing.
- Single source of truth: consumers pin this repository as a `<repo>/unitap` submodule and run `<repo>/scripts/unitap`. Commands fail with `unitap_copy_mismatch` when the CLI is not the copy the project's Unity loads (`UNITAP_ALLOW_FOREIGN_CLI=1` overrides); `doctor` reports the CLI/package link, the pinned vs checked-out submodule commit and dirty state.
- `clone create` checks out submodules (e.g. unitap itself) locally in the clone, and `clone remove` refuses to drop unpushed submodule work.
- Run several Unity Editors side by side: `launch` no longer aborts when another project's Editor is running and only terminates this project's Editor (`--kill-all` is an explicit opt-in; `--kill-project-only` is now the default and kept for compatibility).
- `launch --restart` restarts only an unresponsive Editor (stale or frozen heartbeat); add `--force-restart` to restart a healthy one.
- Match Unity processes by exact `-projectPath` (a sibling such as `game--clone` no longer matches `game`, paths with spaces are parsed); focus only the target project's PID instead of falling back to any Unity.
- Ignore heartbeats written for another project (e.g. copied with Library) and stop falling back to cwd/script heartbeats when `--project` is given, so commands never reach a different Editor.
- Add `lease acquire|renew|release|status` to reserve a project's Editor for one session; exclusive commands from other sessions wait or fail with `editor_leased` (`--ignore-lease` overrides).
- Add `clone create|list|remove`: per-session git worktree (or snapshot) next to the source with an APFS-cloned Library and reset Unitap state; removal refuses uncommitted work or unreferenced commits.
- Add `editors` (all running Editors with memory, heartbeat, lock and lease holders) and `quit` (this project's Editor only).
- `compile_check` no longer stops a Play Mode started by another session (`play_mode_in_use`; `--stop-foreign-play` to override).
- Treat `invoke_inspector_action` and `ui_pointer` input actions as exclusive (status/inspect polling stays lock-free).
- Execution history records the session id, caller PID and lock/lease wait times, and rotates at 8MB (`UNITAP_HISTORY_MAX_BYTES`); the Editor rotates `processed-journal.jsonl` and `async-job-history.jsonl` the same way.
- Agent misuse from execution history: `tool_exec compile_check|get_editor_state|set_play_mode|...` point to the CLI command, `execute_menu File/Quit` redirects to `quit`, missing menu items return `menu_not_found` with `didYouMean`, and `unicli_not_found` explains the alternatives.

- Add `wait_result`: wait for a QA script's done/fail file and stop early on new console errors, Play Mode exit (`--require-playing`) or a stale progress file (`--progress --stall`).
- Keep captured console logs across domain reloads (Play enter/exit, compilation) so Play Mode exceptions stay readable after stopping.
- Fix `read_console --since` dropping the UTC `Z` (Json.NET date conversion) and filtering 9 hours early in JST; apply type filters before `--limit`.
- Add Codex discovery: offline `commands`, live cross-backend search, and `describe` parameter/response schemas including project extensions.
- Add `exec` / `eval` aliases sharing the UniCLI bridge, project locks and redacted request history; allow connection and catalog reads during exclusive operations.
- Consolidate C# tool discovery and invocation using Unity TypeCache; document parameters for all 12 built-in tools and reject duplicate tool names.
- Add repository agent instructions and a consumer integration guide.

- Sync the RWD-tested implementation: Unity 6.6 support, operation locks, diagnostics, execution history, UniCLI bridge and git autosync tooling.
- Select one local transport using `UNITAP_TRANSPORT_PREFERENCE` (default file, pipe, tcp); CLI follows the project heartbeat. This replaces the March simultaneous transport selection.


## [2026-03-19]

### Added
- Pipe + file transport alongside the existing TCP transport
- `UNITAP_TRANSPORT=file|pipe|tcp|auto`
- Heartbeat fields for `pipeName`, `pipeSocketPath`, `fileTransportDir`, `availableTransports`, and `pidFile`
- File-based request/response transport for sandboxed clients that cannot open localhost TCP or AF_UNIX sockets

### Changed
- CLI auto transport selection now prefers a usable local transport instead of assuming TCP only
- Compile error capture ignores stale entries after the source file has changed
- Reconnect handling now works across TCP, pipe, and file transport

## [0.1.0] - 2026-03-01

### Added
- Initial public release
- TCP server with automatic startup via `[InitializeOnLoad]`
- Heartbeat monitoring with domain reload recovery
- Editor.log fallback for offline operation
- Python CLI with 18 built-in commands
- Custom tool system via `[McpForUnityTool]` attribute
- 12 built-in tools (find_assets, inspect_hierarchy, capture_gameview, etc.)
- Extension system via `unitap_ext` package
- Cross-platform support (macOS, Windows, Linux)
