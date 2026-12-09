"""On-Disk-Layout von SHFS: Konstanten, Superblock, Inode, Journal-Header. Keine I/O.

Extent 0 (die ersten 128 MiB) hält die Metadaten, ab Extent 1 kommen Daten.

    Block 0            Superblock
    Block 1-1024       Journal (1 Header, 1 Deskriptor, 1022 Datenblöcke)
    Block 1025-1280    Allocation-Bitmap (1 Bit pro Extent)
    Block 1281-2047    Reserve
    Block 2048-6143    Inode-Tabelle (4096 Inodes à 4 KiB)
    Block 6144-32767   Reserve
    ab Extent 1        Daten

Alle Integer sind Little Endian. Superblock, Inodes und Journal-Header tragen eine
CRC32 (zlib.crc32), berechnet über den Block, während das CRC-Feld 0 ist.
Die Bitmap-Blöcke tragen keine eigene CRC (sonst passten keine 2^23 Bits hinein);
sie werden nur über das Journal verändert, dessen Transaktion eine CRC hat.
"""

from __future__ import annotations

import struct
import uuid
import zlib
from dataclasses import dataclass, field

from .common import FsCorrupt, FsNameTooLong

# --- Geometrie -------------------------------------------------------------

BLOCK_SIZE = 4096
EXTENT_SIZE = 128 * 1024 * 1024
BLOCKS_PER_EXTENT = EXTENT_SIZE // BLOCK_SIZE  # 32768

SB_BLOCK = 0
JOURNAL_START = 1
JOURNAL_BLOCKS = 1024
BITMAP_START = 1025
BITMAP_BLOCKS = 256
INODE_START = 2048
INODE_COUNT = 4096

BITS_PER_BITMAP_BLOCK = BLOCK_SIZE * 8  # 32768 Extents pro Bitmap-Block
MAX_EXTENTS = BITMAP_BLOCKS * BITS_PER_BITMAP_BLOCK  # 8 388 608 = 1 PiB

EXTENT_MAP_ENTRIES = 896
MAX_FILE_SIZE = EXTENT_MAP_ENTRIES * EXTENT_SIZE  # 112 GiB
MAX_NAME_LEN = 255

JOURNAL_MAX_BLOCKS = JOURNAL_BLOCKS - 2  # 1022

FS_VERSION = 1


def crc_block(buf: bytes | bytearray, crc_offset: int) -> int:
    """CRC32 über den Block, mit dem 4-Byte-CRC-Feld als Nullen gerechnet."""
    c = zlib.crc32(buf[:crc_offset])
    c = zlib.crc32(b"\0\0\0\0", c)
    return zlib.crc32(buf[crc_offset + 4 :], c)


def _pad(data: bytes) -> bytes:
    assert len(data) <= BLOCK_SIZE
    return data + bytes(BLOCK_SIZE - len(data))


def is_zero_block(buf: bytes | bytearray) -> bool:
    return buf.count(0) == len(buf)


# --- Superblock ------------------------------------------------------------

SB_MAGIC = b"SHFS0001"
# magic, version, crc32, fs_uuid, block_size, reserved, extent_size, total_extents,
# journal_start, journal_blocks, bitmap_start, bitmap_blocks, inode_start, inode_count
_SB = struct.Struct("<8sII16sIIQQQQQQQQ")
_SB_CRC_OFF = 12


