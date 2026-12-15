"""The allocation bitmap, as operations on a bytearray.

Bit i lives in byte i // 8, at bit position i % 8, starting from the least significant
bit. A set bit means that the extent is in use. This module does no I/O. fs.py reads
and writes the bitmap blocks.
"""

from __future__ import annotations

from collections.abc import Iterator


def test(bits: bytes | bytearray, i: int) -> bool:
    return bool(bits[i >> 3] & (1 << (i & 7)))


def set(bits: bytearray, i: int) -> None:  # noqa: A001 - the spec calls it set()
    bits[i >> 3] |= 1 << (i & 7)


def clear(bits: bytearray, i: int) -> None:
    bits[i >> 3] &= ~(1 << (i & 7)) & 0xFF


def find_free(bits: bytes | bytearray, start: int = 0, end: int | None = None) -> int | None:
    """ Return the first clear bit from `start` up to but not including `end`, or None.

        A byte of 0xFF has no clear bit, so we skip it without testing its 8 bits one
        at a time. On a mostly full LUN, that is the difference between testing every
        bit and testing every byte.
    """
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
