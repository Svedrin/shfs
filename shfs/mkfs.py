"""mkfs: legt ein leeres SHFS an. Schreibt Superblock, Journal-Header, Bitmap und Inode-Tabelle."""

from __future__ import annotations

import argparse
import os
import sys
import uuid

from . import bitmap
from .blockdev import BlockDevice
from .layout import (
    BITMAP_BLOCKS, BITS_PER_BITMAP_BLOCK, BLOCK_SIZE, EXTENT_SIZE, INODE_COUNT, INODE_START,
    JOURNAL_START, MAX_EXTENTS, JournalHeader, Superblock,
)


def parse_size(text: str) -> int:
    units = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}
    text = text.strip().upper().removesuffix("IB").removesuffix("B")
    if text and text[-1] in units:
        return int(float(text[:-1]) * units[text[-1]])
    return int(text)


def build_bitmap(total_extents: int) -> bytes:
    """Bit 0 (Metadaten-Extent) und alle Bits jenseits von total_extents sind gesetzt."""
    bits = bytearray(BITMAP_BLOCKS * BLOCK_SIZE)
    bitmap.set(bits, 0)
    first_full_byte = -(-total_extents // 8)
    for i in range(total_extents, first_full_byte * 8):
        bitmap.set(bits, i)
    bits[first_full_byte:] = b"\xff" * (len(bits) - first_full_byte)
    return bytes(bits)


def mkfs(path: str, *, fs_uuid: uuid.UUID | None = None) -> Superblock:
    with BlockDevice(path) as dev:
        total = dev.size // EXTENT_SIZE
        if total < 2:
            raise SystemExit(f"{path}: zu klein, mindestens 2 Extents ({2 * EXTENT_SIZE} Byte)")
        if total > MAX_EXTENTS:
            raise SystemExit(f"{path}: zu groß, höchstens {MAX_EXTENTS} Extents")
        sb = Superblock(fs_uuid=fs_uuid or uuid.uuid4(), total_extents=total)

        dev.write_block(JOURNAL_START, JournalHeader(seq=1).pack())
        dev.write_blocks(sb.bitmap_start, build_bitmap(total))
        # Inode-Tabelle nullen: ein leerer Block ist ein nie benutzter Slot.
        chunk = 256
        for start in range(0, INODE_COUNT, chunk):
            dev.write_blocks(INODE_START + start, bytes(chunk * BLOCK_SIZE))
        dev.sync_meta()
        # Superblock zuletzt: erst wenn er gültig ist, ist das Dateisystem mountbar.
        dev.write_block(0, sb.pack())
        dev.sync_meta()
    return sb


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="shfs mkfs", description=__doc__)
    p.add_argument("device", help="Blockdevice oder Image-Datei")
    p.add_argument("--size", help="Image-Datei (sparse) mit dieser Größe anlegen, z. B. 10G")
    p.add_argument("--uuid", type=uuid.UUID, help="feste fs_uuid statt einer zufälligen")
    args = p.parse_args(argv)

    if not args.size and not os.path.exists(args.device):
        p.error(f"{args.device} existiert nicht. Für eine neue Image-Datei die Größe "
                f"angeben, z. B.: shfs mkfs {args.device} --size 10G")
    if args.size:
        size = parse_size(args.size)
        with open(args.device, "ab") as f:
            os.ftruncate(f.fileno(), size)
    sb = mkfs(args.device, fs_uuid=args.uuid)
    data = (sb.total_extents - 1) * EXTENT_SIZE
    print(f"SHFS angelegt auf {args.device}")
    print(f"  fs_uuid       {sb.fs_uuid}")
    print(f"  total_extents {sb.total_extents} ({data / 2**30:.1f} GiB nutzbar, "
          f"{BITS_PER_BITMAP_BLOCK} Extents pro Bitmap-Block)")
    print(f"  inodes        {sb.inode_count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
