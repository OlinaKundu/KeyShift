"""Stateful live R3 processor, confined to the processing thread."""

from dataclasses import dataclass
import numpy as np
import pylibrb as rb
import soxr

from ..dsp.pitch_shifter import pitch_ratio
from .ring import Ring


@dataclass(frozen=True)
class Parameters:
    semitones: float = 0
    formant: bool = True
    bypass: bool = False

    def __post_init__(self) -> None:
        if not -12 <= self.semitones <= 12:
            raise ValueError("Pitch must be within one octave.")


def ramp(current: float, target: float, step: float) -> float:
    """Slew in semitones without overshooting the target."""
    return current + max(-step, min(step, target - current))


def remix(block: np.ndarray, channels: int) -> np.ndarray:
    """Use front L/R for surround sources. Duplicate mono or average for mono."""
    if channels == 1:
        return block.mean(axis=1, keepdims=True)
    if block.shape[1] == 1:
        return np.repeat(block, 2, axis=1)
    if block.shape[1] > 2:
        stereo = block[:, :2].copy()
        stereo += 0.707 * block[:, 2:3]  # centre, omit LFE
        for i in range(4, block.shape[1]):
            stereo[:, i % 2] += 0.5 * block[:, i]
        return stereo / (1.707 + 0.5 * ((block.shape[1] - 3) // 2))
    return block


class Processor:
    """Compensate R3 startup delay and crossfade to the aligned dry signal."""

    def __init__(self, rate: int, out_rate: int, channels: int, params: Parameters):
        self.rate, self.channels = rate, channels
        self.pitch = params.semitones
        self.formant = params.formant
        self.mix = float(params.bypass)
        self.dry = Ring(rate * 2, channels)
        self.converter = (soxr.ResampleStream(rate, out_rate, channels, dtype="float32")
                          if rate != out_rate else None)
        opt = rb.Option
        flags = (opt.PROCESS_REALTIME | opt.ENGINE_FINER | opt.CHANNELS_TOGETHER
                 | opt.PitchHighConsistency | opt.THREADING_NEVER)
        flags |= opt.FORMANT_PRESERVED if params.formant else opt.FORMANT_SHIFTED
        self.rb = rb.RubberBandStretcher(rate, channels, flags, 1., pitch_ratio(self.pitch, limit=12))
        if self.rb.engine_version != 3:
            raise RuntimeError("Rubber Band R3 is unavailable.")
        pad = self.rb.get_preferred_start_pad()
        self.skip = self.rb.get_start_delay()
        self.rb.set_max_process_size(max(pad, 4096))
        if pad:
            self.rb.process(np.zeros((channels, pad), np.float32))

    def process(self, block: np.ndarray, params: Parameters) -> np.ndarray:
        audio = remix(block, self.channels)
        if not self.dry.push(audio):
            raise RuntimeError("R3 stopped returning audio.")
        # Limit pitch motion to 36 semitones/s; update once per 10 ms hop.
        new = ramp(self.pitch, params.semitones, 36 * len(block) / self.rate)
        if new != self.pitch:
            self.pitch = new
            self.rb.pitch_scale = pitch_ratio(new, limit=12)
        if params.formant != self.formant:
            self.formant = params.formant
            self.rb.set_formant_options(rb.Option.FORMANT_PRESERVED if self.formant
                                        else rb.Option.FORMANT_SHIFTED)
        self.rb.process(np.ascontiguousarray(audio.T))
        drop = min(self.skip, self.rb.available())
        if drop:
            self.rb.retrieve(drop)
            self.skip -= drop
        count = min(self.rb.available(), self.dry.fill)
        if not count:
            return np.empty((0, self.channels), np.float32)
        wet = self.rb.retrieve(count).T
        dry = np.empty_like(wet, order="C")
        self.dry.pull(dry)
        target = float(params.bypass)
        if self.mix != target:
            end = ramp(self.mix, target, count / (0.025 * self.rate))
            weights = np.linspace(self.mix, end, count, dtype=np.float32)[:, None]
            result = wet + weights * (dry - wet)
            self.mix = end
        else:
            result = dry if self.mix else wet
        if self.converter:
            result = self.converter.resample_chunk(np.ascontiguousarray(result))
        return result
