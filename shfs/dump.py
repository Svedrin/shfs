"""dump: print the superblock, the journal header, the used extents and all inodes.

This is the main tool for learning how SHFS works. It only reads, takes no locks, and
shows exactly what is on disk, including a committed journal transaction that has not
been checkpointed yet.
"""

from __future__ import annotations

import argparse
import stat
import sys
from datetime import datetime

from . import bitmap
from .blockdev import BlockDevice
from .common import FsCorrupt
from .layout import (
    EXTENT_SIZE, J_COMMITTED, J_EMPTY, JournalHeader, journal_crc, unpack_descriptor,
)
from .meta import read_bitmap, read_inode, read_superblock, scan_inodes


def fmt_ns(ns: int) -> str:
    if not ns:
        return "-"
    return datetime.fromtimestamp(ns / 1e9).strftime("%Y-%m-%d %H:%M:%S")


def fmt_size(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def ranges(nums: list[int]) -> str:
    """ Format a list of numbers as ranges, so that [1, 2, 3, 7, 9, 10] becomes "1-3, 7, 9-10". """
    spans: list[list[int]] = []
    for n in sorted(nums):
        if spans and spans[-1][1] == n - 1:
            spans[-1][1] = n
        else:
            spans.append([n, n])
    return ", ".join(f"{a}" if a == b else f"{a}-{b}" for a, b in spans) or "-"


def dump_journal(dev: BlockDevice, start: int, out) -> None:
    hdr_buf = dev.read_block(start)
    hdr = JournalHeader.unpack(hdr_buf)
    print("Journal-Header (Block %d)" % start, file=out)
    if hdr is None:
        print("  kein gültiges magic", file=out)
        return
    state = {J_EMPTY: "EMPTY", J_COMMITTED: "COMMITTED"}.get(hdr.state, f"? ({hdr.state})")
    print(f"  seq       {hdr.seq}", file=out)
    print(f"  state     {state}", file=out)
    print(f"  n_blocks  {hdr.n_blocks}", file=out)
    if hdr.state == J_COMMITTED:
        try:
            desc = dev.read_block(start + 1)
            targets = unpack_descriptor(desc, hdr.n_blocks)
            data = [dev.read_block(start + 2 + i) for i in range(hdr.n_blocks)]
            ok = journal_crc(hdr, desc, data) == hdr.crc
        except FsCorrupt as e:
            targets, ok = [], False
            print(f"  Deskriptor kaputt: {e}", file=out)
        print(f"  crc       {'ok' if ok else 'FALSCH'} -> "
              f"{'recover() spielt die Transaktion ein' if ok else 'wird ignoriert'}", file=out)
        print(f"  Ziele     {targets}", file=out)


def dump(path: str, *, inode: int | None = None, show_free: bool = False, out=sys.stdout) -> int:
    with BlockDevice(path, readonly=True) as dev:
        sb = read_superblock(dev)
        if inode is not None:
            ino = read_inode(dev, sb, inode)
            print(f"Inode {inode} (Block {sb.inode_block(inode)})", file=out)
            for k, v in vars(ino).items():
                if k != "extent_map":
                    print(f"  {k:<11} {v}", file=out)
            print(f"  extents     {[(i, e) for i, e in enumerate(ino.extent_map) if e]}",
                  file=out)
            return 0

        print("Superblock (Block 0)", file=out)
        print(f"  magic         SHFS0001, version {sb.version}", file=out)
        print(f"  fs_uuid       {sb.fs_uuid}", file=out)
        print(f"  block_size    {sb.block_size}", file=out)
        print(f"  extent_size   {sb.extent_size} ({sb.extent_size // 2**20} MiB)", file=out)
        print(f"  total_extents {sb.total_extents} ({fmt_size(sb.total_extents * EXTENT_SIZE)})",
              file=out)
        print(f"  journal       Block {sb.journal_start}, {sb.journal_blocks} Blöcke", file=out)
        print(f"  bitmap        Block {sb.bitmap_start}, {sb.bitmap_blocks} Blöcke "
              f"({sb.bitmap_blocks_used} benutzt)", file=out)
        print(f"  inodes        Block {sb.inode_start}, {sb.inode_count} Inodes", file=out)
        print(file=out)

        dump_journal(dev, sb.journal_start, out)
        print(file=out)

        bits = read_bitmap(dev, sb)
        used = list(bitmap.iter_set(bits, 0, sb.total_extents))
        free = sb.total_extents - len(used)
        print("Allocation-Bitmap", file=out)
        print(f"  belegt  {len(used)} von {sb.total_extents} Extents "
              f"(davon 1 Metadaten), frei {free} ({fmt_size(free * EXTENT_SIZE)})", file=out)
        print(f"  belegte Extents: {ranges(used)}", file=out)
        print(file=out)

        errors: list[tuple[int, str]] = []
        inodes = list(scan_inodes(dev, sb, only_used=not show_free, errors=errors))
        n_used = sum(1 for i in inodes if i.used)
        print(f"Inode-Tabelle: {n_used} Dateien von {sb.inode_count} Slots", file=out)
        if inodes:
            print(f"  {'ino':>5} {'gen':>4} {'mode':<10} {'uid:gid':<9} {'size':>12} "
                  f"{'ext':>4}  {'mtime':<19}  name / extents", file=out)
        for i in inodes:
            if not i.used and not i.generation:
                continue
            ext = i.allocated_extents()
            mode = stat.filemode(i.mode) if i.used else "(frei)"
            print(f"  {i.ino:>5} {i.generation:>4} {mode:<10} {f'{i.uid}:{i.gid}':<9} "
                  f"{i.size:>12} {len(ext):>4}  {fmt_ns(i.mtime_ns):<19}  {i.name}", file=out)
            if ext:
                print(f"  {'':>5} {'':>4} {'':<10} {'':<9} {'':>12} {'':>4}  {'':<19}  "
                      f"-> {ranges(ext)}", file=out)
        for ino, msg in errors:
            print(f"  {ino:>5} KAPUTT: {msg}", file=out)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="shfs dump", description=__doc__)
    p.add_argument("device")
    p.add_argument("--inode", type=int, help="nur diesen Inode komplett anzeigen")
    p.add_argument("--all", action="store_true",
                   help="auch freigegebene Slots mit generation > 0 anzeigen")
    args = p.parse_args(argv)
    return dump(args.device, inode=args.inode, show_free=args.all)


if __name__ == "__main__":
    sys.exit(main())
