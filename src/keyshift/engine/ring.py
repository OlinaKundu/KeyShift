"""Single-producer/single-consumer frame queues for 64-bit Windows."""

import numpy as np
from numba import cfunc, types
from numba.extending import intrinsic

# Aligned int64 cursors have one writer each on x86-64. Publish after copying.
READ, WRITE, CAPACITY, CHANNELS, TARGET, PLAYING, STARVED, HOST, CALLS = range(9)
HEADER = 16  # int64 words, followed by interleaved float32 samples
PEAK = HEADER * 2 - 1  # float32 meter slot in the unused end of the header


class Ring:
    """Bounded SPSC ring. A failed push leaves unread samples untouched."""

    def __init__(self, capacity: int, channels: int, target: int = 1):
        if not 1 <= target <= capacity or channels < 1:
            raise ValueError("Invalid queue dimensions")
        self.memory = np.zeros(HEADER * 2 + capacity * channels, np.float32)
        self.info = self.memory[:HEADER * 2].view(np.int64)
        self.info[CAPACITY:TARGET+1] = capacity, channels, target
        self.data = self.memory[HEADER * 2:].reshape(capacity, channels)
        self.capacity = capacity
        self.dropped = 0

    @property
    def fill(self) -> int:
        return int(self.info[WRITE]) - int(self.info[READ])

    def push(self, block: np.ndarray) -> bool:
        n = len(block)
        if n > self.capacity - self.fill:
            self.dropped += 1
            return False
        pos = int(self.info[WRITE]) % self.capacity
        first = min(n, self.capacity - pos)
        self.data[pos:pos+first] = block[:first]
        self.data[:n-first] = block[first:]
        self.info[WRITE] += n
        return True

    def pull(self, dest: np.ndarray) -> bool:
        n = len(dest)
        if self.fill < n:
            return False
        pos = int(self.info[READ]) % self.capacity
        first = min(n, self.capacity - pos)
        dest[:first] = self.data[pos:pos+first]
        dest[first:] = self.data[:n-first]
        self.info[READ] += n
        return True


# A pointer cast keeps all array wrappers and memory management out of render.
@intrinsic
def sample_pointer(typing_context, address):
    result = types.CPointer(types.float32)

    def codegen(context, builder, sig, args):
        return builder.bitcast(args[0], context.get_value_type(result))

    return result(address), codegen


# Windows PortAudio uses 32-bit unsigned long even on Win64.
ptr = types.voidptr
signature = types.int32(ptr, types.CPointer(types.float32), types.uint32,
                        ptr, types.uint32, types.CPointer(types.int64))


# Compile once at import. A disk cache would embed the checkout-dependent
# module name (src.keyshift in pytest versus keyshift in the desktop app).
@cfunc(signature, cache=False, error_model="numpy", _nrt=False)
def render(_input, output, frames, _times, flags, state):
    cap = state[CAPACITY]
    channels = state[CHANNELS]
    samples = sample_pointer(state)
    start = state[READ]
    ready = state[WRITE] - start
    if flags & 4:  # paOutputUnderflow
        state[HOST] += 1
    if not state[PLAYING] and ready >= state[TARGET]:
        state[PLAYING] = 1
    if state[PLAYING] and ready < frames:
        state[STARVED] += 1
        state[PLAYING] = 0
    peak = 0.0
    if state[PLAYING]:
        pos = start % cap
        for i in range(frames):
            for ch in range(channels):
                sample = samples[HEADER * 2 + pos * channels + ch]
                output[i * channels + ch] = sample
                peak = max(peak, abs(sample))
            pos += 1
            if pos == cap:
                pos = 0
        state[READ] = start + frames
    else:
        for i in range(frames * channels):
            output[i] = 0.0
    samples[PEAK] = max(peak, samples[PEAK] * 0.88)
    state[CALLS] += 1
    return 0
