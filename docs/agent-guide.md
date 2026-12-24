# Codex 向け Unitap 利用ガイド

Unitap を Unity 操作の共通入口にする。Unity の診断・コンパイル復旧・独自ツールに、UniCLI の汎用コマンドと C# 評価を組み合わせる。UniCLI は任意の外部依存であり、Unitap の配布物にバイナリやサーバーソースを同梱しているわけではない。導入は [unicli-bridge.md](unicli-bridge.md) を参照。

## 最初に機能を調べる

以下の `unitap` はプロジェクトのラッパー（リポジトリ直下の `scripts/unitap`）を指す。導入規約は「プロジェクトへの導入・更新・開発」節。

```sh
# Unity 未起動・UniCLI 未導入でも CLI 自体の一覧が得られる
unitap --json commands

# 実 Editor の独自ツールと UniCLI のコマンドも一括探索
unitap --json commands --live
unitap --json commands --live --search prefab
unitap --json commands --live --backend unicli --search TestRunner

# 一覧の id で引数・型・既定値・実行経路を確認
unitap --json describe cli:compile_check
unitap --json describe tool:find_assets
unitap --json describe unicli:GameObject.Find
```

一覧は短い概要、`describe` は完全なスキーマを返す。CLI のスキーマは実際の argparse 定義（`unitap_ext` の追加コマンドを含む）、ツールは実 Editor の属性、UniCLI は実サーバーの `commands` 応答を正本とする。固定のコマンド数を前提にしない。

名前は `cli:` / `tool:` / `unicli:` で区別する。無修飾の `describe status` は `cli:status` と解釈する。`invocation` はグローバルオプションの後ろに渡す引数配列のひな形であり、必須引数は `describe` の情報で補う。`tool_exec` の `{}` も必要な JSON に置き換える。

探索は Editor を前面化せず、排他待機や再試行を行わない。既定の制限はバックエンドごと5秒（UniCLI の子プロセス終了には追加5秒の猶予）。`commands --live` は一部に接続できなくても取得済みの一覧を返し、`partial: true` と `sources.<backend>.error` に理由を示す。未照会は `available: null`。一部取得成功を全バックエンド利用可能と解釈しない。`describe` の対象が利用できない場合は終了コード1になる。カタログをキャッシュしないため、古い情報を現行の機能として返さない。

## 操作の選び方

| 目的 | 最初に使う入口 |
|---|---|
| Editor の状態・接続障害 | `status` / `diagnose` / `heartbeat` |
| C# 変更の反映・コンパイル確認 | `compile_check --timeout 60000` |
| シーン・Prefab・アセット・一般的な Unity API | `commands --live --search ...` → `describe unicli:...` → `exec ...` |
| ゲーム固有の検証や操作 | `describe tool:...` → `tool_exec --tool ... --params ...` |
| Game View / Editor Window の確認 | `capture` / `capture_editor`、または `capture_sceneview` ツール |
| 既存コマンドで表せない一時的な C# 調査 | UniCLI がある Mac だけ `eval`（`unicli check` で確認）。無ければ Editor フォルダに一時の `[MenuItem]` を書いて `execute_menu`、結果はファイルへ書く |
| UniCLI 導入・接続・バージョン確認 | `unicli check` / `unicli status` |

`exec` / `eval` は UniCLI（`unicli` コマンド）が入った Mac でしか動かない。2026-12 時点で cypher・harry・eipoc のどれにも入っておらず、`eval` は毎回 `unicli_not_found` で失敗していた（eipoc で116回）。

### 出力を短く読む（`--brief`）

`--brief` は `--json` を含み、1行で `ok`・`error`（code・message・hint）・`result` の単純な値だけを出す（長い配列や入れ子は `omitted` に名前だけ）。`| tail` や `| python3 -c json.load` で整形しなくてよい。サブコマンドの後に書いてもよい。全文が要る時だけ `--json` に戻す。`--json` の出力に `2>&1` を付けない（stderr の `[unitap] ...` 進捗行が混ざって JSON として読めなくなる。過去73回）。

```sh
unitap --json exec PlayMode.Status
unitap --json exec GameObject.Find '{"name":"Main Camera"}'
unitap --json tool_exec --tool find_assets --params '{"type":"Prefab","limit":5}'
unitap --json eval 'return UnityEngine.Application.unityVersion;'
unitap --json exec --timeout-ms 180000 TestRunner.RunEditMode --assemblies RabbitPunch.Tests
```

`exec` / `eval` は `unicli exec` / `unicli eval` と同じ実装を使う。グローバルの `--project` / `--json` / `--no-wait-lock` はサブコマンドの前、`--timeout-ms` は実行対象名や C# の前に置く。長い形は `unicli --timeout-ms 180000 exec ...`。子 CLI に別の `--project` / `--timeout` を渡せない。

