# MobileAutomation 参考と Android BLE HID+MIDI 構成

2026-12-26。参考程度の調査メモ。実装指示ではない。

## niw/MobileAutomation

<https://github.com/niw/MobileAutomation>（MIT、実験的プロジェクト）

iOS デバイスをエージェント自動操作する構成:

- Raspberry Pi Pico（RP2040）ファームウェアが USB MIDI + HID 複合
  デバイスとして振る舞う
- ホストは MIDI メッセージで命令を送り、ボードが HID キーボード /
  マウス / 点字として注入する
- 画面状態の読み取りは VoiceOver の点字ディスプレイ更新を MIDI 経由で
  受け取る。追加権限なしに構造化された画面状態が得られる
- エージェント側アプリは ScreenCaptureKit + LLM（Anthropic / OpenAI /
  オンデバイス Foundation Model）で目標駆動。agent loop は opendive 由来
- 要件: VoiceOver（点字）と AssistiveTouch（マウス）の有効化

agent-desktop との対比:

- 点字ストリームは AX KDL に相当する構造化状態チャネル
- ハードウェア HID 経路は仮想ディスプレイの座標写像問題
  （Chromium/Electron でマウス経路 0/5）を原理的に回避する

## なぜ MIDI メッセージで命令を送れるか

Pico が USB 複合デバイスとして MIDI インターフェースと HID
インターフェースの両方を名乗るため。

- MIDI クラス準拠デバイスはドライバ不要。macOS / iOS では CoreMIDI
  経由で送信先として見える
- MIDI メッセージはステータスバイト + データバイトのバイト列で、
  意味は受信側が決められる。ファームウェアが自前プロトコルとして
  解釈し、対応する HID レポートをもう一方のインターフェースから注入
- 1 本の USB ケーブル内で MIDI 側が制御チャネル、HID 側が実行
  チャネル。ハードウェア内で折り返す
- MIDI が選ばれる理由は権限の緩さ。HID への直接送信は OS が制限
  するが、MIDI 送受信は通常のアプリ権限で可能（iOS でも CoreMIDI は
  普通のアプリから使える）
- 点字更新も同じ経路。VoiceOver が点字デバイスへ送る更新を
  ファームウェアが MIDI でホストへ中継する

要するに MIDI は音楽用ではなく、権限なしで使える汎用バイト輸送として
流用されている。

## Android を同じように扱う場合

対象が Android の場合:

- 入力側は同等。Android は USB ホストとして HID キーボード / マウスを
  標準で受け付け、USB MIDI もクラス準拠（AMidi / USB Host API）
- 弱いのは画面状態の読み取り。BrailleBack（点字対応）はあるが、
  iOS の VoiceOver 点字ストリームほど素直に取れるか未検証
- Android には Accessibility Service という公式の強い経路がある。
  ノードツリー取得とアクション実行をユーザー許可のもとで直接行える
  ため、ハードウェアを介す理由は薄い。Pico 経路は Accessibility
  Service が使えない / 権限を出したくない場面の代替

## Android を MIDI+キーボードとして iPhone に認識させる場合

Android 端末自体を Pico の代わりにする構成。経路は二つ。

### Bluetooth（現実的、root 不要）

- Android 9 以降の Bluetooth HID Device API で、Android が Bluetooth
  キーボード / マウスとして振る舞える。iPhone は Bluetooth
  キーボードを標準で受け付ける
- 同時に BLE MIDI ペリフェラルとして振る舞えば、iPhone の CoreMIDI
  から MIDI デバイスとして見える
- 命令は BLE MIDI で受け、入力は Bluetooth HID で注入する。
  Pico の有線構成の無線置換

### 有線 USB（条件が厳しい）

- Android を USB ガジェットとして MIDI+HID 複合デバイスに見せるには
  カーネルの configfs ガジェット機能と HID / MIDI ファンクション
  ドライバが必要。通常は root とカーネル依存
- 端末差が大きく、moto g05 でそのまま使える可能性は低い

注意点:

- Bluetooth HID はペアリングと接続維持が前提。遅延は有線より増える
- 点字ディスプレイとして振る舞って VoiceOver 更新を受け取る部分は
  Bluetooth 点字ディスプレイ仕様への対応が別途必要で、キーボード +
  MIDI より一段難しい

## Bluetooth キーボードと BLE MIDI ペリフェラルの同時動作

Android 側は 1 アプリで両方を担える。どちらも BLE 上のプロファイル。

構成:

- キーボード側: `BluetoothHidDevice` API。アプリが HID レポート
  ディスクリプタ（キーボード、マウスも含められる）を登録すると、
  システムの Bluetooth スタックが HID over GATT Profile として広告と
  接続を処理。アプリは `sendReport` でキー入力レポートを送るだけ
- MIDI 側: アプリが BLE GATT サーバーを立て、MIDI サービス
  （UUID `03B80E5A-...`）とキャラクタリスティックを公開し BLE MIDI
  広告を出す。iPhone 側アプリ / CoreMIDI が接続して MIDI メッセージを
  書き込む
- アプリが MIDI 命令を解釈して HID レポートへ変換し送り返す。
  Pico ファームウェアの折り返しを Android アプリ内で行う形

実装上の要点:

1. 権限: Android 12 以降は `BLUETOOTH_CONNECT` と
   `BLUETOOTH_ADVERTISE`。常駐はフォアグラウンドサービス
2. ペアリング: iPhone 側でキーボードは設定の Bluetooth から、MIDI は
   対応アプリの Bluetooth MIDI 接続から。それぞれ接続。ボンディング
   後は再接続を自動化できる
3. BLE MIDI パケット形式: タイムスタンプ付き MIDI イベントとして包む
   必要があり、命令プロトコルはそのペイロードに載せる

注意点:

- 端末メーカーの Bluetooth スタック差で HID Device API の挙動がぶれる
- 点字ディスプレイとして振る舞う部分は別途仕様対応が必要
- キーボード + MIDI の複合自体は標準 API の範囲で組める
