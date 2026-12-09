from __future__ import annotations

import io
import uuid

import pytest

from shfs import bitmap
from shfs.blockdev import BlockDevice
from shfs.common import FsCorrupt, FsNameTooLong
from shfs.dump import dump
from shfs.layout import (
    BLOCK_SIZE, EXTENT_MAP_ENTRIES, J_COMMITTED, Inode, JournalHeader, Superblock,
    pack_descriptor, unpack_descriptor,
)
from shfs.meta import read_bitmap, read_superblock, scan_inodes


def test_superblock_roundtrip():
    sb = Superblock(fs_uuid=uuid.uuid4(), total_extents=800)
    buf = sb.pack()
    assert len(buf) == BLOCK_SIZE
    assert Superblock.unpack(buf) == sb


def test_superblock_crc_detects_corruption():
    buf = bytearray(Superblock(fs_uuid=uuid.uuid4(), total_extents=8).pack())
    buf[40] ^= 1
    with pytest.raises(FsCorrupt):
        Superblock.unpack(bytes(buf))


def test_inode_roundtrip_and_offsets():
    ino = Inode(ino=7, flags=1, generation=3, mode=0o100644, uid=1000, gid=100,
                size=12345, mtime_ns=1, ctime_ns=2, name="vm01.raw")
    ino.extent_map[0] = 5
    ino.extent_map[EXTENT_MAP_ENTRIES - 1] = 9
    buf = ino.pack()
    assert len(buf) == BLOCK_SIZE
    assert buf[0:4] == b"INOD"
    assert int.from_bytes(buf[32:40], "little") == 12345
    assert int.from_bytes(buf[56:58], "little") == len("vm01.raw")
    assert buf[58:66] == b"vm01.raw"
    assert int.from_bytes(buf[512:516], "little") == 5
    assert Inode.unpack(7, buf) == ino


def test_inode_zero_block_is_free_slot():
    ino = Inode.unpack(3, bytes(BLOCK_SIZE))
    assert not ino.used and ino.generation == 0


def test_inode_crc_and_name_len():
    buf = bytearray(Inode(ino=1, flags=1, name="a").pack())
    buf[100] ^= 0xFF
    with pytest.raises(FsCorrupt):
        Inode.unpack(1, bytes(buf))
    with pytest.raises(FsNameTooLong):
        Inode(ino=1, name="x" * 256).pack()


def test_journal_header_and_descriptor():
    h = JournalHeader(seq=42, state=J_COMMITTED, n_blocks=2, crc=99)
    assert JournalHeader.unpack(h.pack()) == h
    assert JournalHeader.unpack(bytes(BLOCK_SIZE)) is None
    assert unpack_descriptor(pack_descriptor([5, 2048]), 2) == [5, 2048]


def test_bitmap_ops():
    bits = bytearray(4)
    assert bitmap.find_free(bits) == 0
    bits[0] = 0xFF
    bitmap.set(bits, 9)
    assert bitmap.find_free(bits) == 8
    bitmap.set(bits, 8)
    assert bitmap.find_free(bits) == 10
    assert bitmap.find_free(bits, end=10) is None
    bitmap.clear(bits, 3)
    assert bitmap.find_free(bits) == 3
    assert list(bitmap.iter_set(bits)) == [0, 1, 2, 4, 5, 6, 7, 8, 9]
    assert bitmap.count_set(bits) == 9


def test_mkfs_layout(image):
    with BlockDevice(image) as dev:
        sb = read_superblock(dev)
        assert sb.total_extents == 80
        bits = read_bitmap(dev, sb)
        assert bitmap.test(bits, 0)
        assert list(bitmap.iter_set(bits, 0, 80)) == [0]
        # Bits jenseits von total_extents sind gesetzt, damit sie nie vergeben werden.
        assert all(bitmap.test(bits, i) for i in range(80, len(bits) * 8))
        assert list(scan_inodes(dev, sb)) == []
        hdr = JournalHeader.unpack(dev.read_block(sb.journal_start))
        assert hdr is not None and hdr.state == 0


def test_dump_after_mkfs(image):
    out = io.StringIO()
    dump(image, out=out)
    text = out.getvalue()
    assert "total_extents 80" in text
    assert "state     EMPTY" in text
    assert "belegte Extents: 0" in text
    assert "Inode-Tabelle: 0 Dateien von 4096 Slots" in text
