# agent-desktop 報告

1280×800仮想デスクトップエージェントの最小構成をワークスペース化し、
音声入力を分離したうえで、ロジック検証とGitHub Actions（Intel）での
ネイティブ層検証まで進めた報告です。

- リポジトリ: https://github.com/ysk-agent/agent-desktop （公開）
- ローカル: `~/workspace/agent-desktop/`

## 構成

| ファイル | 役割 |
|---|---|
| `AGENTS.md` | エージェント向け最小ガイド。スキーマは `actions.py` を参照 |
| `actions.py` | `class Actions` がスキーマ兼エグゼキューター。KDL 1行を `getattr` で動的ディスパッチし、型キャストして `CGEventPostToPid` でバックグラウンド実行 |
| `kdl_subset.py` | KDLサブセット文法のパーサとエスケープ（後述） |
| `desktop.py` | `CGVirtualDisplay` 1280×800@60Hz（キャプチャは低FPSにペーシング）＋透明マルチカーソルオーバーレイ＋`AXUIElement` → ネストKDL抽出＋JPEGスクショ |
| `bridge.py` | Muse Ember 1.1 投機的プリフィル（発話開始でスクショ＋UI KDL＋memory/logsを送り `ok` でKVキャッシュを温める）、SSEストリーム実行、`expect` 未達時の自動リトライ、音声割り込み時に `interrupt { dropped ... }` を `logs/events.kdl` へ記録 |
| `input_server.py` | 音声入力の境界。JSON Linesイベントを受けるサーバー（音声依存なし） |
| `voice_client.py` | 音声入力生産者向けの依存なし参照クライアント |
| `main.py` | コア起動口（仮想ディスプレイ＋オーバーレイ＋ランナー＋入力サーバー） |
| `memory.kdl` / `logs/events.kdl` | 長期記憶／イベントログ（初期は空） |
| `tests/test_core.py` | ロジック単体テスト（ネイティブ層スタブ） |
| `scripts/native_smoke.py` | macOSネイティブ層スモーク検証 |

依存関係は `pyproject.toml` に記録し、uvで扱います
（pyobjc系はdarwin限定マーカー付き）。元のコードからの変更は、
検証で見つかった欠陥の修正（仮想ディスプレイ1×1、KDLの静かな誤解釈、
`bridge.py` のimport欠落とファイル未クローズ）が中心です。

## 音声入力の分離（決定事項）

マイク・VAD・STTはコアとは別プロセスとし、依存関係もマイク権限も
コアに持ち込みません。コアは `127.0.0.1:8765` で次のイベントだけを受けます。

```json
{"type": "voice_start"}
{"type": "voice_end", "text": "ブラウザを開いて"}
```

- `voice_start`: VADが発話（実行中の割り込み含む）を検知した瞬間に送る。
  プリフィルを発話と重ねるための信号。
- `voice_end`: 確定テキストを運ぶ。
- イベントは実行完了を待たずにディスパッチするため、割り込みの
  `voice_start` が実行中の `voice_end` の後ろにキューイングされない。

これにより「sherpa-onnxのmain.pyか、Freefall向けFastAPIか」という二択は
消え、どちらもこのプロトコルを話す生産者の1つになります。
sherpa-onnxはモデルではなくランタイムで、Moonshine Tiny ja
（27Mパラメータ）＋Silero VADをオフライン実行する候補です。
生産者をどれから作るかは未決です。

## ロジック検証（VM上で実施済み）

`tests/test_core.py` 13件、全件合格（約1.2秒）。Intel CIでも同じ13件と
ネイティブスモーク全項目PASSを確認済みです。

```bash
uv run --no-project python -m unittest discover -s tests -v
```

Quartz、OpenAIクライアント、`desktop.py` をモジュール境界でスタブ化し、
以下を検証しています。

- KDLディスパッチと型キャスト（位置引数／キーワード引数、`enter=true`）
- ウィンドウマップからのPID解決と表示原点オフセット
- 音声入力プロトコル（割り込みがキューに詰まらないこと、不正イベントのエラー応答）
- 投機プリフィルでメッセージ列（system／スクショ＋UI KDL／assistant `ok`）が組まれること
- ストリーム実行と `events.kdl` への `user` / `exec` 記録
- `expect` 未達時のリトライ
- 割り込みキャンセルと `interrupt reason="barge_in"` の記録

## ネイティブ層検証（GitHub Actions / Intel）

