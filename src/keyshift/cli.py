"""Local capture, offline pitch shifting and A/B comparison for Windows."""

import argparse
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import sounddevice as sd
import soundfile as sf

if not __package__:  # Allow direct execution from a source checkout.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from keyshift.audio import devices, play_pair, record
from keyshift.dsp.pitch_shifter import BLOCK, shift_blocks

log = logging.getLogger(__name__)


@contextmanager
def new_wav(path: Path) -> Iterator[Path]:
    """Publish complete WAVs only. Windows rename refuses an existing target."""
    if path.suffix.lower() != ".wav":
        raise ValueError("Choose a .wav output path.")
    if path.exists():
        raise FileExistsError(f"{path} already exists. Move it or choose another clip name.")
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as folder:
        temp = Path(folder) / "audio.wav"
        yield temp
        temp.rename(path)
    log.info("Saved %s", path)


def shift_file(source: Path, target: Path, semitones: float, formant: bool) -> None:
    """Stream a WAV through both offline passes without loading the track into RAM."""
    with sf.SoundFile(source) as wav:
        def read() -> Iterator[np.ndarray]:
            wav.seek(0)
            yield from wav.blocks(blocksize=BLOCK, dtype="float32", always_2d=True)

        blocks = shift_blocks(read, wav.samplerate, wav.channels, wav.frames, semitones, formant)
        peak = 0.0
        with sf.SoundFile(target, "x", wav.samplerate, wav.channels, subtype="FLOAT",
                          format="WAV") as out:
            for block in blocks:
                out.write(block)
                peak = max(peak, float(np.max(np.abs(block))))
        if peak >= 1:
            log.warning("Peak %.3f may clip on playback. Float WAV retains the samples.", peak)


def export(source: Path, semitones: float, formant: bool) -> None:
    """Keep each shift and formant setting in a distinct file."""
    mode = "on" if formant else "off"
    name = f"{source.stem}_{semitones:+g}st_r3_formant-{mode}.wav"
    with new_wav(Path("processed") / name) as target:
        shift_file(source, target, semitones, formant)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("devices", help="List playback and WASAPI loopback devices")
    capture = commands.add_parser("record", help="Record the default Windows output")
    capture.add_argument("--seconds", type=float, required=True)
    capture.add_argument("--out", type=Path, required=True)
    for name, help_text in (("shift", "Save an R3 pitch shift"),
                            ("compare", "Play original then formant-preserved shift"),
                            ("batch", "Save six pitch and formant variations")):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--in", dest="source", type=Path, required=True)
        if name != "batch":
            sub.add_argument("--semitones", type=float, required=True, help="-4 to +4")
        if name == "shift":
            sub.add_argument("--formant", choices=("on", "off"), default="on")
            sub.add_argument("--engine", choices=("r3",), default="r3")
    return parser.parse_args()


def main() -> int:
    """Dispatch one CLI operation and report actionable failures."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    args = parse_args()
    try:
        if args.command == "devices":
            devices()
        elif args.command == "record":
            with new_wav(args.out) as target:
                record(target, args.seconds)
        elif args.command == "shift":
            export(args.source, args.semitones, args.formant == "on")
        elif args.command == "compare":
            with TemporaryDirectory() as folder:
                target = Path(folder) / "comparison.wav"
                shift_file(args.source, target, args.semitones, True)
                play_pair(args.source, target)
        elif args.command == "batch":
            for shift in (-2, 2, 4):
                for formant in (True, False):
                    export(args.source, shift, formant)
    except (OSError, RuntimeError, ValueError, LookupError, sd.PortAudioError) as exc:
        log.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
