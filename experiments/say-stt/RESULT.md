# say -> STT short-command accuracy — RESULT

Status: **MEASURED** — run
https://github.com/ysk-agent/agent-desktop/actions/runs/51047715138
(macos-15-intel), success. Headline: only compact voices exist on the
runner (no enhanced/premium/neural, no Otoya), and the dominant factor
was not noise but context padding — the same Kyoko r=210 speech scored
exact 0/22, CER 0.61 as bare files vs exact 11/22, CER 0.20 with 1 s
of silence padded around it. The mic layer must retain pre-onset audio
(ring buffer) so decode padding is real context, not truncated at the
utterance edge.

## Question

How accurately does Moonshine Tiny ja (through the voice-input producer
path: Silero VAD + 0.2 s decode padding) transcribe 22 short Japanese
desktop commands (`samples.json`, including app names Safari / TextEdit /
Finder), when the speech is synthesized by macOS `say` on the Intel CI
runner? Exact-match count, character error rate, voice_start lag, and
decode time, across speaking rates (`say -r` 160/210/260) and Japanese
voices (Kyoko / Otoya if present).

Noise conditions: synthetic environment-noise profiles (approximations,
generated locally with numpy, no external dataset) mixed at
SNR 20/10/0 dB into the primary voice at 210 wpm — (1) pink noise
(room/fan-like) on all 22 samples; (2) low-frequency rumble + 50 Hz
hum (appliance/AC), (3) intermittent keyboard-click transients,
(4) babble-like mix (multiple `say` voices reading unrelated text at
offsets) on a 5-command subset. Noise runs pad 1.0 s of noise-only
audio before/after the speech so VAD false triggers and segment splits
are observable (voice_start count, segment count, negative onset lag).

## Caveat

`say`-synthesized speech is far cleaner than real microphone audio (no
reverb, canonical pronunciation, no disfluency), and the noise profiles
are synthetic approximations of environments, not recordings of them,
so these numbers bound STT accuracy **from above**. They are not a
substitute for microphone evaluation; the mic layer (I4) still needs
its own recorded command set.

## Method

- Runner `macos-15-intel`; voices listed with `say -v '?'`, Japanese
  (`ja_*`) voices recorded verbatim. All Japanese voice variants are
  also enumerated with full identifiers and quality tier
  (compact/enhanced/premium-neural) via `probe_voices.swift`
  (AVSpeechSynthesisVoice + NSSpeechSynthesizer). Accuracy is reported
  per voice tier, never pooled. Premium/neural voices normally require
  a Settings download; no GUI download is attempted on the runner, so
  if only compact voices are present that is stated explicitly and the
  results are a pessimistic bound relative to neural-voice speech (the
  M1 real machine likely has better voices installed).
- Each command: `say -v <voice> -r <rate> -o file.aiff`, then
  `afconvert -f WAVE -d LEI16@16000 -c 1` to 16 kHz mono WAV.
- STT via unmodified `voice-input/producer.py` functions
  (`load_wav_mono_16k`, `create_vad`, `create_recognizer`,
  `decode_segment`): 512-sample VAD windows, threshold 0.5,
  min_speech 0.25, min_silence 0.5, 0.2 s decode padding. Models fetched
  sequentially by `voice-input/download_models.py`.
- Scoring: exact match / CER after stripping punctuation and whitespace
  from both sides; raw transcripts reported. voice_start lag = VAD
  onset-detected time minus RMS-estimated true onset.

## Results

### Voices on the runner: compact only

`say -v '?'` Japanese voices: Kyoko plus eight Eloquence voices
(Eddy, Flo, Grandma, Grandpa, Reed, Rocko, Sandy, Shelley, each listed
as `<Name> (Japanese (Japan))`). AVSpeechSynthesisVoice probe
identifiers, all `quality=1` (compact/default):

- `com.apple.voice.compact.ja-JP.Kyoko`
- `com.apple.eloquence.ja-JP.{Eddy,Flo,Grandma,Grandpa,Reed,Rocko,Sandy,Shelley}`
- `com.apple.ttsbundle.siri_hattori_ja-JP_compact` (Hattori),
  `com.apple.ttsbundle.siri_oren_ja-JP_compact` (O-Ren) — present in
  AVSpeechSynthesisVoice but not in the `say` list, so not synthesized.

**No enhanced or premium/neural Japanese voice is installed on the
runner, and Otoya is absent.** Premium voices normally require a
Settings download (not attempted). All results below are therefore
compact-tier only: a pessimistic bound relative to neural-voice speech,
and the M1 real machine likely has better voices installed. Per-voice
results are reported separately, never pooled.

### Clean speech, per voice/rate (22 samples, bare files)

| voice (all compact) | rate | exact | micro CER | lag median | decode median |
|---|---:|---:|---:|---:|---:|
| Kyoko | 160 | 7/22 | 0.261 | 0.416 s | 122 ms |
| Kyoko | 210 | 0/22 | 0.612 | 0.416 s | 87 ms |
| Kyoko | 260 | 1/22 | 0.692 | 0.416 s | 63 ms |
| Eddy | 210 | 1/22 | 0.665 | 0.512 s | 83 ms |
| Flo | 210 | 2/22 | 0.585 | 0.480 s | 74 ms |
| Grandma | 210 | 2/22 | 0.723 | 0.480 s | 88 ms |
| Grandpa | 210 | 0/22 | 0.851 | 0.448 s | 68 ms |
| Reed | 210 | 0/22 | 0.830 | 0.448 s | 88 ms |
| Rocko | 210 | 0/22 | 0.867 | 0.512 s | 63 ms |
| Sandy | 210 | 1/22 | 0.814 | 0.512 s | 76 ms |
| Shelley | 210 | 2/22 | 0.670 | 0.480 s | 84 ms |

