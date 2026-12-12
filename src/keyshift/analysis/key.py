"""Real-time key detection using pure-NumPy chromagram and Krumhansl-Kessler profiles."""

from collections import deque
import ctypes
from dataclasses import dataclass
import math
from threading import Event, Lock, Thread
import time
from typing import Literal

import numpy as np

from .keys import Key, relative_key

ConfidenceLevel = Literal["unknown", "low", "medium", "high"]

FRAME_SIZE = 8192
HOP_SIZE = 4096
MIN_FREQ = 65.0
MAX_FREQ = 2000.0
SILENCE_RMS = 3e-4  # ~ -70 dBFS
WINDOW_SECONDS = 35.0
MIN_ANALYSIS_SECONDS = 2.0

# Krumhansl & Kessler (1982/1990) probe-tone profiles (C .. B).
_KK_MAJOR = np.array(
    [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88],
    dtype=np.float64,
)
_KK_MINOR = np.array(
    [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17],
    dtype=np.float64,
)


def _normalize_profile(vec: np.ndarray) -> np.ndarray:
    centered = vec - vec.mean()
    return centered / (np.linalg.norm(centered) + 1e-12)


_KEYS: list[Key] = [Key(pc, "major") for pc in range(12)] + [Key(pc, "minor") for pc in range(12)]
_PROFILES = np.vstack(
    [_normalize_profile(np.roll(_KK_MAJOR, pc)) for pc in range(12)]
    + [_normalize_profile(np.roll(_KK_MINOR, pc)) for pc in range(12)]
)


@dataclass(frozen=True)
class KeyEstimate:
    key: Key | None = None
    runner_up: Key | None = None
    relative: Key | None = None
    confidence: float = 0.0
    confidence_level: ConfidenceLevel = "unknown"
    correlation: float = 0.0
    tuning_cents: float = 0.0
    active_seconds: float = 0.0
    required_seconds: float = MIN_ANALYSIS_SECONDS
    ready: bool = False

    @property
    def name(self) -> str:
        if not self.ready or self.key is None:
            return "unknown"
        return f"{self.key.pitch_class}:{self.key.mode}"


def _lowpass_fir(rate: int, cutoff: float, factor: int) -> np.ndarray:
    taps = factor * 8 + 1
    n = np.arange(taps, dtype=np.float64) - (taps - 1) / 2.0
    fc = cutoff / rate
    h = np.sinc(2.0 * fc * n) * np.hanning(taps)
    h /= h.sum()
    return h.astype(np.float32)