- ワークフロー: `.github/workflows/native-verify.yml`
- ランナー: `macos-15-intel`（Intel x86_64、macOS 15）
- 内容: 依存同期 → 単体テスト → `scripts/native_smoke.py`
- スモーク項目: アクセシビリティ信頼状態、画面収録アクセス、
  仮想ディスプレイ生成（bounds/active/online）、JPEGキャプチャ、
  オーバーレイ生成とカーソル更新、AX抽出KDL、
  対象アプリ（仮想ディスプレイ上のボタン）への実クリック到達
- 各項目はPASS/FAILを個別報告し、権限で落ちる項目があっても
  どこまで通ったか分かる形。終了コードが非ゼロになるのは
  仮想ディスプレイ生成自体が失敗した場合のみ。

### 結果

最終実行: https://github.com/ysk-agent/agent-desktop/actions/runs/51036345358
（macOS 15.8.3 / x86_64、ジョブ自体は約30秒、全項目PASS）

| 項目 | 結果 | 詳細 |
|---|---|---|
| アクセシビリティ信頼 | PASS | `AXIsProcessTrusted=True`（CIランナーは最初から許可済み） |
| 画面収録アクセス | PASS | `CGPreflightScreenCaptureAccess=True` |
| 仮想ディスプレイ | PASS | bounds=(1920, 0, 1280, 800)、active/online |
| JPEGキャプチャ | PASS | 19,514 bytes（実画面の画像） |
| オーバーレイ | PASS | ウィンドウ可視、カーソル生成 |
| AX抽出 | PASS | 対象アプリ起動中は `win "agent-desktop target" ... { btn "PressMe" id=1 x=300 y=249 }` を取得 |
| 実クリック到達 | PASS（ただし経路に注意） | 下記参照 |

#### 途中で見つけて直した欠陥

1. **仮想ディスプレイが1×1になる**（初回実行）。
   原因は、descriptorのqueue未設定と、表示モードのリフレッシュレート
   5Hz（キャプチャ頻度と混同していた。5Hzは有効な表示モードではない）。
   `dispatch_get_global_queue` を設定し、モードは60Hzとし、
   `applySettings` の戻り値確認とboundsのポーリング＋不一致時の例外化を
   入れたところ、1280×800で生成できるようになりました。
   低FPSキャプチャは呼び出し側のペーシングで実現します。
2. **対象ウィンドウが仮想ディスプレイに置けない**（検証側の問題）。
   `NSWindow` がフレームを主画面内に制約し、x=2020指定がx=900に
   寄せられていました。`constrainFrameRect:toScreen:` のオーバーライドで
   仮想ディスプレイ上に配置でき、AX抽出も対象を捉えるようになりました。
   実アプリのウィンドウを仮想ディスプレイへ移す際にも同じ制約が
   関係する可能性があります。

#### 重要な未解決事項: CGEventPostToPidのクリックが届かない

対象ボタンへのクリックを3経路で試した結果です。

| 経路 | 到達 |
|---|---|
| `Actions.click`（`CGEventPostToPid`） | × |
| `CGEventPostToPid`＋clickState＋mouse-move先行 | × |
| HIDタップ（実カーソルをワープして投稿、後で復元） | ○ |

つまり「実カーソルを動かさず、対象プロセスへ直接投稿して
バックグラウンドクリックする」という中核の前提は、少なくとも
macOS 15 / Intel / NSButtonでは成立しませんでした。
代替候補は、ボタン等に対するAXアクション（`AXPress`）の実行
（カーソル不要で真にバックグラウンド）、汎用クリックはHIDタップ＋
ワープ復元（ただし実カーソルと競合し、複数エージェント同時操作とは
相性が悪い）、あるいはSkyLight系プライベートAPIの調査です。
この選択が次の設計判断になります。

## Wave 1 並列検証の結果（U1〜U8、全件完了）

タスク分割は `TASKS.md`、各ユニットの詳細は
`experiments/<unit>/RESULT.md` と `voice-input/RESULT.md` にあります。

- **U1 AXPress**: プッシュボタン、チェックボックス、リンク、タブ、
  ポップアップでカーソル不動のまま着弾（13/15）。失敗は
  セグメンテッドコントロールと、バックグラウンド分離条件の未証明。
