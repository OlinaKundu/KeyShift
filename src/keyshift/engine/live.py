"""Thread ownership: capture manages streams, DSP produces, PortAudio consumes."""

from collections.abc import Callable
from dataclasses import dataclass
from threading import Thread, Event
import time

import numpy as np
import pyaudiowpatch as pa
import sounddevice as sd

from .devices import Device, guard
from .processor import Parameters, Processor
from .ring import Ring, render, STARVED, HOST, PLAYING, PEAK


@dataclass(frozen=True)
class Stats:
    input_peak: float = 0
    output_peak: float = 0
    buffer_ms: float = 0
    latency_ms: float = 0
    cpu: float = 0
    underruns: int = 0
    overruns: int = 0
    playing: bool = False


class LiveEngine:
    """Immutable settings and stats are exchanged by reference under CPython's GIL."""

    def __init__(self, source: Device, output: Device, buffer_ms: int = 400,
                 params: Parameters = Parameters(),
                 on_stop: Callable[[], None] | None = None,
                 device_check: Callable[[], bool] | None = None,
                 on_input_audio: Callable[[np.ndarray], None] | None = None):
        guard(source, output)
        if not 100 <= buffer_ms <= 1000:
            raise ValueError("Buffer must be 100–1000 ms.")
        self.source, self.output = source, output
        self.params = params
        self.on_stop = on_stop
        self.device_check = device_check
        self.on_input_audio = on_input_audio
        self.stats = Stats()
        self.error = ""
        self.ready = False
        self.hop = round(source.rate / 100)
        self.incoming = Ring(source.rate, source.channels)
        self.outgoing = Ring(output.rate * 2, output.channels, round(output.rate * buffer_ms / 1000))
        self.device_ms = 0.
        self.input_losses = 0
        self.stop_event = Event()
        self.thread = Thread(target=self._capture, name="WASAPI capture")

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def update(self, params: Parameters) -> None:
        self.params = params

    def _capture(self) -> None:
        try:
            with pa.PyAudio() as api:
                actual = api.get_device_info_by_index(self.source.index)
                if not actual["isLoopbackDevice"] or actual["name"] != self.source.name:
                    raise RuntimeError("Audio devices changed. Refresh the device list.")
                if sd.query_devices(self.output.index, "output")["name"] != self.output.name:
                    raise RuntimeError("Output changed. Refresh the device list.")
                # Pass the native callback directly, avoiding sounddevice's Python wrappers.
                sink = sd._StreamBase(
                    kind="output", samplerate=self.output.rate, device=self.output.index,
                    channels=self.output.channels, dtype="float32", latency="low",
                    blocksize=0, callback=render.address, wrap_callback=None,
                    userdata=sd._ffi.cast("void *", self.outgoing.memory.ctypes.data))
                with sink, api.open(input=True, format=pa.paFloat32, rate=self.source.rate,
                                    channels=self.source.channels, input_device_index=self.source.index,
                                    frames_per_buffer=self.hop) as stream:
                    self.device_ms = 1000 * (sink.latency + stream.get_input_latency())
                    worker = Thread(target=self._process, name="Rubber Band R3")
                    worker.start()
                    try:
                        next_check = time.monotonic() + .25
                        while not self.stop_event.is_set():
                            if not sink.active or not stream.is_active():
                                raise RuntimeError("Audio device stopped. Refresh and try again.")
                            if self.device_check and time.monotonic() >= next_check:
                                next_check = time.monotonic() + .25
                                if not self.device_check():
                                    raise RuntimeError("Output device disconnected. Restored default audio output.")
                            # Poll first: a blocking read on an idle loopback may never return.
                            if stream.get_read_available() < self.hop:
                                time.sleep(.002)
                                continue
                            try:
                                data = stream.read(self.hop)
                            except OSError as exc:
                                if exc.errno != pa.paInputOverflowed:
                                    raise
                                self.input_losses += 1
                                continue
                            self.incoming.push(np.frombuffer(data, np.float32).reshape(
                                -1, self.source.channels))
                    finally:
                        self.stop()
                        worker.join()
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
        finally:
            self.ready = False
            self.stop()
            if self.on_stop:
                try:
                    self.on_stop()
                except Exception as exc:
                    if not self.error:
                        self.error = str(exc) or type(exc).__name__

    def _process(self) -> None:
        try:
            dsp = Processor(self.source.rate, self.output.rate, self.output.channels, self.params)
            block = np.empty((self.hop, self.source.channels), np.float32)
            before, cpu_start = time.perf_counter(), time.thread_time()
            cpu = peak_in = 0.
            self.ready = True
            while not self.stop_event.is_set():
                if self.incoming.pull(block):
                    peak_in = max(peak_in, float(np.abs(block).max()))
                    if self.on_input_audio is not None:
                        self.on_input_audio(block)
                    result = dsp.process(block, self.params)
                    if len(result):
                        self.outgoing.push(result)
                else:
                    time.sleep(.001)
                now = time.perf_counter()
                if now - before < .05:
                    continue
                elapsed = now - before
                thread_now = time.thread_time()
                cpu = .9 * cpu + .1 * 100 * (thread_now - cpu_start) / elapsed
                before, cpu_start = now, thread_now
                info = self.outgoing.info
                fill = 1000 * self.outgoing.fill / self.output.rate
                # Queue depths include R3's measured input/output frame difference.
                pending = 1000 * (self.incoming.fill + dsp.dry.fill) / self.source.rate
                if dsp.converter:
                    pending += 1000 * dsp.converter.delay() / self.output.rate
                playing = bool(info[PLAYING])
                self.stats = Stats(peak_in, float(self.outgoing.memory[PEAK]) if playing else 0., fill,
                                   self.device_ms + pending + fill if playing else 0., cpu,
                                   int(info[STARVED] + info[HOST]),
                                   self.input_losses + self.incoming.dropped + self.outgoing.dropped,
                                   playing)
                peak_in = 0.
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
            self.stop()
