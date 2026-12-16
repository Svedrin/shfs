"""fsck: check the consistency of an SHFS, offline or online under the meta lock.

The bitmap and the extent maps of the inodes describe the same thing twice: which
extents are in use. fsck compares the two and reports every place where they disagree.

Checks:
  * The superblock is readable, and the journal holds no committed transaction that
    has not been checkpointed yet.
  * Bit 0 and all bits beyond total_extents are set, so they are never allocated.
  * Every extent in an extent map exists on the LUN and is marked as used in the bitmap.
  * Every extent marked as used in the bitmap belongs to exactly one file.
  * No two files have the same name, and every inode passes its CRC check.
  * The parent directory of every name exists and is a directory, and directories
    own no extents.

--repair fixes the subset of these problems that has an unambiguous fix. See repair().
"""

from __future__ import annotations

import argparse
import stat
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
    # Extents that the bitmap marks as used, but that no file references.
    orphans: list[int] = field(default_factory=list)
    # Extents that a file references, but that the bitmap marks as free.
    missing: list[int] = field(default_factory=list)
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
        # We don't verify the CRC here. recover() decides whether the transaction gets
        # replayed or ignored. For fsck it is enough to know that the journal is not
        # empty, because until recover() has run, the metadata area may be missing the
        # blocks of that transaction, and the checks below would report bogus errors.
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
    # Maps each extent to the list of (inode number, extent map index) pairs that
    # reference it. More than one entry means two files share an extent.
    owners: dict[int, list[tuple[int, int]]] = defaultdict(list)
    names: dict[str, list[int]] = defaultdict(list)
    dirs: set[str] = set()
    inodes = list(scan_inodes(dev, sb, errors=crc_errors))
    for inode in inodes:
        if stat.S_ISDIR(inode.mode):
            dirs.add(inode.name)
            if inode.size or any(inode.extent_map):
                r.errors.append(f"ino {inode.ino} {inode.name!r}: Verzeichnis mit "
                                "Größe oder Extents")
    for inode in inodes:
        # A name below a missing directory stays readable, but no listing shows it, and
        # rmdir of the parent never sees it. A crash cannot cause this, because every
        # create, mkdir and rmdir checks the parent in the same meta lock section.
        parent = inode.name.rpartition("/")[0]
        if parent and parent not in dirs:
            r.errors.append(f"ino {inode.ino} {inode.name!r}: Verzeichnis {parent!r} fehlt")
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
        # Extents past the end of the file are only a warning. A writer keeps the file
        # size in RAM and only writes it to disk on fsync, release and allocation.
        # When a write allocates an extent, the inode that gets committed holds the new
        # extent but the size from before that write. If the writer crashes before its
        # next fsync, the extent stays behind the stored size. The data in it is valid
        # and becomes visible again when the file grows.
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
    """ Fix the problems that have exactly one correct fix, and return what was done.

        The caller must either hold the meta lock, or make sure that no host has the
        file system mounted.

        1. Replay a committed journal transaction. This is what any host does after
           acquiring the meta lock, and the checks below would report errors for blocks
           that are only waiting in the journal.
        2. Free orphaned extents. No file references them, so no data is lost by
           freeing them. They cannot belong to an allocation in progress either,
           because allocations happen under the meta lock in a single transaction that
           sets the bitmap bit and the extent map entry together.
        3. Mark missing extents as used. A file references them, so they hold that
           file's data. If we left them free, the next allocation would hand them to a
           second file, and both files would overwrite each other's data.

        Some problems are left alone because fixing them means deciding which file
        loses data: an extent that two files reference, two files with the same name,
        and inodes with a broken CRC. fsck reports these, and a human has to decide.
    """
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
         pve_root: str | None = None, host_id: str = "fsck") -> Report:
    with BlockDevice(path, readonly=not do_repair) as dev:
        sb = read_superblock(dev)
        coord = None
        if etcd:
            from .coord import EtcdCoordinator
            coord = EtcdCoordinator(etcd, str(sb.fs_uuid), host_id)
            coord.start()
        elif pve_root:
            from .coord_pve import PveCoordinator
            coord = PveCoordinator(str(sb.fs_uuid), root=pve_root)
            # Without registering, because the host_id is the node name, and a daemon on
            # the same node uses the same name. Registering would remove its lock entries.
            coord.start(register=False)
        try:
            journal = Journal(dev, sb, host_id, check=coord.check if coord else None,
                              guard=coord.check_meta_lock if coord else None)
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
    p.add_argument("--coord", choices=["etcd", "pve"],
                   help="online prüfen: mit pve das Meta-Lock über /etc/pve holen")
    p.add_argument("--pve-root", default="/etc/pve", help="Mountpunkt von pmxcfs")
    p.add_argument("--host-id", default="fsck")
    args = p.parse_args(argv)
    if args.coord == "etcd" and not args.etcd:
        p.error("--coord etcd braucht --etcd URL")

    try:
        r = fsck(args.device, do_repair=args.repair, etcd=args.etcd,
                 pve_root=args.pve_root if args.coord == "pve" else None, host_id=args.host_id)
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
