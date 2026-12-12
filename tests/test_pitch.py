"""Numerical checks against a known input, independent of Windows devices."""

import numpy as np
import pytest

from src.keyshift.dsp.pitch_shifter import pitch_ratio, shift_pitch


def tone(hz: float, rate: int = 48000) -> np.ndarray:
    """Include a partial final block to catch lost or padded tails."""
    t = np.arange(2 * rate + 317) / rate
    return (0.25 * np.sin(2 * np.pi * hz * t)).astype(np.float32)


def frequency(signal: np.ndarray, rate: int) -> float:
    """Estimate the strongest frequency away from start and end transients."""
    center = signal[rate // 4 : -rate // 4]
    spectrum = np.fft.rfft(center * np.hanning(len(center)), n=524288)
    return float(np.argmax(np.abs(spectrum)) * rate / 524288)


@pytest.mark.parametrize("steps, ratio", [(-4, 0.793700526), (0, 1), (2, 1.122462048),
                                         (4, 1.259921050)])
def test_ratio(steps: int, ratio: float) -> None:
    assert pitch_ratio(steps) == pytest.approx(ratio, abs=1e-8)


@pytest.mark.parametrize("steps", [-4, -2, -1, 0, 1, 2, 4])
@pytest.mark.parametrize("formant", [True, False])
def test_sine_accuracy(steps: int, formant: bool) -> None:
    shifted = shift_pitch(tone(440), 48000, steps, formant)
    expected = 440 * 2 ** (steps / 12)
    cents = 1200 * np.log2(frequency(shifted, 48000) / expected)
    assert abs(cents) <= 10


@pytest.mark.parametrize("rate", [44100, 48000])
@pytest.mark.parametrize("steps", [-4, -2, 0, 2, 4])
def test_duration(rate: int, steps: int) -> None:
    original = tone(440, rate)
    shifted = shift_pitch(original, rate, steps)
    assert abs(len(shifted) - len(original)) / len(original) < 0.001


def test_stereo_channel_order() -> None:
    stereo = np.column_stack((tone(330), tone(660)))
    output = shift_pitch(stereo, 48000, 2)
    assert output.shape == stereo.shape
    for channel, hz in enumerate((330, 660)):
        measured = frequency(output[:, channel], 48000)
        assert abs(1200 * np.log2(measured / (hz * 2 ** (2 / 12)))) <= 10


@pytest.mark.parametrize("steps", [-2, 2, 4])
@pytest.mark.parametrize("formant", [True, False])
def test_no_clipping_on_moderate_mix(steps: int, formant: bool) -> None:
    original = tone(220) + tone(440) + 0.5 * tone(880)
    shifted = shift_pitch(original, 48000, steps, formant)
    assert np.isfinite(shifted).all()
    assert 0.01 < np.max(np.abs(shifted)) < 1.0
