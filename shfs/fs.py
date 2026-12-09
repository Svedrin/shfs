"""FileSystem: die ganze Dateisystem-Logik. Weiß nichts von FUSE und nichts von HTTP.

Regeln, die überall gelten:

* Alles, was Journal, Bitmap oder Inode-Tabelle verändert, läuft unter dem Meta-Lock und
  durch das Journal. Wer das Meta-Lock bekommt, ruft als Erstes ``journal.recover()``.
* Wer Metadaten ändern will, liest sie vorher frisch von der Disk (unter dem Meta-Lock).
* Daten-I/O braucht nur das Datei-Lock. Der Writer hält Größe und mtime im RAM und
  schreibt sie bei fsync, release und jeder Allokation zurück.
* Vor jedem Zugriff auf die LUN wird ``coord.check()`` aufgerufen (Fencing).

Locks gelten pro Host. Innerhalb eines Hosts teilen sich alle Handles einer Datei ein
``OpenFile`` mit dem Inode im RAM; das etcd-Lock fällt beim letzten release.
"""

from __future__ import annotations

import os
import stat as stat_mod
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from . import bitmap
from .blockdev import BlockDevice
from .common import (
    FsBadHandle, FsBusy, FsExists, FsFileTooBig, FsInvalid, FsIO, FsNoSpace, FsNotFound,
    host_logger,
)
from .coord import EtcdCoordinator, LocalCoordinator, LockMode
from .journal import Journal, Transaction
from .layout import (
    BLOCK_SIZE, EXTENT_SIZE, INODE_USED, MAX_FILE_SIZE, Inode, bitmap_location, encode_name,
)
from .meta import read_bitmap, read_inode, read_superblock, scan_inodes

Coordinator = EtcdCoordinator | LocalCoordinator


@dataclass
class Stat:
    ino: int
    mode: int
    uid: int
    gid: int
    size: int
    mtime_ns: int
    ctime_ns: int
    allocated: int  # belegte Bytes (Extents * 128 MiB), für st_blocks


@dataclass
class StatFs:
    total_extents: int
    free_extents: int
    total_inodes: int
    free_inodes: int


@dataclass
class OpenFile:
    """Eine auf diesem Host geöffnete Datei. Hält das Datei-Lock in coord."""

    ino: int
    inode: Inode
    mode: LockMode
    epoch: int
    handles: int = 0
    dirty: bool = False


def check_name(name: str) -> None:
    if not name or name in (".", "..") or "/" in name or "\0" in name:
        raise FsInvalid(f"ungültiger Dateiname {name!r}")
    encode_name(name)  # wirft FsNameTooLong


