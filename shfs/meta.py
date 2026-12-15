"""Read metadata from disk: the superblock, the bitmap and the inodes.

fs.py, fsck.py and dump.py all use these functions. They always read through O_DIRECT,
and there is no cache here, because another host may change any of these blocks at any
time.

readdir and getattr read inodes without holding a lock. They may read a block while
another host is writing it, and get half of the old and half of the new contents. Such
a block fails its CRC check. In that case we read it again, up to three times with
10 ms in between, which gives the other host time to finish its write.
"""

from __future__ import annotations

import time
from collections.abc import Iterator

from .blockdev import BlockDevice
from .common import FsCorrupt
from .layout import BLOCK_SIZE, Inode, Superblock, peek_inode_used

CRC_RETRIES = 3
CRC_RETRY_DELAY = 0.010
# Blocks per read when scanning the inode table. 256 blocks are 1 MiB, so a scan of the
# 16 MiB table takes 16 reads instead of 4096.
SCAN_CHUNK = 256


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
    """ Read the whole inode table and yield the inodes in it.

        If an inode fails its CRC check, we read it again on its own, with the retries
        described above. If it still fails, we append it to `errors` if the caller
        passed a list, which is what fsck does to report all damaged inodes at once.
        Without a list, we raise FsCorrupt.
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
    """ Read the bitmap blocks that cover the extents of this LUN, not all 256 of them. """
    return bytearray(dev.read_blocks(sb.bitmap_start, sb.bitmap_blocks_used))
