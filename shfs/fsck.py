"""fsck: prüft die Konsistenz eines SHFS, offline oder online unter dem Meta-Lock.

Prüft:
  * Superblock lesbar, Journal-Header gültig (eine committete Transaktion wird gemeldet)
  * Bit 0 und alle Bits jenseits von total_extents sind gesetzt
  * jeder Extent aus einer extent_map ist gültig und in der Bitmap gesetzt
  * jeder gesetzte Bitmap-Eintrag gehört genau einer Datei (keine Doppelbelegung)
  * keine doppelten Namen, keine kaputten CRCs

--repair spielt das Journal ein, gibt verwaiste Extents frei und markiert benutzte,
aber freie Extents als belegt (immer über das Journal).
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, field

from . import bitmap
from .blockdev import BlockDevice
from .common import FsCorrupt
from .journal import Journal
from .layout import (
    BLOCK_SIZE, EXTENT_SIZE, J_COMMITTED, MAX_FILE_SIZE, JournalHeader, Superblock,
    bitmap_location,
)
from .meta import read_bitmap, read_superblock, scan_inodes


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    orphans: list[int] = field(default_factory=list)  # belegt, aber keiner Datei zugeordnet
    missing: list[int] = field(default_factory=list)  # benutzt, aber in der Bitmap frei
    files: int = 0
    used_extents: int = 0
    journal_pending: bool = False
    repaired: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.errors


def check(dev: BlockDevice, sb: Superblock) -> Report:
    r = Report()

    hdr = JournalHeader.unpack(dev.read_block(sb.journal_start))
    if hdr is None:
        r.errors.append("Journal-Header: kein gültiges magic")
    elif hdr.state == J_COMMITTED:
        # Ob die CRC stimmt, entscheidet recover(); für fsck zählt nur: es liegt etwas an.
        r.journal_pending = True
        r.errors.append(f"Journal: Transaktion seq={hdr.seq} ist committet, aber nicht "
                        "eingespielt (recover() fehlt)")

    bits = read_bitmap(dev, sb)
    if not bitmap.test(bits, 0):
        r.errors.append("Bitmap: Bit 0 (Metadaten-Extent) ist nicht gesetzt")
    beyond = [i for i in range(sb.total_extents, len(bits) * 8) if not bitmap.test(bits, i)]
    if beyond:
        r.errors.append(f"Bitmap: {len(beyond)} Bits jenseits von total_extents sind frei")

    crc_errors: list[tuple[int, str]] = []
    owners: dict[int, list[tuple[int, int]]] = defaultdict(list)  # ext -> [(ino, idx)]
    names: dict[str, list[int]] = defaultdict(list)
    for inode in scan_inodes(dev, sb, errors=crc_errors):
        r.files += 1
        names[inode.name].append(inode.ino)
        if inode.size > MAX_FILE_SIZE:
            r.errors.append(f"ino {inode.ino} {inode.name!r}: size {inode.size} > Maximum")
        for idx, ext in enumerate(inode.extent_map):
            if not ext:
                continue
            if ext >= sb.total_extents:
                r.errors.append(f"ino {inode.ino} {inode.name!r}: extent_map[{idx}]={ext} "
                                f">= total_extents {sb.total_extents}")
                continue
            owners[ext].append((inode.ino, idx))
        last = -(-inode.size // EXTENT_SIZE)
        beyond_size = [i for i, e in enumerate(inode.extent_map) if e and i >= last]
        if beyond_size:
            r.warnings.append(f"ino {inode.ino} {inode.name!r}: Extents hinter size "
                              f"(Index {beyond_size}), z. B. nach Absturz des Writers")
    for ino, msg in crc_errors:
        r.errors.append(f"ino {ino}: {msg}")

    for name, inos in names.items():
        if len(inos) > 1:
            r.errors.append(f"Name {name!r} doppelt: Inodes {inos}")

    for ext, who in sorted(owners.items()):
        if ext == 0:
            continue
        if len(who) > 1:
            r.errors.append(f"extent {ext} mehrfach benutzt: {who}")
        if not bitmap.test(bits, ext):
            r.missing.append(ext)
            r.errors.append(f"extent {ext} (ino {who[0][0]}) ist benutzt, aber in der Bitmap frei")

    used = list(bitmap.iter_set(bits, 1, sb.total_extents))
    r.used_extents = len(used)
    for ext in used:
        if ext not in owners:
            r.orphans.append(ext)
    if r.orphans:
        r.errors.append(f"{len(r.orphans)} verwaiste Extents (belegt, keiner Datei zugeordnet): "
                        f"{r.orphans}")
    return r


def repair(dev: BlockDevice, sb: Superblock, journal: Journal) -> list[str]:
    """Behebt, was sich sicher beheben lässt. Aufrufer hält das Meta-Lock (oder ist offline)."""
    done: list[str] = []
    if journal.recover():
        done.append("Journal eingespielt")
    r = check(dev, sb)
    if r.orphans or r.missing:
        bits = read_bitmap(dev, sb)
        for e in r.orphans:
            bitmap.clear(bits, e)
        for e in r.missing:
            bitmap.set(bits, e)
        with journal.transaction() as tx:
            for idx in sorted({bitmap_location(e)[0] for e in r.orphans + r.missing}):
                tx.write(sb.bitmap_start + idx, bytes(bits[idx * BLOCK_SIZE:(idx + 1) * BLOCK_SIZE]))
        if r.orphans:
            done.append(f"verwaiste Extents freigegeben: {r.orphans}")
        if r.missing:
            done.append(f"benutzte Extents als belegt markiert: {r.missing}")
    return done


def fsck(path: str, *, do_repair: bool = False, etcd: str | None = None,
         host_id: str = "fsck") -> Report:
    with BlockDevice(path, readonly=not do_repair) as dev:
        sb = read_superblock(dev)
        coord = None
        if etcd:
            from .coord import EtcdCoordinator
            coord = EtcdCoordinator(etcd, str(sb.fs_uuid), host_id)
            coord.start()
        try:
            journal = Journal(dev, sb, host_id, check=coord.check if coord else None)
            with coord.meta_lock() if coord else nullcontext():
                repaired = repair(dev, sb, journal) if do_repair else []
                report = check(dev, sb)
                report.repaired = repaired
        finally:
            if coord:
                coord.stop()
    return report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="shfs fsck", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("device")
    p.add_argument("--repair", action="store_true", help="Fehler beheben, soweit möglich")
    p.add_argument("--etcd", help="online prüfen: Meta-Lock über diesen etcd holen")
    p.add_argument("--host-id", default="fsck")
    args = p.parse_args(argv)

    try:
        r = fsck(args.device, do_repair=args.repair, etcd=args.etcd, host_id=args.host_id)
    except FsCorrupt as e:
        print(f"FEHLER: {e}")
        return 2
    for line in r.repaired:
        print(f"repariert: {line}")
    for w in r.warnings:
        print(f"Warnung: {w}")
    for e in r.errors:
        print(f"FEHLER: {e}")
    print(f"{r.files} Dateien, {r.used_extents} Daten-Extents belegt, "
          f"{'sauber' if r.clean else f'{len(r.errors)} Fehler'}")
    return 0 if r.clean else 1


if __name__ == "__main__":
    sys.exit(main())