UniCLI コマンドの引数調査には `describe unicli:NAME` を使う。`exec NAME --help` は UniCLI がテキストを返すため、JSON ブリッジでは不正応答扱いになる。未導入の UniCLI と不正な引数は、Editor の lease・排他ロックを待つ前に失敗を返す。`unicli_not_found` が出たら同じ呼び出しを繰り返さず、利用プロジェクトの導入方針と `commands --live` の利用可能な経路を確認する。

## 成功・失敗を判断する

- JSON の最上位 `ok` とプロセス終了コードを確認する。UniCLI の生データは `result.response` に残る。
- テストは `result.response.data` の集計も確認する。`total > 0`、`failed == 0` が必要。0件はテスト成功の証拠にならない。想定の assembly と件数を照合する。
- ビルドは返却結果とローカル成果物、画面変更は保存 capture の目視まで確認する。
- pending / jobId は開始の証拠であり完了ではない。該当ツールの polling スキーマに従う。プロジェクト固有の `run_automate_test` / `run_playmode_test` ラッパーは、カタログに存在するときだけ利用する。
- タイムアウト後も Unity 側処理が継続する場合がある。状態・ログを調べ、同じ変更を自動再送しない。別バックエンドによる同一操作の再送もしない。
- メニュー等で開始した Play Mode の QA スクリプトは `wait_result` で待つ。開始前の Unix timestamp を `--after` に渡し、前回の完了・失敗・進捗ファイルを除外する。`--progress` と `--start-timeout` を併用すると、新しい進捗が出ない QA を `not_started` で打ち切れる。メニュー実行の `ok` を確認してから待機し、スクリプト側は開始時と各段階で進捗ファイルに追記する。マーカーのパスは絶対パスを推奨する。
- `--run-dir <QAの実行フォルダ>` を渡すと `done.txt`・`failure.txt`・`progress.txt` を自動で埋める。`--stall`・`--start-timeout` に `--progress` が無ければ `--done` と同じフォルダの `progress.txt` を使い（無ければその2つを外す）、`--start-timeout` に `--after` が無ければ今の時刻を使う。埋めた内容は `result.autoFilled` と stderr に出る（以前は引数エラーで止まっていた）。
- `wait_result` は `result.reason` に `done` / `failure_file` / `console_error` / `play_mode_exited` / `not_playing` / `not_started` / `stalled` / `editor_exited`（Editor が終了した）/ `timeout` を返す。相対パスは今いるフォルダ、無ければ対象プロジェクトから探す（別の Mac で動く時も同じ）。成功は `done` のみ。失敗時は `ok: false`、終了コード1、`error.code: wait_result_<reason>` となり、詳細は `result` に残る。同じ実行の完了・失敗ファイルが両方あれば失敗を優先する。`--after` を省略した既存の呼び出しではファイルの新旧を区別しない。
- Unity は入れ子のコルーチン（`yield return OtherEnumerator()`）内の例外をログに出すだけで、親は再開も失敗もしない。QA スクリプトの外側で try/catch する場合は、入れ子の IEnumerator も自前で MoveNext して例外を失敗ファイルに書く。
- `read_console` のログはドメインリロード（Play の開始・停止、コンパイル）をまたいで保持される。`compile_check` は実行時にクリアする。`--since` は UTC の ISO8601（`Z` 付き）で指定する。
- UniCLI eval がコンパイルに失敗したらエラーを確認し、必要に応じて `compile_check` 後に状態を再確認する。eval のコード変更と Editor の復旧を区別する。

`exec` / `eval` は既存の `Library/Unitap/.editor-op.lock` を保持し、同じ正規化プロジェクトをロック・cwd・`UNICLI_PROJECT` に使う。汎用コマンドの副作用は自動推測せず、全 exec / eval を排他にする。`unicli check/status/commands` と機能探索はロックを取得しない。独自ツールの排他は既存のツール別ポリシーに従い、カタログの `lockPolicy` に表示する。

QA 開始前に時刻を記録し、その後にメニュー実行と成功確認を行う。例えば Python の `time.time()` で得た値を `<started>` に渡す。

```sh
unitap --json wait_result --done <dir>/done.txt --fail <dir>/failure.txt --progress <dir>/progress.txt --after <started> --start-timeout 15 --stall 30 --require-playing --timeout 300
```

`--after` 指定時のコンソール監視もその時刻から始まる。開始確認や停滞の時間は、Unitap が待機を始めた時点・進捗の変更を検知した時点から単調時計で計測する。エラー検出と Editor への状態照会は従来どおり行い、開始待ち中でも検出した失敗は先に返す。

排他は Unitap を経由する処理にのみ有効。非同期処理が開始応答を返した後までロックが継続する保証はない。`compile_check` / `wait_idle` は取り込みで開始の応答が遅れても、Editor が保存したジョブを見つけて待ち続ける（送り直すのは、Editor が空いていてジョブも無い時だけ）。他の操作が `outcome_unknown` / `connection_lost` で終わった時は、実行された可能性があるので Editor の状態を見てから繰り返す。

