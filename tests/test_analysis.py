"""Tests for key math, pure-NumPy key detection, stabilizer, thread safety, and UI."""

import os
from pathlib import Path
import time
import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from src.keyshift.analysis.key import (
    KeyDetector, KeyDisplayStabilizer, KeyEstimate, detect_key,
)
from src.keyshift.analysis.keys import (
    Key, all_keys, flip_mode, format_key, note_name, relative_key,
    semitones_for_target, shift_key,
)
from src.keyshift.engine.devices import Device
from src.keyshift.engine.processor import Parameters, Processor
from src.keyshift.engine.ring import HOST, PLAYING, STARVED, Ring, render
from src.keyshift.engine.routing import AutoRouter, Endpoint
from src.keyshift.ui.window import Window


def synthesize_key(key: Key, rate: int = 48000, cents: float = 0.0) -> np.ndarray:
    """Generate a tonic triad followed by a diatonic scale sequence with harmonics."""
    triad = [0, 4, 7] if key.mode == "major" else [0, 3, 7]
    scale = [0, 2, 4, 5, 7, 9, 11, 12] if key.mode == "major" else [0, 2, 3, 5, 7, 8, 10, 12]
    parts = []

    t_chord = np.arange(int(rate * 1.2)) / rate
    chord = np.zeros_like(t_chord)
    for iv in triad:
        freq = 440.0 * 2.0 ** (((60 + key.pitch_class + iv) - 69 + cents / 100.0) / 12.0)
        for harmonic, amp in ((1, 0.20), (2, 0.08), (3, 0.04)):
            chord += amp * np.sin(2.0 * np.pi * freq * harmonic * t_chord)
    parts.append(chord)

    t_note = np.arange(int(rate * 0.30)) / rate
    env = np.sin(np.pi * t_note / 0.30) ** 0.5
    for iv in scale:
        freq = 440.0 * 2.0 ** (((60 + key.pitch_class + iv) - 69 + cents / 100.0) / 12.0)
        note = np.zeros_like(t_note)
        for harmonic, amp in ((1, 0.25), (2, 0.10), (3, 0.05)):
            note += amp * np.sin(2.0 * np.pi * freq * harmonic * t_note)
        parts.append(note * env)

    return np.concatenate(parts).astype(np.float32)


def test_sharps_and_flats_naming():
    assert note_name(1, prefer_flats=False) == "C#"
    assert note_name(1, prefer_flats=True) == "Db"
    assert format_key(Key(6, "minor"), prefer_flats=False) == "F# minor"
    assert format_key(Key(6, "minor"), prefer_flats=True) == "Gb minor"
    assert format_key(Key(10, "major"), prefer_flats=True) == "Bb major"


def test_relative_and_flip_mapping():
    assert relative_key(Key(0, "major")) == Key(9, "minor")
    assert relative_key(Key(9, "minor")) == Key(0, "major")
    assert relative_key(Key(6, "minor")) == Key(9, "major")
    assert flip_mode(Key(0, "major")) == Key(0, "minor")
    assert flip_mode(Key(0, "minor")) == Key(0, "major")


@pytest.mark.parametrize("shift", range(-12, 13))
def test_shift_key_all_semitones(shift: int):
    orig = Key(2, "minor")  # D minor
    shifted = shift_key(orig, shift)
    assert shifted == Key((2 + shift) % 12, "minor")


def test_target_key_to_semitones_minimal_and_tiebreak():
    c_maj = Key(0, "major")
    expected = {0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 5: 5, 6: 6, 7: -5, 8: -4, 9: -3, 10: -2, 11: -1}
    for pc, shift in expected.items():
        got = semitones_for_target(c_maj, Key(pc, "major"))
        assert got == shift
        assert -12 <= got <= 12
        assert shift_key(c_maj, got).pitch_class == pc


@pytest.mark.parametrize("cents", [0.0, 30.0, -30.0])
def test_synthetic_24_keys_and_tuning(cents: float):
    rate = 48000
    hits = 0
    for key in all_keys():
        audio = synthesize_key(key, rate=rate, cents=cents)
        est = detect_key(audio, rate)
        assert est.ready
        assert est.relative == relative_key(est.key)
        assert est.confidence >= 0.0
        assert abs(est.tuning_cents - cents) < 5.0
        if est.key == key:
            hits += 1
    assert hits >= 22  # 24/24 expected; require >= 91% in unit guard


def test_silence_returns_unknown():
    est = detect_key(np.zeros(48000 * 4, dtype=np.float32), 48000)
    assert est.name == "unknown"
    assert est.key is None
    assert est.ready is False
    assert est.confidence_level == "unknown"


def test_stabilizer_prevents_flicker():
    stab = KeyDisplayStabilizer(hold_seconds=3.0)
    c_maj = KeyEstimate(key=Key(0, "major"), ready=True, confidence=0.2, confidence_level="high")
    d_maj = KeyEstimate(key=Key(2, "major"), ready=True, confidence=0.1, confidence_level="medium")
    assert stab.update(c_maj, now=0.0) == Key(0, "major")
    assert stab.update(d_maj, now=1.0) == Key(0, "major")
    assert stab.update(d_maj, now=2.5) == Key(0, "major")
    assert stab.update(c_maj, now=2.6) == Key(0, "major")  # reverted before hold elapsed
    assert stab.update(d_maj, now=3.0) == Key(0, "major")
    assert stab.update(d_maj, now=5.9) == Key(0, "major")
    assert stab.update(d_maj, now=6.1) == Key(2, "major")


