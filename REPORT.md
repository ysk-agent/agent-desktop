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

<!-- CI完了後にここへ結果表と実行URLを記入する -->
実行中。完了次第、この節を更新します。

## 未決・残件

- 音声入力生産者の選択（sherpa-onnx Moonshine Tiny ja／Freefallアダプタ／その他）
- CIで権限に引っかかる項目がある場合、実機（M1）での確認範囲の切り分け
- `OPENCODE_API_KEY` を使ったEmber実接続の確認（未実施）