履歴は `Library/Unitap/execution-history.jsonl`（8MB で `.1.jsonl` に 1 世代だけ退避。`UNITAP_HISTORY_MAX_BYTES` で変更、0 で無制限）。各行にセッション ID・lock/lease 待ち時間を残し、終了コードが非0なら成功として記録しない。`wait_result` はマーカーのパス・待機条件・終了理由・経過秒・開始検知の有無を記録する。exec / eval は backend・operation・コマンド名・timeout のみを要求情報に記録し、C# 本文や追加引数を記録しない。機能探索は履歴を増やさない。

## テスト結果を記録する（test_runs）

- EditMode・撮影QA・Automate など、プロジェクトごとに作りの違うテストの結果を、流し終えるたびに `test_runs record` で1行ずつ残す。置き場所はこの Mac の `~/.unitap/test-runs.jsonl`（`UNITAP_TEST_RUNS_PATH` で変更、8MB で `.1.jsonl` に1世代退避）。clone で流した分も元のプロジェクト（`clone.json` の source のフォルダ名）として記録するので、clone を消しても残る。
- 1行は `{schema: 1, project, host, kind, suite, trigger, status, startedAt, completedAt, seconds, total, passed, failed, skipped, failures[≤10], commit, branch, session, runDir}`。`kind` は `unit` / `qa` / `automate` / `smoke` など、`suite` はメニュー・pack・フィクスチャの正規表現・label。`status` は `passed` / `failed` / `cancelled` / `error` / `timeout` / `skipped`（`done`・`success` なども受け付けて揃える）。`trigger` は `manual` / `nightly` / `release` / `repair` / `ci`（既定は `UNITAP_TEST_TRIGGER`、無ければ manual）。
- 結果を JSON に書くランナーは `--from-json <summary.json>` で読ませる（`kind`・`suite`/`menu`/`label`/`pattern`・`status`・`startedAt`・`seconds`・`total`/`passed`/`failed`/`skipped`・`failures`/`failure`）。フラグを付けた項目はフラグが勝つ。Python のランナーは `unitap_pkg.test_runs.record_test_run(...)` を直接呼んでよい。記録に失敗してもテストの成否は変えない。
- 読むのは `test_runs list [--since 7d] [--kind] [--suite]` と `test_runs summary [--since 30d]`（プロジェクト×種類ごとに、最後の実行・suite数・失敗中の suite）。既定は `--project` のプロジェクトだけで、`--all-projects` でこの Mac の全部。Editor は使わず、ロックも取らない。

```sh
unitap --json test_runs record --kind qa --suite "NEK/QA/Home health notice" --status done --seconds 15.8 --run-dir .tmp/qa-runs/<id>
unitap --json test_runs record --from-json .tmp/qa-runs/<id>/summary.json --trigger nightly
unitap --json test_runs summary --all-projects
```

## 複数 Editor・複数セッションで使う

1 台の Mac で複数プロジェクトの Editor を同時に動かしてよい。Unitap は対象を `--project` の Editor だけに限定する。

