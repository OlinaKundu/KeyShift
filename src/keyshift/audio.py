"""Windows endpoint discovery, float WAV capture and blocking playback."""

import logging
import math
import time
from pathlib import Path
from queue import Empty, SimpleQueue

import numpy as np
import pyaudiowpatch as pa
import sounddevice as sd
import soundfile as sf

log = logging.getLogger(__name__)


def devices() -> None:
    """List playback and loopback devices in their respective API namespaces."""
    hosts = sd.query_hostapis()
    print("Playback (sounddevice, * default)")
    for index, device in enumerate(sd.query_devices()):
        channels = device["max_output_channels"]
        if channels:
            star = "*" if index == sd.default.device[1] else " "
            host = hosts[device["hostapi"]]["name"]
            print(f"{star} {index} {device['name']} [{host}] "
                  f"{device['default_samplerate']:g} Hz, {channels} ch")
    print("WASAPI loopback (PyAudioWPatch, * recording source)")
    with pa.PyAudio() as api:
        try:
            default = api.get_default_wasapi_loopback()["index"]
        except (OSError, LookupError, ValueError) as exc:
            log.warning("No default loopback: %s", exc)
            default = None
        for device in api.get_loopback_device_info_generator():
            star = "*" if device["index"] == default else " "
            print(f"{star} {device['index']} {device['name']} "
                  f"{device['defaultSampleRate']:g} Hz, {device['maxInputChannels']} ch")


def record(path: Path, seconds: float) -> None:
    """Capture exactly the requested frames, without padding a stalled endpoint."""
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Recording duration must be finite and positive.")
    packets: SimpleQueue[tuple[bytes, int]] = SimpleQueue()

    def receive(data: bytes, count: int, timing: dict, status: int) -> tuple[None, int]:
        packets.put((data, status))
        return None, pa.paContinue

    with pa.PyAudio() as api:
        device = api.get_default_wasapi_loopback()
        rate = int(device["defaultSampleRate"])
        channels = device["maxInputChannels"]
        frames = round(rate * seconds)
        if frames < 1 or channels < 1:
            raise ValueError("No frames or input channels available.")
        log.info("Recording %s at %d Hz, %d ch", device["name"], rate, channels)
        written = quiet = 0
        peak = 0.0
        with sf.SoundFile(path, "x", rate, channels, subtype="FLOAT", format="WAV") as wav:
            with api.open(format=pa.paFloat32, input=True, rate=rate, channels=channels,
                          input_device_index=device["index"], frames_per_buffer=1024,
                          stream_callback=receive):
                deadline = time.monotonic() + seconds + 3
                while written < frames:
                    remaining = deadline - time.monotonic()
                    try:
                        data, status = packets.get(timeout=max(0.0, min(3.0, remaining)))
                    except Empty as exc:
                        raise RuntimeError(
                            f"WASAPI stalled after {written}/{frames} frames. Start audio "
                            "on the Windows default output before recording."
                        ) from exc
                    if status:
                        raise RuntimeError(f"WASAPI callback status {status}, possible dropped audio.")
                    block = np.frombuffer(data, np.float32).reshape(-1, channels)[:frames-written]
                    if not len(block) or not np.isfinite(block).all():
                        raise RuntimeError("Invalid WASAPI input buffer.")
                    wav.write(block)
                    written += len(block)
                    peak = max(peak, float(np.max(np.abs(block))))
                    if np.mean(block ** 2, dtype=np.float64) < 1e-6:
                        quiet += len(block)
    log.info("%d frames, peak %.5f, %.1f%% quiet", written, peak, 100 * quiet / written)
    if quiet > written / 2:
        log.warning("Mostly silent (over half below -60 dBFS RMS). Check playback and routing.")
    if peak >= 1:
        log.warning("Input reached full scale. Check for clipping.")


def play_pair(original: Path, shifted: Path) -> None:
    """Send A then B through a single default output stream in file order."""
    with sf.SoundFile(original) as a, sf.SoundFile(shifted) as b:
        if (a.samplerate, a.channels) != (b.samplerate, b.channels):
            raise ValueError("A/B formats differ.")
        with sd.OutputStream(samplerate=a.samplerate, channels=a.channels,
                             dtype="float32") as stream:
            for label, wav in (("A - original", a), ("B - shifted", b)):
                log.info("Playing %s", label)
                for block in wav.blocks(blocksize=4096, dtype="float32", always_2d=True):
                    if stream.write(block):
                        log.warning("Playback underflow during %s", label)
