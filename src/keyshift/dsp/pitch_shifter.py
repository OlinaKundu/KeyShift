"""Offline Rubber Band R3 processing. Arrays use (frames, channels)."""

from collections.abc import Callable, Iterable, Iterator

import numpy as np
import pylibrb as rb

BLOCK = 4096


def pitch_ratio(semitones: float, *, limit: int = 4) -> float:
    """Convert equal-tempered semitones into a pitch multiplier."""
    if not -limit <= semitones <= limit:
        raise ValueError(f"Semitones must be between -{limit} and +{limit}.")
    return 2.0 ** (semitones / 12.0)


def shift_blocks(
    read: Callable[[], Iterable[np.ndarray]],
    rate: int,
    channels: int,
    frames: int,
    semitones: float,
    formant: bool = True,
) -> Iterator[np.ndarray]:
    """Read the same signal twice, preserving one engine state across blocks."""
    if frames <= 0 or not 1 <= channels <= rb.MAX_CHANNELS_NUM:
        raise ValueError("Expected nonempty audio with a supported channel count.")
    if not rb.MIN_SAMPLE_RATE <= rate <= rb.MAX_SAMPLE_RATE:
        raise ValueError(f"Unsupported sample rate: {rate} Hz.")
    opt = rb.Option
    flags = opt.PROCESS_OFFLINE | opt.ENGINE_FINER | opt.CHANNELS_TOGETHER
    flags |= opt.FORMANT_PRESERVED if formant else opt.FORMANT_SHIFTED
    engine = rb.RubberBandStretcher(rate, channels, flags, 1.0, pitch_ratio(semitones))
    if engine.engine_version != 3:
        raise RuntimeError("Rubber Band R3 is unavailable.")
    engine.set_expected_input_duration(frames)
    engine.set_max_process_size(BLOCK)

    # R3 studies the whole track first. Drain output only on the second pass.
    emitted = 0
    for studying in (True, False):
        seen = 0
        for block in read():
            if block.ndim != 2 or block.shape[1] != channels or not 0 < len(block) <= BLOCK:
                raise ValueError("Unexpected block shape.")
            data = np.ascontiguousarray(block.T, dtype=np.float32)
            if not np.isfinite(data).all():
                raise ValueError("Audio contains non-finite samples.")
            seen += len(block)
            if seen > frames:
                raise ValueError("More audio than expected.")
            if studying:
                engine.study(data, final=seen == frames)
                continue
            engine.process(data, final=seen == frames)
            while engine.available() > 0:
                result = engine.retrieve(min(BLOCK, engine.available())).T.copy()
                if not len(result) or not np.isfinite(result).all():
                    raise RuntimeError("Rubber Band returned an invalid block.")
                emitted += len(result)
                yield result
        if seen != frames:
            raise ValueError("Incomplete audio input.")
    if not engine.is_done() or abs(emitted - frames) * 1000 >= frames:
        raise RuntimeError(f"Unexpected output duration: {emitted} of {frames} frames.")


def shift_pitch(
    audio: np.ndarray, rate: int, semitones: float, formant: bool = True
) -> np.ndarray:
    """Shift a mono vector or frame-by-channel array and return the same layout."""
    if audio.ndim not in (1, 2):
        raise ValueError("Expected a mono vector or a (frames, channels) array.")
    samples = audio[:, None] if audio.ndim == 1 else audio

    def read() -> Iterator[np.ndarray]:
        for start in range(0, len(samples), BLOCK):
            yield samples[start : start + BLOCK]

    blocks = shift_blocks(read, rate, samples.shape[1], len(samples), semitones, formant)
    output = np.concatenate(list(blocks), axis=0)
    return output[:, 0] if audio.ndim == 1 else output