- `launch` は他プロジェクトの Editor を終了しない。終了するのは同じプロジェクトの Editor だけ。別プロジェクトも止めたい場合だけ `--kill-all` を明示する（他セッションの作業を壊すため通常は使わない）。
- `launch --restart` は heartbeat が止まった・凍結した Editor、または ProjectVersion.txt と違う Unity で開いている Editor だけを再起動する。コンパイルが進まない等、応答はあるが壊れている Editor の復旧には `--restart --force-restart` を使う。応答している Editor は `restartSkipped: true` を返して残す。
- Editor の終了は `quit`（このプロジェクトの Editor だけ）。まず Editor に `EditorApplication.Exit` を頼み、数秒で終わる（JSON の `result.how: "editor_exit"`、待つのは最大30秒 `UNITAP_EDITOR_EXIT_WAIT_SECONDS`）。応答しない Editor・この命令を持たない古い unitap の Editor だけ、AppleScript の quit を15秒（`UNITAP_UNITY_QUIT_TIMEOUT_SECONDS`）待って SIGTERM で閉じる（AppleEvent 自体が失敗した時は待たない。以前は毎回60秒待っていた）。コンパイル・取り込み中は完了を待ち、待機中に状態が分からなくなった場合や時間切れ（既定120秒）、batchmode の場合は閉じずに `editor_busy` を返す。`execute_menu File/Quit` は拒否される。プロセス一覧を取れなかった時は `process_list_failed`、一覧に無いのに新しい heartbeat の PID が生きている時は `unity_quit_unconfirmed` で失敗し、「起動していない」と誤って成功しない。
- `focus` / `compile_check` の前面化は対象プロジェクトの PID だけを扱い、見つからなければ別の Unity を前面化せず失敗する。
- `editors` でマシン上の全 Editor（プロジェクト・PID・メモリ・起動からの分数 `uptimeMinutes`・`batchMode`・heartbeat・排他ロック・lease 保持者・最後の操作 `lastCommand` と `idleMinutes`・置き忘れ候補 `staleCandidate`）を確認できる。
- **作業が終わったら Editor を閉じる。** 報告の前に、自分が起動・使用した Editor（clone は必ず）を `quit` し、`editors` で消えたのを確かめる。ユーザーの返事待ちで止まる時も閉じる（開いたままの Editor が何日も残り、メモリと CPU を使い続けるため）。
- 自分が使っていない Editor は、`staleCandidate: true` のものだけ終わったセッションの置き忘れとして閉じてよい。候補になるのは、起動後に unitap で操作され、最後の操作から6時間（`UNITAP_STALE_EDITOR_MINUTES`）過ぎ、lease・排他ロック・コンパイル中・取り込み中・batchmode のどれでもない Editor だけ。起動後に unitap の操作が無い Editor（手で開いたもの）は候補にしない。候補でない理由は `notStaleBecause` に出る。
- QA メニュー（パスに `/QA/` を含む `execute_menu`）は、前回その同じメニューを流した時から Assets・Packages・ProjectSettings が何も変わっていなければ `qa_repeat_unchanged` で拒否される。同じQAをコードを変えずに繰り返さず、前回の結果ファイルの失敗内容と撮影を見て直してから流す。前回の実行が Editor の不調などで結果を出さずに終わった時だけ `--allow-repeat` を付ける。記録は `Library/Unitap/qa-runs.json`。対象のパターンは `UNITAP_QA_MENU_PATTERN`、無効化は `UNITAP_QA_REPEAT_GUARD=0`。結果を出さない操作メニュー（`/Stop`・`/Cancel`・`/Dump` で終わるもの、およびプロジェクト直下 `unitap-qa.json` の `controlMenus` に正規表現で書いたもの。例：隔離 Play の開始）はこの判定から外れ、何度でも流せる。`UNITAP_QA_CONTROL_MENU_PATTERN` で既定の正規表現を置き換えられる。
- 起動・コンパイル中の既知のダイアログ（Enter Safe Mode? は Ignore、Corrupted Library は Rebuild、外部変更されたシーンは Reload、UI Toolkit Particles は Cancel、Unity 6.6 で初回に出る Importing N scoped registries は Close）は、Editor コマンドの間に動く監視が、開いているすべての Editor について自動で押す（macOS のアクセシビリティ権限が必要）。AppleEvent は5秒上限。監視は巡回ごとに印を更新し、20秒以上更新がない監視（印のない旧版も含む）は次のコマンドで終了・再起動する。起動・heartbeat復旧・`compile_check` の待機中も5秒間隔で同期確認する。押したものはJSONの `dismissedDialogs`、Safe Modeを押した時は `hint` に記録する。Safe Mode が出たのはコンパイルエラーがある合図なので、続けて `compile_check` / `read_console` でエラーを直す。
- 手動の `unitap --json dismiss_dialogs` は全Editorを1回走査し、`dismissedDialogs`・`remainingDialogs`（文言・ボタン・PID）を返す。未知のボタンは押さない。既知のボタンが見つかったのに押せなかった場合は `editor_dialog_blocking` で待機を打ち切る。走査自体は15秒上限で、失敗時は `editor_dialog_scan_failed`・`scanError` を返す（自動待機では `scanError` を添えて接続確認を続ける）。
- Editor の heartbeat が `None`・stale のまま起動待ちが進まない時は、同じ待ちを繰り返さない。`editors` で対象 PID を確かめ、ダイアログが残っていないかを見る（例：System Events で `name of every button of every window of (first process whose unix id is <PID>)`。同名プロセスは保存した参照だと最初の Unity に解決されるので、PID で毎回指定する）。既知のダイアログなら上の監視と同じボタンを押して続ける。未知のダイアログ・押してはいけないもの（保存の確認など）は押さず、画面の内容を添えてユーザーに知らせる。
- `--project` を明示した時は、そのプロジェクトの heartbeat だけを使う。Library ごと複製したプロジェクトに残った元 Editor の heartbeat（`projectPath` 不一致）は無視する。

同じプロジェクトを複数セッションが使う場合は、次のどちらかを選ぶ。

メニュー実行や undo などの変更操作で送信後に応答が途切れると、`not replayed` を返す。実行済みの可能性があるので、結果ファイルや Editor の状態を確かめてから再実行を判断する。接続前の失敗や状態照会なら自動で再接続する。

