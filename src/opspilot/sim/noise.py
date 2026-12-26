"""Seeded noise so fixtures are identical on every run and machine.

This is a line by line port of the tiny PRNG in the TypeScript OpsPilot
(FNV-1a hash feeding mulberry32). Porting it instead of using `random` means
both simulators return the same numbers, which a test checks against values
exported from the TypeScript code.
"""

from __future__ import annotations

_MASK = 0xFFFFFFFF  # keeps integers in the unsigned 32 bit range, like JavaScript's `>>> 0`


def hash_string(text: str) -> int:
    """FNV-1a hash of a string, as an unsigned 32 bit integer."""
    h = 2166136261
    for char in text:
        h ^= ord(char)
        h = (h * 16777619) & _MASK
    return h


def _mulberry32_first(seed: int) -> float:
    """First output of the mulberry32 generator for a seed, in [0, 1)."""
    a = (seed + 0x6D2B79F5) & _MASK
    t = a
    t = ((t ^ (t >> 15)) * (t | 1)) & _MASK
    t ^= (t + (((t ^ (t >> 7)) * (t | 61)) & _MASK)) & _MASK
    return ((t ^ (t >> 14)) & _MASK) / 4294967296


def noise_at(key: str, index: int) -> float:
    """Noise in [-1, 1] that depends only on the key and the sample index."""
    return _mulberry32_first(hash_string(f"{key}#{index}")) * 2 - 1