- **U2 対象指定投稿（最大の発見）**: 素の `CGEventPostToPid` は失敗するが、
  イベントにウィンドウ宛先を刻む（整数フィールド40=pid、51=window id、
  58=1、91/92=window id、`CGEventSetWindowLocation`）と、公開APIの
  `CGEventPostToPid` でもカーソル不動で着弾。不足していたのは
  トランスポートではなくウィンドウアドレッシング。フィールド意味は
  未文書化で、Chromium/Electronへの到達は未検証。
- **U3 HIDタップ**: ワープなしでも10/10着弾。タイトワープ版は
  投稿中央値1.772ms、着弾中央値5.097ms、復元誤差0。ただし
  down/up間に別クリックが割り込むと両方外れるため直列化必須。
- **U4 キーボード**: `CGEventPostToPid` で日本語・Return含め、
  非アクティブでも正確に到達。`Actions.type` は現行のままでよい。
- **U5 実アプリ配置**: AXの `kAXPositionAttribute` 設定でTextEditが
  仮想ディスプレイ上の指定位置へ正確に移動し、AX抽出・キャプチャにも
  反映。配置ヘルパーは素直に作れる。
- **U6 性能**: キャプチャ中央値約42–46ms、抽出2.93〜62.36ms、
  プリフィル準備は逐次87.23ms／並行54.67msで、約15msの前提は
  Intel CIでは不成立。持続キャプチャ31.4 FPS。低品質JPEGは
  遅延ほぼ不変でサイズだけ減る。
- **U7 音声生産者**: Silero VAD＋Moonshine Tiny ja（47.9MB）で、
  日本語WAV 8.162秒を311–363msでデコード（RTF約0.04–0.05）、
  transcript完全一致。`voice_start` はonsetから約0.3秒遅延
  （`min_speech_duration` 調整で改善余地）。短い命令文の精度は
  say合成音声で測定済み（下記、experiments/say-stt）。
- **U8 Ember**: `bridge.py` は現行のままでは動かない。base URLは
  `https://opencode.ai/inference/openai/v1` が正しく、モデル
  `muse-ember-1.1` は実在（有料、画像入力対応）。prefillの
  `max_tokens=5` と `x-opencode-session` ヘッダ欠落も要修正。
  実キーでの呼び出しは未実施。

Wave 2のクリック経路は「AXPress（標準コントロール）＋刻印付き
`CGEventPostToPid`（汎用）＋HID（最終手段、直列化必須）」の三段構えが
実測に裏付けられました。

## KDLサブセットの明文化と落とし穴修正

扱っているのはKDL仕様そのものではなく、意図的なサブセットです。
文法は `AGENTS.md`（LLM向け）と `kdl_subset.py`（実装）に明文化しました。

- 1行1ノード。セミコロン区切りで複数ノード可
  （`click 100 200; wait ms=200`）
- 位置引数と `name=value` プロパティ。値はクォート文字列
  （エスケープ対応）、数値、ブーリアン `true`/`false`
  （`#true`/`#false` も可）
- `//` コメント（行頭・空白の後）
- 子ブロックはアクション行に書かない。UI KDLの `{ ... }` は
  画面記述の読み取り専用構造
- 未知コマンドは `status="ignored"`、未知プロパティ・余分な値・
  不正なブーリアン/数値は `status="error: ..."` として
  `events.kdl` に記録し、実行しない。静かな再解釈はしない

修正前は `enter=#true` が静かにfalseになる、セミコロン区切りが
エラーになる、未知コマンドが `done` と記録される、生成側エスケープが
`"`→`'` 置換の簡易処理、といった落とし穴がありました。
ウィンドウタイトルに `x=999` 等が含まれてもジオメトリを誤読しない
ことも含め、テストで固定しています。

## Wave 2 統合の結果

実キー検証は見送りのまま、モックのみで統合とCIフルループまで完了しました。

- **Step 1 クリック三段構え（I1）**: UI KDLの `win` ノードに
  `wid`（`kCGWindowNumber`）を含め、`Actions.click` は
  ①ウィンドウ刻印付き `CGEventPostToPid`（wid既知時、主経路）
  ②`AXPress`（wid不明でAX要素が対応する場合）
  ③ロック付きHIDタップ（最終手段、ワープ＋復元）の順に選択します。
  どの段も配送ackはなく、検証はbridgeのexpect/retryループである旨を
  コードに明記しています。スモークでは主経路で着弾し、カーソルは
  (10,10)→(10,10) で不動でした。