**順番に使う（lease）**: 一連の Editor 操作（play → 操作 → capture → stop 等）の前に占有を宣言する。lease 中は他セッションの排他コマンド（play / stop / compile_check / launch / tool_exec の入力操作など）が待機し、`--no-wait-lock` では `editor_leased` で失敗する。状態参照（status / read_console / heartbeat / ui_pointer status）は妨げない。所有者は `UNITAP_SESSION`、未設定なら Claude Code / Codex / AGY（`ANTIGRAVITY_CONVERSATION_ID`） / StarSession のセッション ID で識別する。

```sh
unitap --json lease acquire --ttl 1800 --note "PlayMode QA: shop"
# ... 排他コマンドを実行するたびに期限が延長される ...
unitap --json lease release
unitap --json lease status
```

`editor_leased` のメッセージと `details` には持ち主・メモ・残り秒数（`secondsLeft`）が出る。すぐ同じコマンドを打ち直しても同じ失敗になるので、待つなら `--lock-timeout 900` のように待ち時間を延ばし、`sleep` ループを書かない。競合する lease と排他ロックの待ち時間は、それぞれ既定30秒。長く待つ予定がある場合だけ、サブコマンドの前に `--lock-timeout 1800` などを明示する。lease 自体の有効期限（`--ttl`、既定1800秒）とは別の値。取得できなかった場合も履歴に待機時間を残す。lease ファイルの更新用ロックを取得できなければ `lease_file_busy` で終了し、lease を変更しない。

他セッションの排他操作中は新しく予約できない。操作ロックを待つ間に別の予約が入った場合も、実行直前に `editor_leased` で止まる。終了し忘れた lease は期限で自動失効する。スクリプトが自分専用の `UNITAP_SESSION` を付ける時は `UNITAP_SESSION_PID=<自分のPID>` も渡す。そのプロセスが途中で強制終了されると、期限を待たずに lease が外れる（別の Mac の Editor でも、プロセスのいる Mac から見つけて外す）。所有セッションが既に存在しない場合だけ `lease release --force` または各コマンドの `--ignore-lease` を使う。

**並行に使う（clone）**: セッションごとに作業用プロジェクトを作り、別 Editor で開く。git リポジトリでは worktree、Library は APFS clone（容量をほぼ使わず数秒）で複製するため、初回起動の再インポートをほぼ省ける。複製先は元（worktree ではリポジトリ）の兄弟 `<name>--<label>` に置き、`file:../../pkg` の相対参照を保つ。

clone の並行起動も Mac 全体の Editor 上限に従う。`launch` は物理メモリ GiB / 24 の切り捨て（最低 1、`UNITAP_MAX_EDITORS` の正整数で上書き）以上、または `memory_pressure` の free が 15% 未満なら、既定で最大 1800 秒待つ（理由は stderr に 1 分ごと）。`--wait-slot-timeout <秒>` で待機時間を指定し、`--no-wait-slot` なら直ちに `editor_slot_unavailable` を返す。`--no-wait` は起動確認だけを省略し、空き待ちは省略しない。AssetImportWorker は数えず、再起動する同一プロジェクトの Editor は枠の計算から除く。メモリ取得失敗時も起動を待つ。swap 使用量は診断用に表示し、使用量だけでは起動を止めない。`editors` と `doctor` の `editorSlots` で上限・現在数・メモリを確認できる。待たされても他の Editor を勝手に閉じない。

```sh
unitap --json clone create --name qa-shop                 # HEAD の worktree（detached）
unitap --json clone create --name fix-a --branch fix/a    # ブランチを作る
unitap --json clone create --name wip --include-uncommitted  # 未コミット変更も複製
unitap --json --project <clone> launch
unitap --json clone list
unitap --json --project <clone> quit
unitap --json clone remove --name <label>  # または --dest <clone>               # 未コミット変更・未参照コミットがあれば拒否
```

`clone create` は途中で失敗したら作りかけを片付ける。強制終了で残った作りかけは `clone remove --name <label> --force` で消せる。git の worktree 登録が無くなったフォルダは未コミット変更を確かめられないので、中を見てから `--force` を付ける。結果の `seconds` に段階ごとの秒数が出る。

`clone remove` は、git が追跡している資産の横に複製の Editor が書いた未追跡 `.meta`（元リポジトリに `.meta` が commit されていない資産）だけなら止めず、`discardedUnityMetas` に出して消す。それ以外の変更があれば、ファイル名を添えて拒否する。`clone create` は `.meta` が git に無い資産を `warnings` に出す（複製ごとに別の GUID になるので、元の checkout の `.meta` を commit する）。別の checkout の `scripts/unitap` で clone を指した時は、その clone が読み込む unitap の CLI に自動で切り替えて実行する。

