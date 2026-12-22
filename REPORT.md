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
| `desktop.py` | `CGVirtualDisplay` 1280×800（5Hz）＋透明マルチカーソルオーバーレイ＋`AXUIElement` → ネストKDL抽出＋JPEGスクショ |
| `bridge.py` | Muse Ember 1.1 投機的プリフィル（発話開始でスクショ＋UI KDL＋memory/logsを送り `ok` でKVキャッシュを温める）、SSEストリーム実行、`expect` 未達時の自動リトライ、音声割り込み時に `interrupt { dropped ... }` を `logs/events.kdl` へ記録 |
| `input_server.py` | 音声入力の境界。JSON Linesイベントを受けるサーバー（音声依存なし） |
| `voice_client.py` | 音声入力生産者向けの依存なし参照クライアント |
| `main.py` | コア起動口（仮想ディスプレイ＋オーバーレイ＋ランナー＋入力サーバー） |
| `memory.kdl` / `logs/events.kdl` | 長期記憶／イベントログ（初期は空） |
| `tests/test_core.py` | ロジック単体テスト（ネイティブ層スタブ） |
| `scripts/native_smoke.py` | macOSネイティブ層スモーク検証 |

元のコードからの変更は2点のみです。`bridge.py` に欠けていた
`Optional` のimport追加と、ファイル未クローズ警告の修正です。
依存関係は `pyproject.toml` に記録し、uvで扱います
（pyobjc系はdarwin限定マーカー付き）。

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

`tests/test_core.py` 8件、全件合格（約0.9秒）。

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

## 未決・残件

- 音声入力生産者の選択（sherpa-onnx Moonshine Tiny ja／Freefallアダプタ／その他）
- クリック経路の選択（AXPress／HIDタップ＋ワープ／SkyLight調査）。上記参照
- `OPENCODE_API_KEY` を使ったEmber実接続の確認（未実施）