- **Step 2 配置ヘルパー（I3）**: `desktop.move_window_to_display` を追加。
  スモークでTextEditを仮想ディスプレイ上の (100,100) へ移動し、
  抽出KDLに `wid` 付きで現れ、キャプチャが19,536→58,757 bytesに
  変化することを確認しました（初回はドキュメントウィンドウの遅延で
  失敗し、ポーリング＋再移動で修正）。
- **Step 3 bridge仕様修正**: `base_url` を
  `https://opencode.ai/inference/openai/v1` に修正しました。
  計画書の `https://opencode.ai` は、SDKが `/chat/completions` を
  付加するため誤りで、U8で公式ドキュメントから確認済みのURLを
  採用しています。prefill `max_tokens` は5→64、
  `x-opencode-session` はランナー毎のセッションIDを呼び出し毎に付与。
- **Step 4 CIフルループ（F1）**: `scripts/e2e_demo.py` が
  音声イベント→プリフィル→KDLストリーム→刻印クリック→
  `expect "Clicked"` 検証→events.kdl確認の全7ステージPASS
  （リトライ0回、クリック1回で着弾）。
- **Step 5 AX抽出一括取得**: `extract_ui_kdl` の属性取得を
  要素ごとの `AXUIElementCopyMultipleAttributeValues` 1回
  （8属性一括）に置き換えました。別CI実験
  （experiments/ax-speed、
  [run 51049699782](https://github.com/ysk-agent/agent-desktop/actions/runs/51049699782)）
  で20コントロール対象が30.33→13.81ms（2.20倍、p95も約半分）、
  出力KDLはバイト単位で完全一致。欠落属性のプレースホルダ
  （NSNull等）は型チェックで処理し、一括取得自体が失敗した
  要素は単発取得へフォールバックします。要素参照キャッシュ
  （2.73倍）は無効化設計が要るため未統合で、リングバッファ
  設計と合わせて入れる想定です。
- **Step 6 リングバッファ統合**: `desktop.RingBuffer` を追加し、
  `VirtualDesktop.start_ring()`／`stop_ring()` で所有します。
  フレームは既定15fpsでJPEG bytes＋SHA-1を5秒分保持（実験では
  20fps×5秒で4.14MB）、AXスナップショットは200ms間隔で5秒分
  （0.022MB）。AXObserver（アプリ＋ウィンドウ要素へ
  value/title/created/destroyed/focus通知、1秒間隔で新規pidを
  再走査）で即時リフレッシュし、登録失敗時はポーリングのみへ
  劣化します（`observer_active`／`observer_error` で観測可能）。
  スライスAPIは `latest_frame`／`latest_stable_frame`
  （前フレームとハッシュ一致＝安定）／`latest_ax_kdl` で、
  いずれも（データ、タイムスタンプ、鮮度ms）を返します。
  bridgeのプリフィル準備はリング稼働中はスライスを使い、
  空・停止中はオンデマンド取得へフォールバックします
  （メッセージ構築は同一）。実験
  （experiments/ring-buffer、
  [run 51054004763](https://github.com/ysk-agent/agent-desktop/actions/runs/51054004763)）
  ではスライス中央値0.024ms対オンデマンド52.6ms・p95 207.6ms、
  AXObserver通知遅延は定常1.8〜2.7msでした。スモークでは
  フレーム鮮度21.2ms・AX鮮度181.2msで停止時スレッド漏れなし
  （対象アプリ起動前のためobserverは未登録で、劣化ではなく
  登録対象なし）。適応間引きは未実装です。候補として、単一
  ウィンドウの安定判定を精密化する代わりに複数ウィンドウで
  失敗前提の並行試行を行い成功した枝を採用する形もあり得ます
  （未決定・未実装）。

CI証拠: 単体テスト33件合格。
[native-verify run 51054670419](https://github.com/ysk-agent/agent-desktop/actions/runs/51054670419)
（スモーク全9項目PASS、ring_buffer含む）、
[e2e-demo run 51054670244](https://github.com/ysk-agent/agent-desktop/actions/runs/51054670244)
（全7ステージPASS）。

## 設計含意: 音声は1クリック単位ではない

音声入力は1クリックごとの命令ではなく、AGENTS.md／harnessで規定した
`/goal` 形式の目標指定として扱える。モデルは目標に対してKDLの複数操作を
連続実行し、expect検証はローカルで回し、逸脱したときだけモデルへ
戻る。したがって `min_silence` 0.5秒やモデルTTFTは目標あたり1回の
固定費であり、クリック単体の反応速度（Skydiveの178ms等）と直接比較する
指標ではない。律速の議論はタスク完了時間で行う。

音声まわりの目的定義（2026-12-22）: TTS自体は目的ではなく、ユーザーの
声をSTTが聞き取りやすい形に変換することが目的。評価指標はTTSの自然さ
ではなく変換後のSTT完全一致率とCER。詳細トピックは別サイドチャット
「音声変換とSTT前段」へ移行。ベストセット決定（2026-12-22）:
生成／正準形はchibi-tts int4 yamato＋chibi-yomi int4、認識は
Silero VAD＋Moonshine Tiny ja、発話前リングバッファと文脈
パディング前提。

## 未決・残件

- 音声マイク層（I4）。短い命令文の精度はsay合成＋合成ノイズで測定済み
  （experiments/say-stt、run 51047715138）: ランナーはcompact音声のみ
  （enhanced/premiumなし、Otoyaなし）で悲観側の bound。Kyoko r=210は
  素のファイルでexact 0/22・CER 0.61、前後1秒の無音パディングで
  exact 11/22・CER 0.20まで改善し、支配要因はノイズより文脈パディング
  だった。マイク層は発話前音声をリングバッファで保持すること。
  pinkノイズはSNR 10dBでexact 8/22、0dBで3/22が検出漏れ。babbleは
  10dBで2/5、0dBで3/5が先行音声に誤発火。rumble+50Hzハムは0dBでも
  ほぼ無害。固有名詞（Safari/TextEdit/Moka・モカ）はほぼ認識されず、
  「Mokaの今の気分」は全条件で「今の気分」等に落ちた。実マイク評価は
  依然として必要
- Ember実キー接続（I5/F2）は見送り中
- NVIDIA APIキー（無料枠、毎分約40リクエスト・回数上限なし）:
  2026-12-23にMacから収集完了。有効キー14件（`#` 先頭行と
  `# invalid` 付き25件を除外）をVMの `~/.config/nvidia-keys/keys.txt`
  （700/600）に保存。値は記録しない
- Chromium/Electron到達は測定済み（experiments/chromium-click、
  [run 51057362984](https://github.com/ysk-agent/agent-desktop/actions/runs/51057362984)）:
  プライマリ表示では刻印・AXPress・HIDとも5/5着弾するが、仮想
  ディスプレイ上ではマウス経路が全て0/5（mousemoveすら届かず、
  AXヒットテストもプライマリ側へ写像される）。AXツリー探索による
  直接AXPressは仮想Chromium・仮想Electronとも5/5、キーボード
  post-to-pidも成功。ただしページ要素のAX露出には
  `--force-renderer-accessibility` が必要で、実Electronアプリでの
  有効化はアプリ依存。AXPressのバックグラウンド分離は未証明。
  統合済み（2026-12-22、方針(a)）: `update_window_map` が要素マップ
  （pid・wid・role・label・中心座標）を保持し、`click` はpressable
  （btn/chk/link/tab）要素が中心半径24px内で一致したらツリー探索
  AXPress（route=`axpress-tree`）を刻印より先に試す。Chromium系の
  検出はしない。input/select・不一致・press失敗・同名要素が曖昧
  （最近傍が明確でない）場合は従来順序（刻印→ヒットテスト
  AXPress→HID）へ落ちる。単体41件合格、ネイティブスモークで
  中心クリック=`axpress-tree`着弾・中心外クリック=刻印着弾を両方
  確認（[native-verify run 51088637662](https://github.com/ysk-agent/agent-desktop/actions/runs/51088637662)、
  [e2e-demo run 51088637517](https://github.com/ysk-agent/agent-desktop/actions/runs/51088637517)）。
  残件は実ElectronアプリのAX露出有効化のアプリ依存と、
  バックグラウンド分離の未証明のみ

## 参考

- niw/MobileAutomation（2026-12-26、参考程度）: iOS向け。
  Raspberry Pi Pico（RP2040）がUSB MIDI＋HID複合デバイスとして
  振る舞い、ホストはMIDIメッセージで命令し、ボードがHID
  キーボード／マウス／点字として注入する。画面状態の読み取りは
  VoiceOverの点字ディスプレイ更新をMIDI経由で受け取る形で、
  追加権限なしに構造化された画面状態が得られる。エージェント側は
  ScreenCaptureKit＋LLMで目標駆動。agent-desktopとの対比では、
  点字ストリームがAX KDLに相当する構造化状態チャネルであり、
  ハードウェアHID経路は座標写像の問題を原理的に回避する