gitignore 済みで Unity が必要とするファイル（SDK・symlink 等）も複製し、元リポジトリ内を絶対パスで指す symlink は複製内の同じ場所へ張り替える（元のファイルを複製の Editor が書き換えないため）。元の外を指す symlink は共有のまま残り、`warnings` に件数が出る。複製は ProjectSettings（companyName / productName）が元と同じため、Play Mode の PlayerPrefs と `Application.persistentDataPath` を元の Editor と共有する。セーブデータを書き換える Play 検証を並行させる場合は、プロジェクト側の隔離手段（検証用データ保存先など）を使う。clone の実機ビルド・アプリ ID の扱いは利用プロジェクトの規約に従う。compile_check は Play Mode を止めてから実行するが、別セッションが `play` した Play Mode は止めずに `play_mode_in_use` で失敗する（止めてよい場合だけ `--stop-foreign-play`）。

## 空いている Mac で動かす（hosts / remote）

1台の Editor 枠（上の上限）が埋まっている時は、別の Mac（プール）で同じ作業を続ける。プールは `~/.unitap/hosts.json`（`UNITAP_HOSTS_FILE` で変更）に書く。各ホストは `ssh`（`user@host.local`、鍵でパスワードなし）、任意で `maxEditors`・`priority`（大きいほど優先）・`reserved`（`[{"from":"23:00","to":"07:30","why":"..."}]` の時間帯は新しく振り分けない）・`interactive`（人が画面を使う Mac。使用中は後回しにし、Editor を前面に出さない。`avoidWhenActive: true` なら使用中は使わない）・`disabled`。

