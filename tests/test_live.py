"""Exercise the production callback directly without opening hardware."""

import ctypes as ct
import numpy as np
import pytest

from src.keyshift.engine.devices import Device, guard
from src.keyshift.engine.live import LiveEngine
from src.keyshift.engine.processor import Parameters, Processor, ramp
from src.keyshift.engine.ring import Ring, render, HOST, STARVED


def callback(ring: Ring, frames: int, flags: int = 0) -> np.ndarray:
    output = np.full((frames, ring.data.shape[1]), np.nan, np.float32)
    render.ctypes(None, output.ctypes.data_as(ct.POINTER(ct.c_float)), frames, None,
                  flags, ring.info.ctypes.data_as(ct.POINTER(ct.c_int64)))
    return output


def test_ring_wrap_and_overflow():
    ring = Ring(5, 2)
    data = np.arange(16, dtype="f").reshape(8, 2)
    assert ring.push(data[:4])
    assert not ring.push(data[4:6])
    assert ring.dropped == 1
    first = np.empty_like(data[:3])
    assert ring.pull(first)
    np.testing.assert_array_equal(first, data[:3])
    assert ring.push(data[4:])
    np.testing.assert_array_equal(callback(ring, 5), data[3:])
    assert not ring.pull(first)
    assert ring.fill == 0


def test_native_prefill_starvation_and_recovery():
    q = Ring(8, 1, target=4)
    q.push(np.ones((3, 1)))
    assert not callback(q, 2).any()
    assert q.info[STARVED] == 0
    q.push(np.ones((1, 1)))
    assert callback(q, 3).min() == 1
    assert not callback(q, 2).any()
    assert q.info[STARVED] == 1
    q.push(np.ones((3, 1)))
    assert callback(q, 4, 4).min() == 1
    assert q.info[HOST] == 1


@pytest.mark.parametrize("start,end", [(-12, 12), (3.1, -7.3), (0, 0)])
def test_slew(start, end):
    v = start
    for _ in range(100):
        next_v = ramp(v, end, .36)
        assert abs(next_v - v) < .36001
        assert min(v, end) <= next_v <= max(v, end)
        v = next_v
    assert v == pytest.approx(end)


def test_same_endpoint_different_indices():
    source = Device(22, "USB Speakers [Loopback]", 48000, 2)
    with pytest.raises(ValueError, match="Volume mixer"):
        LiveEngine(source, Device(14, "usb speakers", 48000, 2))
    guard(source, Device(22, "Headphones", 48000, 2))


@pytest.mark.parametrize("ms", [99, 1001])
def test_buffer_limits(ms):
    with pytest.raises(ValueError, match="Buffer"):
        LiveEngine(Device(1, "Cable [Loopback]", 48000, 2),
                   Device(2, "Speakers", 44100, 2), ms)


@pytest.mark.parametrize("channels,source_channels", [(1, 2), (2, 1)])
def test_realtime_pitch_and_resampling(channels, source_channels):
    p = Parameters(2)
    dsp = Processor(48000, 44100, channels, p)
    signal = (.1 * np.sin(2 * np.pi * 440 * np.arange(96000) / 48000)).astype("f")
    audio = np.repeat(signal[:, None], source_channels, axis=1)
    y = np.concatenate([dsp.process(b, p) for b in np.split(audio, 200)])
    assert y.shape[1] == channels
    assert 1.8 < len(y) / 44100 <= 2
    center = y[15000:-5000, 0]
    freq = np.argmax(abs(np.fft.rfft(center * np.hanning(len(center)), 262144))) * 44100 / 262144
    assert abs(freq - 493.883) < 1


def test_bypass_returns_aligned_original_after_crossfade():
    p = Parameters(-4)
    dsp = Processor(48000, 48000, 2, p)
    source = np.random.default_rng(7).normal(0, .1, (48000, 2)).astype("f")
    chunks = []
    for i, block in enumerate(np.split(source, 100)):
        chunks.append(dsp.process(block, p if i < 30 else Parameters(6, False, True)))
    result = np.concatenate(chunks)
    assert dsp.pitch == 6 and not dsp.formant
    np.testing.assert_array_equal(result[-10000:], source[len(result)-10000:len(result)])
