import base64
import os
import time
import uuid
import asyncio
from pathlib import Path
from typing import Optional
from openai import AsyncOpenAI
from actions import Actions, log_kdl, _esc
from desktop import VirtualDesktop, MultiCursorOverlay, extract_ui_kdl

client = AsyncOpenAI(
    base_url="https://opencode.ai/inference/openai/v1",
    api_key=os.environ.get("OPENCODE_API_KEY", "YOUR_KEY")
)
MODEL_ID = "muse-ember-1.1"

class AgentRunner:
    def __init__(self, desktop: VirtualDesktop, overlay: MultiCursorOverlay):
        self.desktop = desktop
        self.actions = Actions(desktop.bounds, overlay=overlay)
        self.messages = []
        self.prefill_task: Optional[asyncio.Task] = None
        self.exec_task: Optional[asyncio.Task] = None
        # Stable for this runner's lifetime so Console can route the
        # prefill and execution calls consistently and reuse the prompt
        # cache between them (see experiments/ember-endpoint/RESULT.md).
        # The module-level client is shared, so this is sent per call via
        # extra_headers rather than as a client default header.
        self.session_id = f"ses_{uuid.uuid4().hex}"

    def _session_headers(self) -> dict:
        return {"x-opencode-session": self.session_id}

    def _build_static_context(self) -> str:
        agents = Path("AGENTS.md").read_text(encoding="utf-8")
        schema_code = Path("actions.py").read_text(encoding="utf-8").split("def update_window_map")[0]
        mem = Path("memory.kdl").read_text(encoding="utf-8") if os.path.exists("memory.kdl") else ""
        logs = "\n".join(Path("logs/events.kdl").read_text(encoding="utf-8").splitlines()[-25:]) if os.path.exists("logs/events.kdl") else ""
        return f"{agents}\n\n## Action Schema\n```python\n{schema_code}\n```\n\n## Memory\n{mem}\n\n## Recent Logs\n{logs}"

    async def on_voice_start(self):
        """VADが発話開始（または割り込み）を検知した瞬間に発火"""
        # 1. 実行中の前タスクがあれば即座に割り込みキャンセル
        if self.exec_task and not self.exec_task.done():
            self.exec_task.cancel()
            try:
                await self.exec_task
            except asyncio.CancelledError:
                pass
        if self.prefill_task and not self.prefill_task.done():
            self.prefill_task.cancel()

        # 2. 最新スクショとUI KDLを取得。リングバッファ稼働中は
        # スライス（中央値0.024ms、experiments/ring-buffer）で、
        # 空/停止中はオンデマンド並列取得へフォールバック。
        img_b64, ui_kdl = await self._screen_for_prefill()
        self.actions.update_window_map(ui_kdl)

        # 3. Turn 1: 画像 + UI KDL + MD/logs を送りつけて "ok" でKVキャッシュを温める
        self.messages = [
            {"role": "system", "content": self._build_static_context()},
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
                    {"type": "text", "text": f"## Current UI\n{ui_kdl}\n\nReply with 'ok' only."}
                ]
            }
        ]
        self.prefill_task = asyncio.create_task(self._run_prefill())

    async def _screen_for_prefill(self):
        """(img_b64, ui_kdl) for prefill. Ring slice when the ring
        is running and populated (latest stable frame + latest AX);
        otherwise on-demand capture+extract in parallel. Message
        construction downstream is identical either way."""
        ring = getattr(self.desktop, "ring", None)
        if ring is not None and ring.running:
            frame = ring.latest_stable_frame()
            ax = ring.latest_ax_kdl()
            if frame is not None and ax is not None:
                img_b64 = base64.b64encode(frame[0]).decode("ascii")
                return img_b64, ax[0]
        return await asyncio.gather(
            asyncio.to_thread(self.desktop.capture_jpeg_b64),
            asyncio.to_thread(extract_ui_kdl, self.desktop.bounds)
        )

    async def _run_prefill(self):
        res = await client.chat.completions.create(
            model=MODEL_ID,
            messages=self.messages,
            reasoning_effort="low",
            # Reasoning tokens count against this cap; 5 could truncate
            # the prefill reply to empty content.
            max_tokens=64,
            extra_headers=self._session_headers()
        )
        self.messages.append({"role": "assistant", "content": res.choices[0].message.content or "ok"})

    async def on_voice_end(self, transcript: str):
        """STTがテキスト確定した瞬間に発火"""
        log_kdl(f'user ts={time.time():.2f} "{_esc(transcript)}"')
        self.exec_task = asyncio.create_task(self._execute_turn(transcript))
        await self.exec_task

    async def _execute_turn(self, transcript: str, retry_count: int = 0):
        if self.prefill_task:
            await self.prefill_task

        self.messages.append({"role": "user", "content": transcript})
        self.actions.expect_substring = None
        pending_lines = []

        try:
            stream = await client.chat.completions.create(
                model=MODEL_ID,
                messages=self.messages,
                reasoning_effort="low",
                stream=True,
                extra_headers=self._session_headers()
            )
            async def exec_line(line: str):
                pending_lines.append(line)
                try:
                    executed = await self.actions.dispatch_kdl_line(line)
                    status = "done" if executed else "ignored"
                except ValueError as e:
                    # Malformed KDL subset line: log and keep streaming,
                    # never silently reinterpret and never kill the turn.
                    status = f"error: {e}"
                pending_lines.pop(0)
                log_kdl(f'exec ts={time.time():.2f} "{_esc(line)}" '
                        f'status="{_esc(status)}"')

            buf = ""
            async for chunk in stream:
                delta = chunk.choices[0].delta.content
                if not delta:
                    continue
                buf += delta
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    if line.strip():
                        await exec_line(line.strip())

            if buf.strip():
                await exec_line(buf.strip())

            # expect指定があれば200ms後にローカル検証し、未達なら自動リトライ
            if self.actions.expect_substring and retry_count < 2:
                await asyncio.sleep(0.2)
                new_kdl = await asyncio.to_thread(extract_ui_kdl, self.desktop.bounds)
                if self.actions.expect_substring not in new_kdl:
                    new_img = await asyncio.to_thread(self.desktop.capture_jpeg_b64)
                    self.actions.update_window_map(new_kdl)
                    self.messages.append({
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{new_img}"}},
                            {"type": "text", "text": f"Expectation '{self.actions.expect_substring}' failed. Updated UI:\n{new_kdl}\nRetry with adjusted KDL."}
                        ]
                    })
                    await self._execute_turn("Retry based on updated screen.", retry_count + 1)

        except asyncio.CancelledError:
            ts = f"{time.time():.2f}"
            if pending_lines:
                dropped = "\n".join(f'  dropped "{_esc(c)}"' for c in pending_lines)
                log_kdl(f'interrupt ts={ts} reason="barge_in" {{\n{dropped}\n}}')
            else:
                log_kdl(f'interrupt ts={ts} reason="barge_in"')
            raise