- **既定の動き**: hosts.json があり Claude Code / Codex / AGY / StarSession のセッション内（`CLAUDE_CODE_SESSION_ID`・`CODEX_THREAD_ID`・`ANTIGRAVITY_CONVERSATION_ID` 等がある）なら `--host auto` と同じ。Unity の作業を始めるコマンド（`launch`・`compile_check`・`execute_menu` など）は、この Mac で対象プロジェクトの Editor が動いていれば（他セッションの lease 中を除く）、または空き枠とメモリ 20% 以上があればこの Mac で動く。どちらも無い時だけ、空き枠・メモリ・優先度・人の使用・暖まった複製の有無で選んだ Mac へ回す。どこも空いていなければこの Mac で従来どおり枠を待つ。
- **決まった場所は続くコマンドにも効く**: 回した先はエージェントのセッション×プロジェクトごとに `~/.unitap/remote-placements.json` へ記録され、以後のコマンド（`status`・`wait_result`・`quit`・`lease`・`editors` を含む）は `--host` を付けなくても同じ Editor へ届く（12時間使わなければ失効）。この Mac で動かしたい時だけ `--host local`（または `UNITAP_HOST=local`）。特定の Mac は `--host eipoc` のように名前で指定する。
- **作業ツリーの写し**: 回した先には `~/.unitap/remote/<key>/<label>/` に複製（mirror）を1セッション1つ持つ。プロジェクトを読むコマンドの前に毎回、未コミット・未追跡を含む作業ツリーを rsync する（Library・Temp・Logs・obj・.tmp・Build・IOS_Distribution*・.git は送らない。UserSettings は複製を作る時に一度だけ写し、以後は複製の Editor のものを残す）。共通の親の中を絶対パスで指す symlink（RWD の MasterDB → rwd-master など）は rsync から外し、複製の中の同じ場所を指すよう一度だけ張り替えて以後は触らない（毎回張り替えると、その間に動いている Editor が「Opening file failed」で止まるため）。
- **置き忘れの Editor**: 写しの持ち主のセッションが2時間 unitap を使っていない（`release` を忘れた）写しの Editor は、`remote reap` が閉じる。写しでコマンドや batchmode が動いている間は回収・削除を見送る。終了を確認できない写しも別セッションに割り当てない。`remote release` が `mirror_busy` を返したら、作業が終わったかを確認してから再度解放する。cypher の launchd（`com.nilone.unitap.reap`）が30分ごとに `~/.agent-rules/unitap/reap-pool.py` で全 Mac へ流す（launchd は外付けボリュームの checkout を読めないことがあるため、unitap が `~/.unitap/remote_helper.py` に最新の helper を置き、それを送る）。`--dry-run` で対象だけ見られる。`file:` 参照のパッケージがプロジェクトの外にあれば、共通の親から同じ相対配置で送る。初回はプロジェクトと Library を送るので数分かかり、2つ目以降の複製は既存の複製から APFS clone で作る。プロジェクト直下の `unitap-remote.json` で `sync`（追加で送るパス。プロジェクトからの相対）と `exclude`（rsync の除外パターン）を足せる。`shared` は共通の親の隣にあり全 clone で共有するフォルダ（RWD の `../rwd-remote-asset`）で、各 Mac の `~/.unitap/remote/<key>/<名前>`（写しの隣）へ、中身が変わった時だけ送る。`only` で送る子フォルダを絞り、その中の `{version}` は `versionFrom`（プロジェクト内ファイルへの正規表現。`slug: true` で英数字以外を `-` に）から決まる。手元に無ければ `ERROR shared folder missing` を出す。
- **写しの Editor が書いたファイルを戻す**: 写しの Editor が `Assets/` に書いたファイル（設定の再生成・新しいスクリプトの `.meta` など）は、同期するコマンドの直後・次の同期の直前・`remote release`・引数なしの `remote pull` で手元へ戻る（JSON の `remote.wroteBack`）。戻すのは、印（前回の同期）以降に手元で変えていないファイルと、手元に無く git も追跡していない新しいファイルだけ。手元で消した追跡ファイルは戻さない。両方で変わったものは `writeBackConflicts`、`ProjectSettings/`・`Packages/` の変化は `mirrorOnlyChanges` に名前だけ出す（必要なら確かめて手で取る）。300件を超えたら戻さず `writeBackSkipped`。別セッションが前に使った写しのファイルは戻さない。移動元の本体・`.meta` のどちらかが手元で変わっていた場合や移動先に既存ファイルがある場合は、両方を保護して `mirrorDeletesKept` に移動先を記録する。
- **写しの Editor が消した・動かしたものも手元に反映する**: 写しの Editor が `Assets/` で消したファイル・フォルダは手元からも外し（`remote.deletedHere`）、消さずに `~/.unitap/write-back-trash/<日時>-<key>/` へ移す（`remote.trash`）。手元で前回の同期の後に作った・変えた・動かしたもの（mtime か ctime が新しい）と、同期から外している場所（`unitap-remote.json` の `exclude`）は消さない。動かした資産は `.meta` の GUID で見分け、新しい場所を戻して古い場所を外す。両方で変わっていた移動は `mirrorDeletesKept`、100件を超える削除は `mirrorDeletesSkipped` で何もしない。
- **写しの結果を待つ**: `remote pull --wait-change 秒 <パス…>` は写しの側でパスが手元の写しと変わるまで（最大その秒数）待ってから、変わったものだけ取る（JSON の `changed`・`waited`）。待つ間に写しの Editor が終了したら、最大秒数を待たず `editor_exited` で失敗する。1秒ごとの `remote pull` を繰り返さない（`admin/check.py` などはこれで待つ）。
- **結果**: 出力中の複製内のパスは手元のパスへ書き換え、名前の出たファイル・フォルダ（git 管理外）は手元の同じ場所へ持ち帰る。JSON 出力には `remote`（host・label・持ち帰ったパス）が付く。スクリプトが結果ファイルを自分で待つ時は `remote pull <手元のパス>...` で取り寄せる。引数の手元の絶対パスは複製内のパスへ直して渡す（相対パスは直さない）。QA の繰り返し防止（qa_repeat）は手元の git で判定する。`test_runs` は回した先の Mac に `origin`・`mirror` 付きで残る。
- **始める前に決める**: lease を取ってから QA を流すスクリプトは、先に `remote place` を呼ぶ（`launch` と同じ判断で場所を決めて同期する。手元なら `placement: null`）。以後の `lease acquire` も同じ Editor に掛かる。
- **終わる時**: `remote release` で回した先の Editor を閉じて複製を手放す（手元なら何もしない）。複製は残り、次のセッションが暖まった Library のまま使う。2時間触られていない複製の Editor は、別セッションが複製を取る時に閉じられる。`remote prune --days 14` で長く使っていない複製を消す。
- **見る**: `hosts` で全 Mac の空き枠・メモリ・負荷・人の使用・Unity バージョン・複製と、今ならどこに置くか（`recommended`）。`remote status` でこのセッションの置き場所。
- **回した先での起動**: ssh 越しの `launch` は、ログイン中ユーザーの GUI セッションへ launchd ジョブ（`gui/<uid>`）で Editor を起動する（ssh から直接起動した GUI アプリは WindowServer に繋がらず落ちる）。`UNITAP_GUI_LAUNCH=1/0` で強制・無効。`UNITAP_NO_FOCUS=1` は Editor の前面化をすべて止める（interactive ホストへ回した時は自動で付き、起動直後に Editor が前に出たら元のアプリへ戻す）。
- 回した先にも同じ Unity バージョンが要る（`/Applications/Unity/Hub/Editor/<version>`）。無い Mac は選ばれない。

```sh
scripts/unitap --json hosts                     # どの Mac が空いているか
scripts/unitap --json compile_check             # 手元が埋まっていれば自動で空いた Mac へ
scripts/unitap --json --host eipoc launch       # 名前で指定
scripts/unitap --json remote status
scripts/unitap --json remote pull .tmp/qa-runs/latest.txt
scripts/unitap --json remote release            # 作業の終わりに
```

## 独自ツールにも説明を付ける

```csharp
[McpForUnityTool("my_tool", Description = "Explain the concrete operation")]
[Unitap.UnitapToolParameter("assetPath", "string", "Asset path under Assets", Required = true)]
[Unitap.UnitapToolParameter("limit", "int", "Maximum returned items", DefaultValue = "20")]
public static class MyTool
{
    public static object HandleCommand(JObject parameters) { /* ... */ }
}
```