@dataclass
class Superblock:
    fs_uuid: uuid.UUID
    total_extents: int
    version: int = FS_VERSION
    block_size: int = BLOCK_SIZE
    extent_size: int = EXTENT_SIZE
    journal_start: int = JOURNAL_START
    journal_blocks: int = JOURNAL_BLOCKS
    bitmap_start: int = BITMAP_START
    bitmap_blocks: int = BITMAP_BLOCKS
    inode_start: int = INODE_START
    inode_count: int = INODE_COUNT

    def pack(self) -> bytes:
        raw = _SB.pack(
            SB_MAGIC, self.version, 0, self.fs_uuid.bytes, self.block_size, 0,
            self.extent_size, self.total_extents,
            self.journal_start, self.journal_blocks,
            self.bitmap_start, self.bitmap_blocks,
            self.inode_start, self.inode_count,
        )
        buf = bytearray(_pad(raw))
        struct.pack_into("<I", buf, _SB_CRC_OFF, crc_block(buf, _SB_CRC_OFF))
        return bytes(buf)

    @classmethod
    def unpack(cls, buf: bytes) -> Superblock:
        (magic, version, crc, uid, bs, _res, es, total,
         js, jb, bs_, bb, is_, ic) = _SB.unpack_from(buf)
        if magic != SB_MAGIC:
            raise FsCorrupt(f"kein SHFS-Superblock (magic={magic!r})")
        if crc != crc_block(buf, _SB_CRC_OFF):
            raise FsCorrupt("Superblock-CRC stimmt nicht")
        sb = cls(
            fs_uuid=uuid.UUID(bytes=uid), total_extents=total, version=version,
            block_size=bs, extent_size=es, journal_start=js, journal_blocks=jb,
            bitmap_start=bs_, bitmap_blocks=bb, inode_start=is_, inode_count=ic,
        )
        if (version, bs, es) != (FS_VERSION, BLOCK_SIZE, EXTENT_SIZE):
            raise FsCorrupt(f"nicht unterstützte Geometrie: version={version} bs={bs} es={es}")
        return sb

    @property
    def bitmap_blocks_used(self) -> int:
        """Bitmap-Blöcke, die tatsächlich Extents der LUN beschreiben."""
        return -(-self.total_extents // BITS_PER_BITMAP_BLOCK)

    def inode_block(self, ino: int) -> int:
        if not 0 <= ino < self.inode_count:
            raise ValueError(f"Inode {ino} außerhalb der Tabelle")
        return self.inode_start + ino


# --- Inode -----------------------------------------------------------------

INODE_MAGIC = b"INOD"
INODE_USED = 1
# magic, crc32, flags, generation, mode, uid, gid, (pad), size, mtime_ns, ctime_ns, name_len, name
_INO_HDR = struct.Struct("<4sIIIIIIIQQQH256s")
_INO_CRC_OFF = 4
_INO_MAP_OFF = 512
_INO_MAP = struct.Struct(f"<{EXTENT_MAP_ENTRIES}I")
assert _INO_HDR.size <= _INO_MAP_OFF and _INO_MAP_OFF + _INO_MAP.size == BLOCK_SIZE


@dataclass
class Inode:
    ino: int
    flags: int = 0
    generation: int = 0
    mode: int = 0
    uid: int = 0
    gid: int = 0
    size: int = 0
    mtime_ns: int = 0
    ctime_ns: int = 0
    name: str = ""
    extent_map: list[int] = field(default_factory=lambda: [0] * EXTENT_MAP_ENTRIES)

    @property
    def used(self) -> bool:
        return bool(self.flags & INODE_USED)

    def allocated_extents(self) -> list[int]:
        return [e for e in self.extent_map if e]

    def pack(self) -> bytes:
        name = encode_name(self.name)
        buf = bytearray(BLOCK_SIZE)
        _INO_HDR.pack_into(
            buf, 0, INODE_MAGIC, 0, self.flags, self.generation,
            self.mode, self.uid, self.gid, 0,
            self.size, self.mtime_ns, self.ctime_ns, len(name), name,
        )
        _INO_MAP.pack_into(buf, _INO_MAP_OFF, *self.extent_map)
        struct.pack_into("<I", buf, _INO_CRC_OFF, crc_block(buf, _INO_CRC_OFF))
        return bytes(buf)

    @classmethod
    def unpack(cls, ino: int, buf: bytes | bytearray) -> Inode:
        """Ein komplett leerer Block ist ein nie benutzter Slot (generation 0)."""
        if is_zero_block(buf):
            return cls(ino=ino)
        (magic, crc, flags, gen, mode, uid, gid, _pad, size, mtime, ctime,
         name_len, name) = _INO_HDR.unpack_from(buf)
        if magic != INODE_MAGIC:
            raise FsCorrupt(f"Inode {ino}: falsches magic {magic!r}")
        if crc != crc_block(buf, _INO_CRC_OFF):
            raise FsCorrupt(f"Inode {ino}: CRC stimmt nicht")
        if name_len > MAX_NAME_LEN:
            raise FsCorrupt(f"Inode {ino}: name_len {name_len} zu groß")
        return cls(
            ino=ino, flags=flags, generation=gen, mode=mode, uid=uid, gid=gid,
            size=size, mtime_ns=mtime, ctime_ns=ctime,
            name=name[:name_len].decode("utf-8", errors="replace"),
            extent_map=list(_INO_MAP.unpack_from(buf, _INO_MAP_OFF)),
        )


def peek_inode_used(buf: bytes | bytearray) -> bool:
    """Billige Vorprüfung beim Scannen der Tabelle, ohne CRC und Extent-Map."""
    return buf[0:4] == INODE_MAGIC and bool(struct.unpack_from("<I", buf, 8)[0] & INODE_USED)


def encode_name(name: str) -> bytes:
    raw = name.encode("utf-8")
    if len(raw) > MAX_NAME_LEN:
        raise FsNameTooLong(name)
    return raw


# --- Journal ---------------------------------------------------------------

JOURNAL_MAGIC = b"JRNL"
J_EMPTY = 0
J_COMMITTED = 1
# magic, crc32, seq, state, n_blocks
_JH = struct.Struct("<4sIQII")
_JH_CRC_OFF = 4


@dataclass
class JournalHeader:
    seq: int
    state: int = J_EMPTY
    n_blocks: int = 0
    crc: int = 0

    def pack(self) -> bytes:
        return _pad(_JH.pack(JOURNAL_MAGIC, self.crc, self.seq, self.state, self.n_blocks))

    @classmethod
    def unpack(cls, buf: bytes) -> JournalHeader | None:
        """None, wenn kein Journal-Header erkennbar ist."""
        magic, crc, seq, state, n = _JH.unpack_from(buf)
        if magic != JOURNAL_MAGIC:
            return None
        return cls(seq=seq, state=state, n_blocks=n, crc=crc)


def journal_crc(header: JournalHeader, descriptor: bytes, data: list[bytes]) -> int:
    """CRC über Header (mit crc=0), Deskriptor und alle Datenblöcke."""
    c = crc_block(JournalHeader(header.seq, header.state, header.n_blocks).pack(), _JH_CRC_OFF)
    c = zlib.crc32(descriptor, c)
    for d in data:
        c = zlib.crc32(d, c)
    return c


def pack_descriptor(targets: list[int]) -> bytes:
    if len(targets) > JOURNAL_MAX_BLOCKS:
        raise ValueError("zu viele Blöcke für eine Transaktion")
    return _pad(struct.pack(f"<{len(targets)}Q", *targets))


def unpack_descriptor(buf: bytes, n: int) -> list[int]:
    if n > JOURNAL_MAX_BLOCKS:
        raise FsCorrupt(f"Journal-Deskriptor mit {n} Blöcken")
    return list(struct.unpack_from(f"<{n}Q", buf))


# --- Adressrechnung ----------------------------------------------------------


def extent_offset(ext: int) -> int:
    return ext * EXTENT_SIZE


def bitmap_location(ext: int) -> tuple[int, int]:
    """(Index des Bitmap-Blocks relativ zum Bitmap-Start, Bit-Index innerhalb des Blocks)."""
    return divmod(ext, BITS_PER_BITMAP_BLOCK)
