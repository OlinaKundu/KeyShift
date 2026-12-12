"""Musical key representation, transposition, target-key math, and naming."""

from dataclasses import dataclass
from typing import Literal

Mode = Literal["major", "minor"]

SHARP_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
FLAT_NAMES = ("C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B")


@dataclass(frozen=True)
class Key:
    pitch_class: int
    mode: Mode

    def __post_init__(self) -> None:
        if self.mode not in ("major", "minor"):
            raise ValueError(f"Unsupported mode: {self.mode}")
        object.__setattr__(self, "pitch_class", self.pitch_class % 12)


def note_name(pitch_class: int, prefer_flats: bool = False) -> str:
    """Return note name for a pitch class (0=C .. 11=B) using sharps or flats."""
    names = FLAT_NAMES if prefer_flats else SHARP_NAMES
    return names[pitch_class % 12]


def format_key(key: Key, prefer_flats: bool = False) -> str:
    """Format a Key like 'C major' or 'Db minor'."""
    return f"{note_name(key.pitch_class, prefer_flats)} {key.mode}"


def relative_key(key: Key) -> Key:
    """Return the relative minor for a major key, or relative major for a minor key."""
    offset = 9 if key.mode == "major" else 3
    other_mode: Mode = "minor" if key.mode == "major" else "major"
    return Key((key.pitch_class + offset) % 12, other_mode)


def flip_mode(key: Key) -> Key:
    """Flip between parallel major and minor on the same tonic."""
    other_mode: Mode = "minor" if key.mode == "major" else "major"
    return Key(key.pitch_class, other_mode)


def shift_key(key: Key, semitones: int | float) -> Key:
    """Shift a key by N semitones while preserving its mode."""
    return Key((key.pitch_class + round(semitones)) % 12, key.mode)


def semitones_for_target(original: Key, target: Key | int) -> int:
    """Return the smallest |shift| in -12..+12 from original to target, tie-breaking toward 0."""
    target_pc = target.pitch_class if isinstance(target, Key) else int(target) % 12
    delta = (target_pc - original.pitch_class) % 12
    if delta == 0:
        return 0
    return delta - 12 if delta > 6 else delta


def all_keys(mode: Mode | None = None) -> list[Key]:
    """Return all 24 keys (or 12 keys for a specific mode) in chromatic order."""
    if mode is not None:
        return [Key(pc, mode) for pc in range(12)]
    return [Key(pc, m) for m in ("major", "minor") for pc in range(12)]
