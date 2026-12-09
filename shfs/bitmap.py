"""Allocation-Bitmap als bytearray: Bit i steht in Byte i // 8, Bitposition i % 8 (LSB zuerst).

Bit = 1 heißt: Extent belegt. Keine I/O, die Blöcke liest und schreibt fs.py.
"""

from __future__ import annotations

from collections.abc import Iterator


def test(bits: bytes | bytearray, i: int) -> bool:
    return bool(bits[i >> 3] & (1 << (i & 7)))


def set(bits: bytearray, i: int) -> None:  # noqa: A001 - so heißt es in der Spec
    bits[i >> 3] |= 1 << (i & 7)


def clear(bits: bytearray, i: int) -> None:
    bits[i >> 3] &= ~(1 << (i & 7)) & 0xFF


def find_free(bits: bytes | bytearray, start: int = 0, end: int | None = None) -> int | None:
    """Erstes freies Bit in [start, end), sonst None. Volle Bytes werden übersprungen."""
    if end is None:
        end = len(bits) * 8
    i = start
    while i < end:
        if i & 7 == 0 and bits[i >> 3] == 0xFF:
            i += 8
            continue
        if not test(bits, i):
            return i
        i += 1
    return None


def iter_set(bits: bytes | bytearray, start: int = 0, end: int | None = None) -> Iterator[int]:
    if end is None:
        end = len(bits) * 8
    i = start
    while i < end:
        if i & 7 == 0 and bits[i >> 3] == 0:
            i += 8
            continue
        if test(bits, i):
            yield i
        i += 1


def count_set(bits: bytes | bytearray, start: int = 0, end: int | None = None) -> int:
    return sum(1 for _ in iter_set(bits, start, end))