クラスへの `UnitapToolParameter` は JObject 引数を文書化するための属性であり、入力の検証や既定値の設定はハンドラー側の責任。既存のフィールド・プロパティ用 `ToolParameterAttribute` も利用できる。`tool_list` / `list_custom_tools` / `tool_exec` は同じレジストリを参照する。重複名の実行は `ambiguous_tool` で失敗し、候補クラスを返す。プロジェクトの独自ツールが属性を持たない場合は引数一覧が空になるため、そのツールのソースやプロジェクト文書を確認する。

## プロジェクトへの導入・更新・開発（1 つの正本を submodule で使う）

unitap の正本は `git@github.com:kubota-yyy/unitap.git` だけ。各プロジェクトはこれを **git submodule として固定したコミット**で使い、ファイルのコピー（vendor）や別プロジェクトの unitap の参照をしない。

| 項目 | 規約 |
|---|---|
| 置き場所 | Unity プロジェクトを含む git リポジトリの直下 `unitap/`（submodule） |
| Unity からの参照 | `Packages/manifest.json` の `"com.nilone.unitap": "file:<Packages から unitap への相対パス>"`。例: リポジトリ直下が Unity プロジェクトなら `file:../unitap`、`<repo>/game/` なら `file:../../unitap` |
| 実行入口 | リポジトリ直下の `scripts/unitap`（`--project` を固定したラッパー）。プロジェクト拡張（`unitap_ext`）はラッパーが読み込む |
| 一致確認 | `scripts/unitap --json doctor`。CLI と Unity が読むコピーが違うと各コマンドは `unitap_copy_mismatch` で止まる |

導入（新しいプロジェクト）:

```sh
git -C <repo> submodule add git@github.com:kubota-yyy/unitap.git unitap
git -C <repo> config submodule.recurse true          # pull/checkout で submodule も追従（各 clone で 1 回）
# Packages/manifest.json に "com.nilone.unitap": "file:../unitap"（相対パスは配置に合わせる）
mkdir -p <repo>/scripts && cat > <repo>/scripts/unitap <<'SH'
#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
exec python3 "$ROOT/unitap/cli/unitap.py" --project "$ROOT/<unity-project-dir>" "$@"
SH
chmod +x <repo>/scripts/unitap && <repo>/scripts/unitap --json doctor
```

別マシン・新しい clone では `git submodule update --init unitap`。`doctor` が `matchesPinned: false` を返したら、親が固定したコミットと実際のチェックアウトがずれている。

更新（新しい unitap を取り込む）: `git -C <repo> submodule update --remote unitap` → `scripts/unitap --json compile_check` と主要な確認 → 親リポジトリで `unitap`（ポインタ）と必要なら `packages-lock.json` を commit。各プロジェクトは自分の都合の良い時に更新する。

unitap 自体を変更する: そのプロジェクトの `unitap/` の中でブランチを切って編集・テスト（`PYTHONPATH=cli python3 -m unittest discover -s cli/tests -q`）・commit し、unitap を push してから親のポインタを commit する。C# を変えると、その unitap を読む開いている Editor がすべて再コンパイルされるため、作業中の Editor に影響させたくない場合は `clone create` した複製で検証する。他プロジェクトへコピーして直さない。

UPM パッケージ内の AGENTS.md が、利用プロジェクトで作業するエージェントに読み込まれるとは限らない。利用プロジェクトの AGENTS.md / CLAUDE.md に次を置く（パッケージ導入時に自動上書きしない）。

> Unity 操作はこのリポジトリの `scripts/unitap` だけを使う（unitap は `unitap/` の submodule。他プロジェクトや別コピーの unitap を使わない・コピーしない）。まず `scripts/unitap --json commands --live --search <用途>`、`describe <id>` で操作と引数を確認する。複数 Editor・複数セッションの規約は `unitap/docs/agent-guide.md`。

### uGUI の実座標による反応検証

`describe tool:ui_pointer` で仕様を確認してから、Play Mode の Game View 座標（左下原点）を渡す。
`inspect` は EventSystem の Raycast 上位候補を返す。`down` → `up` は別フレームの押下・解放を送り、両方の最上位クリック先が一致した場合だけクリックする。`click` は同一フレームの押下・解放。Button.onClick の直接呼び出しではないため、手前の暗幕、Raycast 無効、表示領域外などを検証できる。ドラッグ・スクロール・マルチタッチは対象外。

処理は Game View の画面サイズが有効なゲームフレームへ予約される。`_mcp_status: pending` の場合は同じツールの `{"action":"status"}` を取得する。Editor を前面にするか対象アプリの `runInBackground` を有効にし、ポーズを解除する。検証時の一時設定は終了時に戻す。