Bare `say` files start essentially at speech onset, so the producer's
0.2 s decode context padding is truncated at the file edge and VAD
onset detection eats the first morae. That, plus compact-voice
pronunciation, dominates these numbers — see the silence-pad control.

### Silence-pad control and synthetic noise (Kyoko r=210, padded 1 s)

| profile | SNR | exact | micro CER | voice_starts | segments | false-trigger samples | lag median | decode median |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| silence_pad (control) | — | 11/22 | 0.197 | 22 | 22 | 0 | 0.280 s | 67 ms |
| pink | 20 dB | 10/22 | 0.362 | 22 | 22 | 0 | 0.296 s | 67 ms |
| pink | 10 dB | 8/22 | 0.356 | 22 | 22 | 0 | 0.328 s | 73 ms |
| pink | 0 dB | 0/22 | 0.894 | 19 | 19 | 0 | 0.600 s | 46 ms |
| rumble_hum | 20 dB | 1/5 | 0.233 | 5 | 5 | 0 | 0.376 s | 60 ms |
| rumble_hum | 10 dB | 1/5 | 0.256 | 5 | 5 | 0 | 0.408 s | 57 ms |
| rumble_hum | 0 dB | 1/5 | 0.256 | 5 | 5 | 0 | 0.408 s | 51 ms |
| keyboard | 20 dB | 0/5 | 0.279 | 5 | 5 | 0 | 0.280 s | 54 ms |
| keyboard | 10 dB | 0/5 | 0.302 | 5 | 5 | 0 | 0.280 s | 61 ms |
| keyboard | 0 dB | 0/5 | 0.628 | 5 | 5 | 1 | 0.280 s | 115 ms |
| babble | 20 dB | 2/5 | 0.233 | 5 | 5 | 0 | 0.312 s | 104 ms |
| babble | 10 dB | 1/5 | 0.442 | 5 | 5 | 2 | 0.248 s | 183 ms |
| babble | 0 dB | 0/5 | 1.349 | 5 | 5 | 3 | -0.488 s | 193 ms |

Subset profiles (rumble/keyboard/babble) use cmd01/04/08/11/16, whose
silence-pad baseline is itself weak (Safari/TextEdit-class proper nouns
and 戻って), so compare CER within the subset, not exact counts
against the 22-sample rows. VAD behaviour: no false triggers and no
segment splits under pink/rumble/keyboard except one keyboard sample
at 0 dB; pink at 0 dB instead *misses* 3/22 utterances entirely
(19 starts/segments). Babble is the false-trigger profile: at 10 dB
2/5 and at 0 dB 3/5 samples trigger on lead-in babble (negative lag)
and decode babble+command as one segment. Rumble+hum is nearly free
(CER flat to 0 dB — low-frequency energy barely reaches the model).

### Per-sample detail (Kyoko r=160 clean; silence-pad control)

Exact at r=160: メールを確認して、音量を上げて、新しいタブを開いて、
ファイルを保存して、検索して、閉じて、次のページへ進んで (7/22;
transcripts often space-separated kana, which normalization strips).
Worst verbatim: 戻って -> `` (no segment), Safariを開いて ->
`盛りを開いて。`, TextEditでメモを開いて ->
`テ キ ス ト エ リ ッ ト で メ モ を 開 い て`, 音楽を止めて -> `止めて。`,
設定を開いて -> `手を開いて。`, コピーして貼り付けて ->
`５Ｐして貼り付けて。`.

Silence-pad control (11/22 exact) fixes most onset truncation
（音楽を止めて、設定を開いて、明日の天気を調べて、コピーして貼り付けて
become exact) but proper nouns still fail: Safariを開いて ->
`下がりを開いて。`, TextEditでメモを開いて -> `エリットでメモを開いて。`,
Finderでダウンロードを開いて -> `ファインダーでダウンロードを開いて。`
(katakana rendering, CER-counted but semantically right),
ウィンドウを最大化して -> `ウィンドウを災害化して。`, 戻って -> `踊って。`.

Proper-noun check 「Mokaの今の気分」/「モカの今の気分」: never
recognized in any condition. Kyoko r=160/210/260: `今の気分。` /
`今 の 気 分` / `他の今の気分`; silence-pad: `農家の今の気分` /
`ほかの今の気分`; other compact voices mostly `今の気分` (モカ dropped),
Sandy `どんなの？と思い` / `僕の中で飲んだの気`, Grandpa/Rocko kana
form produced no segment. Moonshine Tiny ja has no usable prior for
モカ as a name here; a command grammar / biasing layer would be needed
if wake-phrase-style proper nouns matter.

### Latency

voice_start lag median 0.42–0.51 s on bare files, 0.28 s with padding
(RMS-onset reference; min_speech_duration=0.25 dominates, consistent
with U7). Decode median 63–122 ms clean, 46–193 ms under noise
(babble longest because segments include lead-in speech). Intel CI
absolute values; M1 expected faster.

## Reproduce

```bash
cd voice-input
uv sync
uv run python download_models.py
uv run python ../experiments/say-stt/say_stt.py   # macOS only (say/afconvert)
```