class KeyAnalyzer:
    """Incremental pure-NumPy chromagram + tuning estimator + KK key scorer."""

    def __init__(
        self,
        rate: int,
        frame_size: int = FRAME_SIZE,
        hop_size: int = HOP_SIZE,
        window_seconds: float = WINDOW_SECONDS,
        min_seconds: float = MIN_ANALYSIS_SECONDS,
    ):
        if rate <= 0:
            raise ValueError("Sample rate must be positive.")
        self.input_rate = int(rate)
        self.factor = max(1, round(self.input_rate / 12000))
        self.rate = self.input_rate / self.factor
        self.frame_size = frame_size
        self.hop_size = hop_size
        self.window_seconds = window_seconds
        self.min_seconds = min_seconds

        self._fir = _lowpass_fir(self.input_rate, 2400.0, self.factor) if self.factor > 1 else None
        self._decim_tail = np.empty(0, dtype=np.float32)
        self._decim_phase = 0

        self._window = np.hanning(self.frame_size).astype(np.float32)
        freqs = np.fft.rfftfreq(self.frame_size, d=1.0 / self.rate)
        self._band_mask = (freqs >= MIN_FREQ) & (freqs <= MAX_FREQ)
        self._band_freqs = freqs[self._band_mask]
        self._band_indices = np.flatnonzero(self._band_mask)
        self._midi_base = 69.0 + 12.0 * np.log2(self._band_freqs / 440.0)

        self._buf = np.empty(0, dtype=np.float32)
        self.reset()

    def reset(self) -> None:
        self._decim_tail = np.empty(0, dtype=np.float32)
        self._decim_phase = 0
        self._buf = np.empty(0, dtype=np.float32)
        self._chroma = np.zeros(12, dtype=np.float64)
        self._active_frames = 0
        self._tuning_phasor = 1.0 + 0.0j
        self._tuning_weight = 0.0
        self._estimate = KeyEstimate(required_seconds=self.min_seconds)

    def _downsample(self, mono: np.ndarray) -> np.ndarray:
        if self.factor == 1:
            return mono
        assert self._fir is not None
        combined = np.concatenate((self._decim_tail, mono)) if len(self._decim_tail) else mono
        taps = len(self._fir)
        if len(combined) < taps:
            self._decim_tail = combined
            return np.empty(0, dtype=np.float32)
        filtered = np.convolve(combined, self._fir, mode="valid")
        self._decim_tail = combined[-(taps - 1):]
        out = filtered[self._decim_phase::self.factor]
        self._decim_phase = (self._decim_phase - len(filtered)) % self.factor
        return out.astype(np.float32, copy=False)

    def _update_tuning(self, mag: np.ndarray) -> float:
        band = mag[self._band_indices]
        if len(band) < 3:
            return self.tuning_cents
        peak_floor = 0.08 * float(band.max())
        if peak_floor <= 0.0:
            return self.tuning_cents
        local_max = (band[1:-1] > band[:-2]) & (band[1:-1] >= band[2:]) & (band[1:-1] >= peak_floor)
        rel_idx = np.flatnonzero(local_max) + 1
        if not len(rel_idx):
            return self.tuning_cents

        bins = self._band_indices[rel_idx]
        # Quadratic interpolation on log magnitude for sub-bin frequency accuracy.
        ym1 = np.log(mag[bins - 1] + 1e-12)
        y0 = np.log(mag[bins] + 1e-12)
        yp1 = np.log(mag[bins + 1] + 1e-12)
        denom = ym1 - 2.0 * y0 + yp1
        valid = denom < -1e-12
        delta = np.zeros_like(denom)
        delta[valid] = np.clip(0.5 * (ym1[valid] - yp1[valid]) / denom[valid], -0.5, 0.5)
        peak_freqs = (bins + delta) * (self.rate / self.frame_size)
        midi = 69.0 + 12.0 * np.log2(peak_freqs / 440.0)
        cents = 100.0 * (midi - np.round(midi))
        weights = mag[bins].astype(np.float64) ** 2
        phasor = np.sum(weights * np.exp(1j * 2.0 * np.pi * cents / 100.0))
        w_sum = float(np.sum(weights))
        if w_sum > 0.0:
            decay = 0.92
            self._tuning_phasor = decay * self._tuning_phasor + phasor
            self._tuning_weight = decay * self._tuning_weight + w_sum
        return self.tuning_cents

    @property
    def tuning_cents(self) -> float:
        if self._tuning_weight <= 0.0 or abs(self._tuning_phasor) < 1e-12:
            return 0.0
        return float(100.0 * math.atan2(self._tuning_phasor.imag, self._tuning_phasor.real) / (2.0 * math.pi))

    def _frame_chroma(self, mag: np.ndarray, tuning_cents: float) -> np.ndarray:
        midi = self._midi_base - (tuning_cents / 100.0)
        nearest = np.round(midi)
        dist = midi - nearest  # [-0.5, 0.5]
        pc = np.mod(nearest.astype(np.int32), 12)
        # Sharp Gaussian semitone weighting suppresses off-pitch energy and leakage.
        weights = np.exp(-0.5 * (dist / 0.18) ** 2) * mag[self._band_indices]
        chroma = np.bincount(pc, weights=weights, minlength=12).astype(np.float64)
        norm = float(np.linalg.norm(chroma))
        if norm > 0.0:
            chroma /= norm
        return chroma

    def _score_chroma(self, active_seconds: float, tuning_cents: float) -> KeyEstimate:
        c = self._chroma
        norm = float(np.linalg.norm(c - c.mean()))
        if norm < 1e-12 or self._active_frames == 0:
            return KeyEstimate(active_seconds=active_seconds, required_seconds=self.min_seconds)
        c_norm = (c - c.mean()) / norm
        scores = _PROFILES @ c_norm
        order = np.argsort(scores)[::-1]
        best_i = int(order[0])
        second_i = int(order[1])
        r1 = float(scores[best_i])
        r2 = float(scores[second_i])
        gap = max(0.0, r1 - r2)
        best = _KEYS[best_i]
        runner_up = _KEYS[second_i]
        ready = active_seconds >= self.min_seconds
        if not ready:
            level: ConfidenceLevel = "unknown"
        elif gap >= 0.12 and r1 >= 0.55:
            level = "high"
        elif gap >= 0.04 and r1 >= 0.35:
            level = "medium"
        else:
            level = "low"
        return KeyEstimate(
            key=best if ready else None,
            runner_up=runner_up if ready else None,
            relative=relative_key(best) if ready else None,
            confidence=gap if ready else 0.0,
            confidence_level=level,
            correlation=r1,
            tuning_cents=tuning_cents,
            active_seconds=active_seconds,
            required_seconds=self.min_seconds,
            ready=ready,
        )

    def process(self, audio: np.ndarray) -> KeyEstimate:
        """Feed mono or (frames, channels) float32 audio and return latest KeyEstimate."""
        if audio.size == 0:
            return self._estimate
        mono = audio.mean(axis=1, dtype=np.float32) if audio.ndim == 2 else np.asarray(audio, dtype=np.float32)
        decimated = self._downsample(mono)
        if len(decimated):
            self._buf = np.concatenate((self._buf, decimated)) if len(self._buf) else decimated

        hop_seconds = self.hop_size / self.rate
        alpha = 1.0 - math.exp(-hop_seconds / max(1.0, self.window_seconds))

        while len(self._buf) >= self.frame_size:
            frame = self._buf[:self.frame_size]
            self._buf = self._buf[self.hop_size:]
            rms = float(np.sqrt(np.mean(frame * frame)))
            if rms < SILENCE_RMS:
                continue
            mag = np.abs(np.fft.rfft(frame * self._window))
            tuning = self._update_tuning(mag)
            chroma = self._frame_chroma(mag, tuning)
            if float(chroma.max()) <= 0.0:
                continue
            self._active_frames += 1
            weight = max(alpha, 1.0 / self._active_frames)
            self._chroma = (1.0 - weight) * self._chroma + weight * chroma
            active_seconds = self._active_frames * hop_seconds
            self._estimate = self._score_chroma(active_seconds, tuning)
        return self._estimate

    def estimate(self) -> KeyEstimate:
        return self._estimate


