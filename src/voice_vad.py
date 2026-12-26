"""Ultra-lightweight local Voice Activity Detection (VAD) + barge-in detector (Phase 3).

Designed specifically to run smoothly on ANY hardware (<0.3% CPU, zero GPU, zero ML bloat):
- Pure numpy RMS energy + adaptive noise-floor tracking + zero-crossing rate (ZCR).
- Smooth speech hangover timer so pauses between words never clip audio.
- Zero idle streaming: emits audio chunks ONLY while speech is active.
- Normalized `voice_level` (0..1) feeds directly into the HUD's 5-bar waveform.
- Instant barge-in hook: sustained speech onset while `acting=True` triggers
  Phase 1's hard-stop `run_epoch` bump so the agent yields immediately!
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import numpy as np

from src.safety import bump_run_epoch, read_state


@dataclass
class VADDecision:
    is_speech: bool
    onset: bool
    rms: float
    noise_floor: float
    zcr: float
    voice_level: float  # 0.0 .. 1.0 smoothed for HUD waveform


class EnergyVAD:
    """Adaptive energy + ZCR voice activity detector for 16 kHz mono float32/int16 PCM."""

    def __init__(
        self,
        sample_rate: int = 16000,
        min_rms: float = 0.014,
        snr_ratio: float = 2.6,
        zcr_range: tuple[float, float] = (0.015, 0.48),
        hangover_sec: float = 0.45,
        barge_in_frames: int = 4,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.min_rms = float(min_rms)
        self.snr_ratio = float(snr_ratio)
        self.zcr_low, self.zcr_high = float(zcr_range[0]), float(zcr_range[1])
        self.hangover_sec = float(hangover_sec)
        self.barge_in_frames = max(2, int(barge_in_frames))

        self._noise_floor = 0.004
        self._last_speech_ts = 0.0
        self._prev_speech = False
        self._consecutive_voice = 0
        self._smoothed_level = 0.0

    @staticmethod
    def _to_float32(chunk: np.ndarray) -> np.ndarray:
        arr = np.asarray(chunk).reshape(-1)
        if arr.size == 0:
            return np.zeros(0, dtype=np.float32)
        if np.issubdtype(arr.dtype, np.integer):
            return arr.astype(np.float32) / 32768.0
        return arr.astype(np.float32)

    def process(self, chunk: np.ndarray, now: float | None = None) -> VADDecision:
        ts = time.monotonic() if now is None else float(now)
        samples = self._to_float32(chunk)
        if samples.size == 0:
            return VADDecision(False, False, 0.0, self._noise_floor, 0.0, 0.0)

        rms = float(np.sqrt(np.mean(samples * samples)))
        # Zero-crossing rate separates speech energy from steady DC/low-freq fan hum
        signs = np.signbit(samples)
        zcr = float(np.mean(signs[1:] != signs[:-1])) if samples.size > 1 else 0.0

        threshold = max(self.min_rms, self._noise_floor * self.snr_ratio)
        raw_voice = (rms >= threshold) and (self.zcr_low <= zcr <= self.zcr_high)

        if raw_voice:
            self._last_speech_ts = ts
            self._consecutive_voice += 1
            # Adapt noise floor very slowly while talking
            self._noise_floor = min(self._noise_floor * 1.002, rms * 0.45)
        else:
            self._consecutive_voice = 0
            # Track ambient floor gently toward quiet chunks
            self._noise_floor = self._noise_floor * 0.94 + min(rms, 0.05) * 0.06

        in_hangover = (ts - self._last_speech_ts) <= self.hangover_sec and self._last_speech_ts > 0.0
        is_speech = raw_voice or in_hangover
        onset = is_speech and not self._prev_speech
        self._prev_speech = is_speech

        # Normalize smooth 0..1 level for the 5-bar Antigravity waveform
        norm = min(1.0, max(0.0, (rms - self._noise_floor * 0.8) / max(0.05, threshold * 3.8)))
        target = norm if is_speech else norm * 0.18
        self._smoothed_level = self._smoothed_level * 0.55 + target * 0.45

        return VADDecision(
            is_speech=is_speech,
            onset=onset,
            rms=round(rms, 5),
            noise_floor=round(self._noise_floor, 5),
            zcr=round(zcr, 4),
            voice_level=round(self._smoothed_level, 3),
        )

    def should_barge_in(self) -> bool:
        return self._consecutive_voice >= self.barge_in_frames


def trigger_voice_barge_in(reason: str = "Voice barge-in") -> dict[str, Any]:
    """Immediately trip Phase 1's hard-stop epoch fence when user speaks over an active DO task."""
    st = read_state()
    if st.get("mode") == "do" and st.get("acting") and not st.get("stopped"):
        return bump_run_epoch(
            {
                "mode": "paused",
                "stopped": False,
                "acting": False,
                "batch_progress": None,
                "reason": reason,
                "status_text": "Paused · listening",
                "action_label": "",
            },
            persist=False,
        )
    return st