class FileSystem:
    def __init__(self, dev: BlockDevice, coord: Coordinator) -> None:
        self.dev = dev
        self.coord = coord
        self.sb = read_superblock(dev)
        self.log = host_logger("fs", coord.host_id)
        self.journal = Journal(dev, self.sb, coord.host_id, check=coord.check)
        # Ein Lock für alle Operationen dieses Hosts. Performance ist kein Ziel.
        self._lock = threading.RLock()
        self._files: dict[int, OpenFile] = {}
        self._handles: dict[int, OpenFile] = {}
        self._next_fh = 1
        self._name_hint: dict[str, int] = {}  # nur ein Hinweis, wird immer verifiziert

    # --- Lebenszyklus -------------------------------------------------------

    def mount(self) -> None:
        """Beim Mount einmal das Meta-Lock nehmen; das spielt ein liegengebliebenes Journal ein."""
        with self._meta():
            pass
        self.log.info("gemountet: fs_uuid=%s, %d Extents", self.sb.fs_uuid, self.sb.total_extents)

    def unmount(self) -> None:
        with self._lock:
            for fh in list(self._handles):
                try:
                    self.release(fh)
                except Exception as e:  # noqa: BLE001 - beim Unmount nur loggen
                    self.log.warning("release fh=%d beim Unmount: %s", fh, e)

    # --- Hilfen -------------------------------------------------------------

    @contextmanager
    def _meta(self) -> Iterator[None]:
        with self.coord.meta_lock():
            self.journal.recover()
            yield

    def _now(self) -> int:
        return time.time_ns()

    def _inode_block(self, ino: int) -> int:
        return self.sb.inode_block(ino)

    def _get(self, fh: int) -> OpenFile:
        of = self._handles.get(fh)
        if of is None:
            raise FsBadHandle(f"unbekanntes Handle {fh}")
        self.coord.check(of.epoch)
        return of

    def _current(self, ino: int) -> OpenFile | None:
        """Offene Datei dieses Hosts, sofern ihre Locks noch gelten."""
        of = self._files.get(ino)
        if of is not None and of.epoch != self.coord.epoch:
            del self._files[ino]  # Lease verloren, die Locks gibt es nicht mehr
            return None
        return of

    def _new_handle(self, of: OpenFile) -> int:
        fh = self._next_fh
        self._next_fh += 1
        of.handles += 1
        self._handles[fh] = of
        self._files[of.ino] = of
        return fh

    def _fresh_inode(self, ino: int, generation: int) -> Inode:
        """Inode frisch lesen und prüfen, dass er noch dieselbe Datei ist."""
        inode = read_inode(self.dev, self.sb, ino)
        if not inode.used or inode.generation != generation:
            raise FsNotFound(f"ino {ino} gen {generation} gibt es nicht mehr")
        return inode

    def _bitmap_blocks(self, tx: Transaction, bits: bytearray, exts: list[int]) -> None:
        """Die Bitmap-Blöcke, in denen ``exts`` liegen, in die Transaktion aufnehmen."""
        for idx in sorted({bitmap_location(e)[0] for e in exts}):
            tx.write(self.sb.bitmap_start + idx, bytes(bits[idx * BLOCK_SIZE:(idx + 1) * BLOCK_SIZE]))

    def _drop_cache(self, inode: Inode) -> None:
        for ext in inode.allocated_extents():
            self.dev.drop_cache(ext * EXTENT_SIZE, EXTENT_SIZE)

    # --- Namensauflösung ----------------------------------------------------

    def lookup(self, name: str) -> Inode:
        """Inode zu einem Namen, frisch von der Disk und ohne Lock (Momentaufnahme)."""
        ino = self._name_hint.get(name)
        if ino is not None:
            inode = read_inode(self.dev, self.sb, ino)
            if inode.used and inode.name == name:
                return inode
        found = None
        for inode in self._scan():
            if inode.name == name:
                found = inode
        if found is None:
            raise FsNotFound(name)
        return found

    def _scan(self) -> list[Inode]:
        inodes = list(scan_inodes(self.dev, self.sb))
        self._name_hint = {i.name: i.ino for i in inodes}
        return inodes

    def listdir(self) -> list[str]:
        self.coord.check()
        return [i.name for i in self._scan()]

    def getattr(self, name: str) -> Stat:
        self.coord.check()
        inode = self.lookup(name)
        with self._lock:
            of = self._current(inode.ino)
            if of is not None and of.mode == "w" and of.inode.generation == inode.generation:
                inode = of.inode  # der Writer kennt die aktuelle Größe
        return Stat(ino=inode.ino, mode=inode.mode, uid=inode.uid, gid=inode.gid,
                    size=inode.size, mtime_ns=inode.mtime_ns, ctime_ns=inode.ctime_ns,
                    allocated=len(inode.allocated_extents()) * EXTENT_SIZE)

    def statfs(self) -> StatFs:
        self.coord.check()
        bits = read_bitmap(self.dev, self.sb)
        used = bitmap.count_set(bits, 0, self.sb.total_extents)
        files = len(self._scan())
        return StatFs(total_extents=self.sb.total_extents,
                      free_extents=self.sb.total_extents - used,
                      total_inodes=self.sb.inode_count,
                      free_inodes=self.sb.inode_count - files)

    # --- create / open / release -----------------------------------------------

    def create(self, name: str, mode: int = 0o644, uid: int = 0, gid: int = 0) -> int:
        check_name(name)
        with self._lock:
            with self._meta():
                free: Inode | None = None
                for inode in scan_inodes(self.dev, self.sb, only_used=False):
                    if inode.used and inode.name == name:
                        raise FsExists(name)
                    if not inode.used and free is None:
                        free = inode
                if free is None:
                    raise FsNoSpace("keine freien Inodes")
                now = self._now()
                new = Inode(ino=free.ino, flags=INODE_USED, generation=free.generation + 1,
                            mode=stat_mod.S_IFREG | (mode & 0o7777), uid=uid, gid=gid,
                            mtime_ns=now, ctime_ns=now, name=name)
                with self.journal.transaction() as tx:
                    tx.write(self._inode_block(new.ino), new.pack())
            self.log.info("create %r -> ino %d gen %d", name, new.ino, new.generation)
            self._name_hint[name] = new.ino
            # Zwischen Meta-Lock und Writer-Lock kann ein anderer Host die Datei öffnen.
            # Epoche vor dem Lock merken: ein Lock aus einer alten Lease darf nie neu aussehen.
            epoch = self.coord.epoch
            self.coord.lock_file(new.ino, "w")
            try:
                inode = self._fresh_inode(new.ino, new.generation)
            except Exception:
                self.coord.unlock_file(new.ino, "w")
                raise
            of = OpenFile(ino=new.ino, inode=inode, mode="w", epoch=epoch)
            return self._new_handle(of)

    def open(self, name: str, flags: int = os.O_RDONLY) -> int:
        mode: LockMode = "r" if flags & os.O_ACCMODE == os.O_RDONLY else "w"
        self.coord.check()
        found = self.lookup(name)
        with self._lock:
            of = self._current(found.ino)
            if of is not None:
                if mode == "w" and of.mode == "r":
                    raise FsBusy(f"{name}: kein Upgrade von Lesen auf Schreiben")
                fh = self._new_handle(of)
                if of.mode == "r":
                    self.coord.set_reader_count(of.ino, of.handles)
                return fh

            epoch = self.coord.epoch
            self.coord.lock_file(found.ino, mode)
            try:
                # Die Datei kann inzwischen gelöscht und der Slot neu vergeben worden sein.
                inode = self._fresh_inode(found.ino, found.generation)
            except Exception:
                self.coord.unlock_file(found.ino, mode)
                raise
            self._drop_cache(inode)
            of = OpenFile(ino=inode.ino, inode=inode, mode=mode, epoch=epoch)
            self.log.info("open %r ino %d (%s)", name, inode.ino, mode)
            return self._new_handle(of)

    def release(self, fh: int) -> None:
        with self._lock:
            of = self._handles.pop(fh, None)
            if of is None:
                raise FsBadHandle(f"unbekanntes Handle {fh}")
            of.handles -= 1
            stale = of.epoch != self.coord.epoch or self.coord.is_fenced()
            if of.handles > 0:
                if of.mode == "r" and not stale:
                    self.coord.set_reader_count(of.ino, of.handles)
                return
            if self._files.get(of.ino) is of:
                del self._files[of.ino]
            if stale:
                self.log.warning("release ino %d: Lease verloren, Änderungen im RAM verworfen",
                                 of.ino)
                return
            try:
                if of.mode == "w":
                    self.dev.flush()
                    if of.dirty:
                        self._commit_inode(of)
            finally:
                self.coord.unlock_file(of.ino, of.mode)

    def fsync(self, fh: int) -> None:
        with self._lock:
            of = self._get(fh)
            if of.mode != "w":
                return
            self.dev.flush()
            if of.dirty:
                self._commit_inode(of)

    def _commit_inode(self, of: OpenFile) -> None:
        """Größe/mtime aus dem RAM ins Journal. Die Daten sind vorher per fdatasync gesichert."""
        with self._meta():
            self.coord.check(of.epoch)
            self._fresh_inode(of.ino, of.inode.generation)
            with self.journal.transaction() as tx:
                tx.write(self._inode_block(of.ino), of.inode.pack())
            of.dirty = False
        self.log.info("inode %d zurückgeschrieben (size %d)", of.ino, of.inode.size)

    # --- read / write ---------------------------------------------------------

    def read(self, fh: int, offset: int, length: int) -> bytes:
        with self._lock:
            of = self._get(fh)
            inode = of.inode
            end = min(offset + length, inode.size)
            out = bytearray()
            pos = offset
            while pos < end:
                idx, within = divmod(pos, EXTENT_SIZE)
                n = min(end - pos, EXTENT_SIZE - within)
                ext = inode.extent_map[idx]
                if ext == 0:
                    out += bytes(n)  # Loch
                else:
                    chunk = self.dev.read_data(ext * EXTENT_SIZE + within, n)
                    out += chunk + bytes(n - len(chunk))
                pos += n
            return bytes(out)

    def write(self, fh: int, offset: int, data: bytes) -> int:
        with self._lock:
            of = self._get(fh)
            if of.mode != "w":
                raise FsBadHandle("Handle ist nur zum Lesen geöffnet")
            if offset + len(data) > MAX_FILE_SIZE:
                raise FsFileTooBig(f"maximal {MAX_FILE_SIZE} Byte pro Datei")
            view = memoryview(data)
            pos, done = offset, 0
            while done < len(view):
                idx, within = divmod(pos, EXTENT_SIZE)
                n = min(len(view) - done, EXTENT_SIZE - within)
                if of.inode.extent_map[idx] == 0:
                    self._allocate_extent(of, idx)
                self.coord.check(of.epoch)
                self.dev.write_data(of.inode.extent_map[idx] * EXTENT_SIZE + within,
                                    view[done:done + n])
                pos += n
                done += n
            if offset + done > of.inode.size:
                of.inode.size = offset + done
            of.inode.mtime_ns = self._now()
            of.dirty = True
            return done

    def _allocate_extent(self, of: OpenFile, idx: int) -> None:
        """Thin Provisioning: den ersten freien Extent für extent_map[idx] belegen."""
        with self._meta():
            self.coord.check(of.epoch)
            bits = read_bitmap(self.dev, self.sb)
            ext = bitmap.find_free(bits, 1, self.sb.total_extents)
            if ext is None:
                raise FsNoSpace("keine freien Extents")
            self._fresh_inode(of.ino, of.inode.generation)
            # Nullen vor dem Commit: Ein Crash davor kostet nur Arbeit, sonst sähe die VM
            # alte Daten einer gelöschten Datei.
            self.dev.zero_extent(ext)
            # data=ordered: Daten, zu denen die gespeicherte Größe passt, sind auf der Disk.
            self.dev.flush()
            bitmap.set(bits, ext)
            of.inode.extent_map[idx] = ext
            of.inode.ctime_ns = self._now()
            try:
                with self.journal.transaction() as tx:
                    self._bitmap_blocks(tx, bits, [ext])
                    tx.write(self._inode_block(of.ino), of.inode.pack())
            except BaseException:
                of.inode.extent_map[idx] = 0
                raise
            of.dirty = False
        self.log.info("allocate ino %d [%d] -> extent %d", of.ino, idx, ext)

    # --- Operationen mit Writer-Lock über einen Namen -------------------------

    @contextmanager
    def _writer(self, name: str, fh: int | None = None) -> Iterator[OpenFile]:
        """OpenFile mit Writer-Lock: ein offenes Handle dieses Hosts oder ein temporäres Lock."""
        if fh is not None:
            of = self._get(fh)
            if of.mode != "w":
                raise FsBadHandle("Handle ist nur zum Lesen geöffnet")
            yield of
            return
        found = self.lookup(name)
        of = self._current(found.ino)
        if of is not None:
            if of.mode != "w":
                raise FsBusy(f"{name} ist auf diesem Host zum Lesen geöffnet")
            yield of
            return
        epoch = self.coord.epoch
        self.coord.lock_file(found.ino, "w")
        try:
            inode = self._fresh_inode(found.ino, found.generation)
            of = OpenFile(ino=inode.ino, inode=inode, mode="w", epoch=epoch)
            yield of
            if of.dirty:
                self._commit_inode(of)
        finally:
            self.coord.unlock_file(found.ino, "w")

    def truncate(self, name: str, size: int, fh: int | None = None) -> None:
        if size < 0:
            raise FsInvalid("negative Größe")
        if size > MAX_FILE_SIZE:
            raise FsFileTooBig(f"maximal {MAX_FILE_SIZE} Byte pro Datei")
        with self._lock, self._writer(name, fh) as of:
            self.coord.check(of.epoch)
            inode = of.inode
            old = inode.size
            if size < old:
                # Rest des letzten, angeschnittenen Extents nullen, sonst tauchen die alten
                # Daten beim nächsten Vergrößern wieder auf.
                idx, within = divmod(size, EXTENT_SIZE)
                if within and inode.extent_map[idx]:
                    n = min(old, (idx + 1) * EXTENT_SIZE) - size
                    self.dev.zero_range(inode.extent_map[idx] * EXTENT_SIZE + within, n)
                self.dev.flush()
                first_free = -(-size // EXTENT_SIZE)
                freed = [(i, e) for i, e in enumerate(inode.extent_map) if e and i >= first_free]
            else:
                freed = []
            inode.size = size
            inode.mtime_ns = inode.ctime_ns = self._now()
            of.dirty = True
            if freed:
                with self._meta():
                    self._fresh_inode(of.ino, inode.generation)
                    bits = read_bitmap(self.dev, self.sb)
                    for i, e in freed:
                        bitmap.clear(bits, e)
                        inode.extent_map[i] = 0
                    with self.journal.transaction() as tx:
                        self._bitmap_blocks(tx, bits, [e for _, e in freed])
                        tx.write(self._inode_block(of.ino), inode.pack())
                    of.dirty = False
                self.log.info("truncate ino %d auf %d, Extents frei: %s",
                              of.ino, size, [e for _, e in freed])

    def setattr(self, name: str, *, mode: int | None = None, uid: int | None = None,
                gid: int | None = None, mtime_ns: int | None = None) -> None:
        with self._lock, self._writer(name) as of:
            inode = of.inode
            if mode is not None:
                inode.mode = stat_mod.S_IFREG | (mode & 0o7777)
            if uid is not None and uid not in (-1, 0xFFFFFFFF):
                inode.uid = uid
            if gid is not None and gid not in (-1, 0xFFFFFFFF):
                inode.gid = gid
            if mtime_ns is not None:
                inode.mtime_ns = mtime_ns
            inode.ctime_ns = self._now()
            of.dirty = True

    def unlink(self, name: str) -> None:
        found = self.lookup(name)
        with self._lock:
            if self._current(found.ino) is not None:
                raise FsBusy(f"{name} ist auf diesem Host geöffnet")
            self.coord.lock_file(found.ino, "w")  # EBUSY, falls irgendwo offen
            try:
                with self._meta():
                    inode = self._fresh_inode(found.ino, found.generation)
                    exts = inode.allocated_extents()
                    bits = read_bitmap(self.dev, self.sb)
                    for e in exts:
                        if not bitmap.test(bits, e):
                            self.log.warning("unlink %r: extent %d war nicht belegt", name, e)
                        bitmap.clear(bits, e)
                    # Slot freigeben, generation bleibt für die nächste Vergabe stehen.
                    empty = Inode(ino=inode.ino, generation=inode.generation,
                                  ctime_ns=self._now())
                    with self.journal.transaction() as tx:
                        self._bitmap_blocks(tx, bits, exts)
                        tx.write(self._inode_block(inode.ino), empty.pack())
            finally:
                self.coord.unlock_file(found.ino, "w")
            self._name_hint.pop(name, None)
            self.log.info("unlink %r ino %d, Extents frei: %s", name, found.ino, exts)

    def rename(self, old: str, new: str) -> None:
        check_name(new)
        if old == new:
            return
        found = self.lookup(old)
        with self._lock:
            if self._current(found.ino) is not None:
                raise FsBusy(f"{old} ist auf diesem Host geöffnet")
            self.coord.lock_file(found.ino, "w")
            try:
                with self._meta():
                    if any(i.name == new for i in scan_inodes(self.dev, self.sb)):
                        raise FsExists(new)  # Ersetzen gibt es vorerst nicht
                    inode = self._fresh_inode(found.ino, found.generation)
                    inode.name = new
                    inode.ctime_ns = self._now()
                    with self.journal.transaction() as tx:
                        tx.write(self._inode_block(inode.ino), inode.pack())
            finally:
                self.coord.unlock_file(found.ino, "w")
            self._name_hint.pop(old, None)
            self._name_hint[new] = found.ino
            self.log.info("rename %r -> %r (ino %d)", old, new, found.ino)