def detect_key(audio: np.ndarray, rate: int, min_seconds: float = MIN_ANALYSIS_SECONDS) -> KeyEstimate:
    """Analyze a finite audio clip synchronously."""
    analyzer = KeyAnalyzer(rate, min_seconds=min_seconds)
    return analyzer.process(audio)


class KeyDisplayStabilizer:
    """Prevent UI key flickering by requiring a candidate change to hold steadily."""

    def __init__(self, hold_seconds: float = 3.0):
        self.hold_seconds = hold_seconds
        self.displayed: Key | None = None
        self._candidate: Key | None = None
        self._candidate_since: float = 0.0

    def reset(self) -> None:
        self.displayed = None
        self._candidate = None
        self._candidate_since = 0.0

    def update(self, estimate: KeyEstimate, now: float | None = None) -> Key | None:
        ts = time.monotonic() if now is None else now
        if not estimate.ready or estimate.key is None:
            return self.displayed
        if self.displayed is None:
            self.displayed = estimate.key
            self._candidate = None
            return self.displayed
        if estimate.key == self.displayed:
            self._candidate = None
            return self.displayed
        if estimate.key != self._candidate:
            self._candidate = estimate.key
            self._candidate_since = ts
            return self.displayed
        if ts - self._candidate_since >= self.hold_seconds:
            self.displayed = estimate.key
            self._candidate = None
        return self.displayed


class KeyDetector:
    """Low-priority background key detector fed via a non-blocking bounded queue."""

    def __init__(self, rate: int, max_blocks: int = 250, min_seconds: float = MIN_ANALYSIS_SECONDS):
        self.analyzer = KeyAnalyzer(rate, min_seconds=min_seconds)
        self._queue: deque[np.ndarray] = deque(maxlen=max_blocks)
        self._stop = Event()
        self._reset_flag = False
        self._lock = Lock()
        self._estimate = KeyEstimate(required_seconds=min_seconds)
        self.dropped = 0
        self._max_blocks = max_blocks
        self._thread = Thread(target=self._run, name="Key detector", daemon=True)

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def reset(self) -> None:
        self._queue.clear()
        with self._lock:
            self._reset_flag = True
            self._estimate = KeyEstimate(required_seconds=self.analyzer.min_seconds)

    def feed(self, block: np.ndarray) -> None:
        """Copy PRE-shift audio to mono and enqueue without blocking; drop oldest if full."""
        if self._stop.is_set() or block.size == 0:
            return
        if block.ndim == 2 and block.shape[1] > 1:
            mono = block.mean(axis=1, dtype=np.float32)
        elif block.ndim == 2:
            mono = np.array(block[:, 0], dtype=np.float32, copy=True)
        else:
            mono = np.array(block, dtype=np.float32, copy=True)
        if len(self._queue) >= self._max_blocks:
            self.dropped += 1
        self._queue.append(mono)

    @property
    def estimate(self) -> KeyEstimate:
        with self._lock:
            return self._estimate

    def _lower_priority(self) -> None:
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetCurrentThread()
            kernel32.SetThreadPriority(handle, -1)  # THREAD_PRIORITY_BELOW_NORMAL
        except Exception:
            pass

    def _run(self) -> None:
        self._lower_priority()
        while not self._stop.is_set():
            with self._lock:
                need_reset = self._reset_flag
                self._reset_flag = False
            if need_reset:
                self.analyzer.reset()
            batch: list[np.ndarray] = []
            while self._queue and len(batch) < 32:
                try:
                    batch.append(self._queue.popleft())
                except IndexError:
                    break
            if not batch:
                time.sleep(0.03)
                continue
            chunk = np.concatenate(batch) if len(batch) > 1 else batch[0]
            est = self.analyzer.process(chunk)
            with self._lock:
                if not self._reset_flag:
                    self._estimate = est
