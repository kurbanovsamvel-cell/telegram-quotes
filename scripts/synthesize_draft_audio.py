#!/usr/bin/env python3
"""Explicit local synthesis of five original 6-second draft instrumental tracks.

No samples/third-party recordings, network, automatic scheduling, or approvals.
The output directory must already exist and the five files must not exist.
"""
from __future__ import annotations

import argparse
import math
import os
from pathlib import Path
import struct
import wave

SR = 24_000
DURATION = 6
# Simple original patterns, intentionally not based on existing compositions.
PATTERNS = (
    (48, 55, 60, 64, 67, 64, 62, 55),
    (45, 52, 57, 60, 64, 62, 60, 52),
    (50, 57, 62, 65, 69, 67, 65, 57),
    (43, 50, 55, 59, 62, 64, 59, 50),
    (48, 55, 62, 65, 67, 65, 60, 55),
)


def pcm(pattern: tuple[int, ...]) -> bytes:
    samples = [0.0] * (SR * DURATION)
    for n, midi in enumerate(pattern):
        start = int((.12 + n * .63) * SR)
        frequency = 440 * 2 ** ((midi - 69) / 12)
        for k in range(min(int(2.0 * SR), len(samples) - start)):
            t = k / SR
            envelope = min(1, t / .045) * math.exp(-t * 2.7) * min(1, (2-t) / .10)
            samples[start+k] += .058 * envelope * (
                math.sin(2 * math.pi * frequency * t)
                + .18 * math.sin(4 * math.pi * frequency * t)
                + .065 * math.sin(6 * math.pi * frequency * t))
    frequency = 440 * 2 ** ((pattern[0] - 69) / 12)
    for n in range(len(samples)):
        t = n / SR
        samples[n] += .022 * math.sin(2 * math.pi * frequency * t) * min(1, t / .45, (DURATION-t) / .75)
    return b"".join(struct.pack("<h", int(max(-1, min(1, v * min(1, (DURATION-n/SR)/.65))) * 32767))
                    for n, v in enumerate(samples))


def synthesize(directory: Path) -> list[Path]:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("explicit existing non-symlink output directory required")
    root = directory.resolve(strict=True)
    names = [root / f"original-ambient-{i}.wav" for i in range(1, 6)]
    if any(p.exists() or p.is_symlink() for p in names):
        raise FileExistsError("draft output already exists; no overwrite")
    for p, pattern in zip(names, PATTERNS):
        data = pcm(pattern)
        # Exclusive regular file creation; do not overwrite existing outputs.
        fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream, wave.open(stream, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes(data)
    return names


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    synthesize(args.output_dir)
    print("Five original instrumental draft tracks created. Human review still required.")


if __name__ == "__main__":
    main()
