"""Metadaten frisch von der Disk lesen: Superblock, Bitmap, Inodes.

Gemeinsamer Unterbau von fs.py, fsck.py und dump.py. Liest immer über O_DIRECT, es gibt
hier keinen Cache. Inodes werden bei CRC-Fehlern bis zu dreimal nach je 10 ms neu gelesen:
Ohne Lock kann man einen Block erwischen, den ein anderer Host gerade schreibt.
"""

from __future__ import annotations

import time
from collections.abc import Iterator

from .blockdev import BlockDevice
from .common import FsCorrupt
from .layout import BLOCK_SIZE, Inode, Superblock, peek_inode_used

CRC_RETRIES = 3
CRC_RETRY_DELAY = 0.010
SCAN_CHUNK = 256  # Blöcke pro Read beim Durchsuchen der Inode-Tabelle (1 MiB)


def read_superblock(dev: BlockDevice) -> Superblock:
    return Superblock.unpack(dev.read_block(0))


def read_inode(dev: BlockDevice, sb: Superblock, ino: int) -> Inode:
    block = sb.inode_block(ino)
    for attempt in range(CRC_RETRIES + 1):
        try:
            return Inode.unpack(ino, dev.read_block(block))
        except FsCorrupt:
            if attempt == CRC_RETRIES:
                raise
            time.sleep(CRC_RETRY_DELAY)
    raise AssertionError("unreachable")


def scan_inodes(dev: BlockDevice, sb: Superblock, *, only_used: bool = True,
                errors: list[tuple[int, str]] | None = None) -> Iterator[Inode]:
    """Liest die ganze Inode-Tabelle in großen Stücken.

    Kaputte Inodes werden einzeln nachgelesen; bleiben sie kaputt, landen sie in
    ``errors`` (falls übergeben), sonst fliegt FsCorrupt.
    """
    for start in range(0, sb.inode_count, SCAN_CHUNK):
        count = min(SCAN_CHUNK, sb.inode_count - start)
        chunk = dev.read_blocks(sb.inode_start + start, count)
        for k in range(count):
            ino = start + k
            buf = chunk[k * BLOCK_SIZE:(k + 1) * BLOCK_SIZE]
            if only_used and not peek_inode_used(buf):
                continue
            try:
                try:
                    inode = Inode.unpack(ino, buf)
                except FsCorrupt:
                    inode = read_inode(dev, sb, ino)
            except FsCorrupt as e:
                if errors is None:
                    raise
                errors.append((ino, str(e)))
                continue
            if inode.used or not only_used:
                yield inode


def read_bitmap(dev: BlockDevice, sb: Superblock) -> bytearray:
    """Die Bitmap-Blöcke, die die Extents der LUN abdecken (nicht alle 256)."""
    return bytearray(dev.read_blocks(sb.bitmap_start, sb.bitmap_blocks_used))
