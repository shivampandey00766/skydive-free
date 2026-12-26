"""Lightweight Gemini Live voice + Smart Vision client for Antigravity Skydive (Phase 3).

Hardware-friendly design (runs cleanly on any laptop without GPU strain):
- Event-driven `SmartVisionGate` sends frames ONLY when the screen changes,
  cropped tightly to the active ROI and redacted by Privacy Shield.
- Pure-numpy `EnergyVAD` gates microphone audio so silence transmits 0 bytes,
  feeds live `voice_level` (0..1) into the HUD's 5-bar waveform, and triggers
  instant Phase 1 `run_epoch` barge-in if you speak over an active DO task.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from typing import Any

import cv2
import mss
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.privacy import redact_bgr_frame
from src.safety import read_state, write_state
from src.vision_diff import SmartVisionGate, VisionResult
from src.voice_vad import EnergyVAD, trigger_voice_barge_in


class FastFrameCapturer:
    def __init__(self, max_width: int = 1280, quality: int = 70) -> None:
        self.max_width = max_width
        self.quality = quality
        self._sct = mss.mss()
        self._mon = self._sct.monitors[1] if len(self._sct.monitors) > 1 else self._sct.monitors[0]
        self.gate = SmartVisionGate(max_width=max_width, quality=quality)

    def grab_bgr(self) -> np.ndarray:
        raw = self._sct.grab(self._mon)
        return np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))[:, :, :3]

    def grab_smart(self, force: bool = False) -> VisionResult:
        arr = self.grab_bgr()
        return self.gate.evaluate(
            arr,
            monitor_left=int(self._mon.get("left", 0)),
            monitor_top=int(self._mon.get("top", 0)),
            force=force,
            apply_privacy=True,
        )

    def grab_jpeg(self) -> bytes:
        arr = self.grab_bgr()
        arr, _ = redact_bgr_frame(
            arr,
            monitor_left=int(self._mon.get("left", 0)),
            monitor_top=int(self._mon.get("top", 0)),
        )
        if self.max_width > 0 and arr.shape[1] > self.max_width:
            ratio = self.max_width / arr.shape[1]
            arr = cv2.resize(arr, (self.max_width, max(1, int(round(arr.shape[0] * ratio)))), interpolation=cv2.INTER_LINEAR)
        ok, enc = cv2.imencode(".jpg", arr, [int(cv2.IMWRITE_JPEG_QUALITY), self.quality])
        if not ok:
            raise RuntimeError("JPEG encode failed")
        return enc.tobytes()

    def close(self) -> None:
        try:
            self._sct.close()
        except Exception:
            pass


def capture_jpeg_frame(quality: int = 70, max_width: int = 1280) -> bytes:
    cap = FastFrameCapturer(max_width=max_width, quality=quality)
    try:
        return cap.grab_jpeg()
    finally:
        cap.close()


async def main() -> None:
    api_key = os.environ.get("GEMINI_API_KEY")
    cap = FastFrameCapturer()
    vad = EnergyVAD(sample_rate=16000)
    try:
        if not api_key:
            print("GEMINI_API_KEY not set — running lightweight Smart Vision + VAD self-test.")
            first = cap.grab_smart(force=True)
            second = cap.grab_smart(force=False)
            # Synthetic silence vs voice-band tone test (zero mic access required)
            sr = 16000
            t = np.linspace(0, 0.04, int(sr * 0.04), endpoint=False, dtype=np.float32)
            sil = vad.process(np.zeros_like(t), now=1.0)
            vox = vad.process(0.18 * np.sin(2.0 * np.pi * 440.0 * t), now=1.05)
            print(
                f"SmartVision #1: mode={first.mode} bytes={len(first.jpeg_bytes)} ms={first.compute_ms} | "
                f"#2: mode={second.mode} send={second.send_frame} mad={second.mad} ms={second.compute_ms}"
            )
            print(f"VAD silence={sil.is_speech} (lvl={sil.voice_level}) | voice={vox.is_speech} (lvl={vox.voice_level})")
            print(f"state={read_state()['mode']} | stats={cap.gate.stats()}")
            return

        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        model = os.environ.get("GEMINI_LIVE_MODEL", "gemini-2.5-flash-native-audio-preview-12-2025")
        config = types.LiveConnectConfig(response_modalities=["TEXT"])

        loop = asyncio.get_running_loop()
        audio_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=64)
        last_hud_push = 0.0
        mic_stream = None

        try:
            import sounddevice as sd

            def on_audio(indata: np.ndarray, _frames: int, _t: Any, _status: Any) -> None:
                nonlocal last_hud_push
                now_m = time.monotonic()
                dec = vad.process(indata, now=now_m)
                if now_m - last_hud_push >= 0.065:
                    last_hud_push = now_m
                    loop.call_soon_threadsafe(
                        lambda lvl=dec.voice_level: write_state({"voice_level": lvl}, persist=False)
                    )
                if dec.is_speech:
                    if vad.should_barge_in():
                        loop.call_soon_threadsafe(trigger_voice_barge_in)
                    pcm16 = np.clip(indata[:, 0] * 32767.0, -32768, 32767).astype(np.int16).tobytes()
                    try:
                        loop.call_soon_threadsafe(audio_q.put_nowait, pcm16)
                    except asyncio.QueueFull:
                        pass

            mic_stream = sd.InputStream(samplerate=16000, channels=1, blocksize=640, dtype="float32", callback=on_audio)
            mic_stream.start()
        except Exception as exc:
            print(f"[warn] Mic VAD disabled ({exc}); running Smart Vision only.")

        write_state({"listening": True, "voice_level": 0.0, "status_text": "Live · smart vision"}, persist=False)
        try:
            async with client.aio.live.connect(model=model, config=config) as session:
                print(f"Connected to Gemini Live ({model}) with SmartVision + EnergyVAD (Escx2 to stop)...")
                while True:
                    state = read_state()
                    if state.get("stopped"):
                        print("Kill switch engaged — exiting live loop.")
                        break
                    # Flush any speech-gated audio chunks (0 sent during silence!)
                    while not audio_q.empty():
                        chunk = audio_q.get_nowait()
                        await session.send_realtime_input(
                            audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                        )
                    vr = cap.grab_smart()
                    if vr.send_frame:
                        await session.send_realtime_input(
                            media=types.Blob(data=vr.jpeg_bytes, mime_type="image/jpeg")
                        )
                    await asyncio.sleep(0.35 if state.get("acting") else 0.75)
        finally:
            if mic_stream is not None:
                try:
                    mic_stream.stop()
                    mic_stream.close()
                except Exception:
                    pass
            write_state({"listening": False, "voice_level": None, "status_text": "Ready"}, persist=False)
    finally:
        cap.close()


if __name__ == "__main__":
    asyncio.run(main())