def test_detector_thread_nonblocking_drop_and_reset():
    small = KeyDetector(48000, max_blocks=4, min_seconds=1.5)
    audio = synthesize_key(Key(4, "major"), rate=48000)
    blocks = [audio[i:i + 480] for i in range(0, len(audio), 480)]
    # Feeding before starting must drop cleanly without blocking
    for b in blocks[:20]:
        small.feed(np.column_stack((b, b)))
    assert small.dropped > 0

    det = KeyDetector(48000, max_blocks=512, min_seconds=1.5)
    det.start()
    try:
        for b in blocks:
            det.feed(np.column_stack((b, b)))
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not det.estimate.ready:
            time.sleep(0.05)
        assert det.estimate.ready
        assert det.estimate.key == Key(4, "major")
        det.reset()
        assert not det.estimate.ready
        assert det.estimate.name == "unknown"
    finally:
        det.stop()


def test_detector_alongside_dsp_no_underruns():
    import ctypes as ct
    rate = 48000
    hop = 480  # 10 ms
    channels = 2
    outgoing = Ring(rate * 2, channels, target=round(rate * 0.4))
    dsp = Processor(rate, rate, channels, Parameters(2, True, False))
    det = KeyDetector(rate)
    det.start()
    try:
        mono = synthesize_key(Key(0, "major"), rate=rate)
        stereo = np.column_stack((mono, mono))
        render_out = np.empty((hop, channels), np.float32)
        for i in range(0, len(stereo) - hop, hop):
            block = stereo[i:i + hop]
            det.feed(block)
            y = dsp.process(block, Parameters(2, True, False))
            if len(y):
                assert outgoing.push(y)
            render.ctypes(
                None,
                render_out.ctypes.data_as(ct.POINTER(ct.c_float)),
                hop,
                None,
                0,
                outgoing.info.ctypes.data_as(ct.POINTER(ct.c_int64)),
            )
        assert int(outgoing.info[STARVED] + outgoing.info[HOST]) == 0
    finally:
        det.stop()


def test_window_key_controls_override_and_track_reset(tmp_path: Path):
    app = QApplication.instance() or QApplication([])
    spk_id = "{spk}"
    cable_id = "{cable}"
    endpoints = [Endpoint(cable_id, "CABLE Input (VB-Audio Virtual Cable)"), Endpoint(spk_id, "Speakers")]
    sources = [Device(1, "CABLE Input (VB-Audio Virtual Cable) [Loopback]", 48000, 2, False, cable_id)]
    outputs = [
        Device(2, "CABLE Input (VB-Audio Virtual Cable)", 48000, 2, False, cable_id),
        Device(3, "Speakers", 48000, 2, True, spk_id),
    ]

    class StubBackend:
        def list_render_endpoints(self): return endpoints
        def get_default_output_ids(self): return {0: spk_id}
        def set_default_output_ids(self, targets): pass
        def is_endpoint_active(self, eid): return True

    win = Window(
        settings_path=tmp_path / "settings.json",
        router=AutoRouter(StubBackend(), tmp_path / "routing_state.json"),
        enumerator=lambda _f: (sources, outputs),
        enable_media=False,
    )
    try:
        # Simulate live detection of C major -> shift +2 -> D major
        win._detected_key = Key(0, "major")
        win._last_estimate = KeyEstimate(key=Key(0, "major"), ready=True, confidence=0.2, confidence_level="high")
        win._refresh_key_ui()
        win.slider.setValue(2)
        assert "Original: C major (A minor)" in win.key_readout.text()
        assert "Now: D major (B minor)" in win.key_readout.text()
        assert win.semitone_readout.text() == "+2 semitones"
        assert win.target_combo.currentData() == Key(2, "major")

        # Target-key picker sets slider to smallest |shift| (C major -> A major = -3)
        a_idx = next(i for i in range(win.target_combo.count()) if win.target_combo.itemData(i) == Key(9, "major"))
        win.target_combo.setCurrentIndex(a_idx)
        assert win.slider.value() == -3
        assert "Now: A major (F# minor)" in win.key_readout.text()

        # Sharps -> Flats toggle updates labels immediately
        win.flats_toggle.setChecked(True)
        assert "Now: A major (Gb minor)" in win.key_readout.text()
        win.slider.setValue(1)
        assert "Now: Db major (Bb minor)" in win.key_readout.text()

        # Reset returns to original key (0 semitones)
        win.reset.click()
        assert win.slider.value() == 0
        assert "0 semitones" in win.semitone_readout.text()

        # "Wrong key?" manual override + major<->minor flip + Auto return
        d_min_idx = next(i for i in range(win.override_combo.count()) if win.override_combo.itemData(i) == Key(2, "minor"))
        win.override_combo.setCurrentIndex(d_min_idx)
        assert win.active_original_key == Key(2, "minor")
        win.flip_mode_btn.click()
        assert win.active_original_key == Key(2, "major")
        assert win.auto_key_btn.isEnabled()

        # Track change clears manual override and resets detected key
        win._handle_track_change(("Song A", "Artist 1"))
        assert win.active_original_key == Key(2, "major")  # first non-empty track sets baseline
        win._handle_track_change(("Song B", "Artist 2"))
        assert win._manual_key is None
        assert win._detected_key is None

        # Manual override + Auto button
        win.override_combo.setCurrentIndex(d_min_idx)
        assert win.active_original_key == Key(2, "minor")
        win.auto_key_btn.click()
        assert win._manual_key is None
    finally:
        win.close()
