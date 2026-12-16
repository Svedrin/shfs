"""FileSystem: all of the file system logic. It knows nothing about FUSE or HTTP.

Several hosts write to the same LUN, and none of them can see what the others hold in
RAM. The code in this module therefore follows a few rules everywhere:

* Every change to the journal, the bitmap or the inode table happens under the meta
  lock and goes through the journal. Whoever acquires the meta lock first calls
  journal.recover(), to finish a transaction that a crashed host may have left behind.
* Before changing metadata, we read it fresh from disk while holding the meta lock.
  A copy read earlier may already have been changed by another host.
* Reading and writing file data only needs the file lock, not the meta lock. The
  writer keeps the file size and mtime in RAM, and writes them to disk on fsync, on
  release, and with every extent allocation.
* Before every access to the LUN, we call coord.check(). If this host has lost its
  etcd lease or the quorum of its PVE cluster, another host may hold our locks by now,
  and we must stop writing.

The inode table has no directory entries. Every inode stores its full path as its name,
such as "images/100/vm-100-disk-0.qcow2", and a directory is an inode with S_IFDIR
in its mode and no extents. Listing a directory means scanning the inode table for
names with that prefix, which listdir did anyway. A file may only be created inside a
directory whose inode exists, and rmdir refuses while any name starts with the
directory's path. Both checks happen under the meta lock in the same scan that makes
the change, so another host cannot remove a directory while we create a file in it.
Renaming a directory would have to rename every name below it, so we refuse it with
EXDEV, and mv falls back to copying.

Locks belong to hosts, not to processes or file handles. All handles that this host
has open for the same file share one OpenFile object, which holds the in-RAM inode.
The file lock is released when the last of these handles is released.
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
    FsBadHandle, FsBusy, FsCrossDevice, FsExists, FsFileTooBig, FsInvalid, FsIO, FsIsDir,
    FsNoSpace, FsNotDir, FsNotEmpty, FsNotFound, host_logger,
)
from .coord import EtcdCoordinator, LocalCoordinator, LockMode
from .coord_pve import PveCoordinator
from .journal import Journal, Transaction
from .layout import (
    BLOCK_SIZE, EXTENT_SIZE, INODE_USED, MAX_FILE_SIZE, Inode, bitmap_location, encode_name,
)
from .meta import read_bitmap, read_inode, read_superblock, scan_inodes

Coordinator = EtcdCoordinator | LocalCoordinator | PveCoordinator


@dataclass
class Stat:
    ino: int
    mode: int
    uid: int
    gid: int
    size: int
    mtime_ns: int
    ctime_ns: int
    # Bytes allocated on the LUN, which is the number of extents times 128 MiB.
    # FUSE reports this as st_blocks, so that du shows how much space a thin file uses.
    allocated: int


@dataclass
class StatFs:
    total_extents: int
    free_extents: int
    total_inodes: int
    free_inodes: int


@dataclass
class OpenFile:
    """ A file that is open on this host, together with the file lock it holds.

        `epoch` is the coordinator's lease epoch at the time the lock was acquired. If
        the host loses its lease, the coordinator gets a new lease with a new epoch,
        and every OpenFile from the old epoch refers to a lock that no longer exists.

        `dirty` is set when the in-RAM inode differs from the one on disk, which is
        usually because a write has made the file larger.
    """

    ino: int
    inode: Inode
    mode: LockMode
    epoch: int
    handles: int = 0
    dirty: bool = False


def check_name(name: str) -> None:
    """ Reject paths that would not round-trip through the flat name table.

        An empty component, as in "a//b" or "a/", would create a name that no FUSE
        path ever resolves to. The 255 byte limit applies to the whole path, because
        the inode stores it in one name field.
    """
    if "\0" in name or any(part in ("", ".", "..") for part in name.split("/")):
        raise FsInvalid(f"ungültiger Dateiname {name!r}")
    encode_name(name)  # Raises FsNameTooLong if the name exceeds 255 bytes.


def parent_of(name: str) -> str:
    """ Return the directory that contains `name`, or "" for the root directory. """
    return name.rpartition("/")[0]


def is_dir(inode: Inode) -> bool:
    return stat_mod.S_ISDIR(inode.mode)


class FileSystem:
    def __init__(self, dev: BlockDevice, coord: Coordinator) -> None:
        self.dev = dev
        self.coord = coord
        self.sb = read_superblock(dev)
        self.log = host_logger("fs", coord.host_id)
        self.journal = Journal(dev, self.sb, coord.host_id, check=coord.check,
                               guard=coord.check_meta_lock)
        # FUSE calls us from several threads. A single lock for all operations of this
        # host is the simplest way to keep _files and _handles consistent. Performance
        # is not a goal of this project.
        self._lock = threading.RLock()
        # Open files by inode number, and the same OpenFile objects by file handle.
        self._files: dict[int, OpenFile] = {}
        self._handles: dict[int, OpenFile] = {}
        self._next_fh = 1
        # Maps names to inode numbers, so that a lookup does not have to scan the
        # whole inode table. Other hosts may rename or delete files at any time, so
        # lookup() checks every hit against the inode on disk before using it.
        self._name_hint: dict[str, int] = {}

    # --- Mount and unmount ----------------------------------------------------

    def mount(self) -> None:
        """ Acquire the meta lock once, which replays a journal left behind by a crash.

            Without this, the first host to mount after a crash would read the inode
            table before the interrupted transaction has been checkpointed.
        """
        with self._meta():
            pass
        self.log.info("gemountet: fs_uuid=%s, %d Extents", self.sb.fs_uuid, self.sb.total_extents)

    def unmount(self) -> None:
        with self._lock:
            for fh in list(self._handles):
                try:
                    self.release(fh)
                except Exception as e:  # noqa: BLE001 - one bad handle must not stop the unmount
                    self.log.warning("release fh=%d beim Unmount: %s", fh, e)

    # --- Helpers --------------------------------------------------------------

    @contextmanager
    def _meta(self) -> Iterator[None]:
        """ Hold the meta lock, after finishing any transaction a crashed host left behind. """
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
        """ Return this host's OpenFile for `ino`, if there is one and its lock is still valid. """
        of = self._files.get(ino)
        if of is not None and of.epoch != self.coord.epoch:
            # The lock was acquired under a lease that has expired since. We forget the
            # OpenFile, so the next open acquires a new lock. Handles that still point
            # to the old OpenFile fail in _get(), because its epoch is outdated.
            del self._files[ino]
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
        """ Read inode `ino` from disk and make sure it still belongs to the same file.

            Between looking up a name and acquiring the file lock, another host may
            have deleted the file and created a new one in the same inode slot. Every
            reuse of a slot increments its generation, so comparing the generation
            tells us whether the slot still holds the file we looked up.
        """
        inode = read_inode(self.dev, self.sb, ino)
        if not inode.used or inode.generation != generation:
            raise FsNotFound(f"ino {ino} gen {generation} gibt es nicht mehr")
        return inode

    def _bitmap_blocks(self, tx: Transaction, bits: bytearray, exts: list[int]) -> None:
        """ Add the bitmap blocks that contain the bits for `exts` to the transaction. """
        for idx in sorted({bitmap_location(e)[0] for e in exts}):
            tx.write(self.sb.bitmap_start + idx, bytes(bits[idx * BLOCK_SIZE:(idx + 1) * BLOCK_SIZE]))

    def _drop_cache(self, inode: Inode) -> None:
        """ Evict the file's extents from this host's page cache.

            Data I/O goes through the page cache. If this host read the file earlier
            and another host has written to it since, the cache holds outdated data.
            Reader and writer locks never exist at the same time, so dropping the cache
            whenever a host acquires a file lock is enough to never read stale data.
        """
        for ext in inode.allocated_extents():
            self.dev.drop_cache(ext * EXTENT_SIZE, EXTENT_SIZE)

    # --- Name lookup ----------------------------------------------------------

    def lookup(self, name: str) -> Inode:
        """ Find the inode for `name`, read from disk without any lock.

            The result is a snapshot. Another host may rename or delete the file right
            after we return. Callers that act on the file acquire the file lock and
            then verify the inode with _fresh_inode().
        """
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

    def listdir(self, path: str = "") -> list[str]:
        """ Return the names of the entries directly inside `path`, without the prefix.

            `path` is "" for the root directory.
        """
        self.coord.check()
        inodes = self._scan()
        if path:
            self._check_dir(inodes, path)
        prefix = f"{path}/" if path else ""
        return [i.name[len(prefix):] for i in inodes
                if i.name.startswith(prefix) and "/" not in i.name[len(prefix):]]

    @staticmethod
    def _check_dir(inodes: list[Inode], path: str) -> None:
        """ Raise unless `path` names a directory among `inodes`. "" is the root. """
        if not path:
            return
        for inode in inodes:
            if inode.name == path:
                if not is_dir(inode):
                    raise FsNotDir(path)
                return
        raise FsNotFound(path)

    def getattr(self, name: str) -> Stat:
        self.coord.check()
        inode = self.lookup(name)
        with self._lock:
            of = self._current(inode.ino)
            if of is not None and of.mode == "w" and of.inode.generation == inode.generation:
                # This host is the writer, so its in-RAM inode has the current size.
                # The inode on disk may be older until the next fsync or release.
                inode = of.inode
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

    # --- create, open, release ------------------------------------------------

    def _new_inode(self, name: str, mode: int, uid: int, gid: int) -> Inode:
        """ Write a new inode for `name` into a free slot, and return it.

            `mode` includes the file type. The caller holds self._lock. We check under
            the meta lock that the parent directory exists. If another host removed it
            after our lookup, rmdir has already committed and our scan sees that.
        """
        with self._meta():
            inodes = list(scan_inodes(self.dev, self.sb, only_used=False))
            used = [i for i in inodes if i.used]
            if any(i.name == name for i in used):
                raise FsExists(name)
            self._check_dir(used, parent_of(name))
            free = next((i for i in inodes if not i.used), None)
            if free is None:
                raise FsNoSpace("keine freien Inodes")
            now = self._now()
            new = Inode(ino=free.ino, flags=INODE_USED, generation=free.generation + 1,
                        mode=mode, uid=uid, gid=gid, mtime_ns=now, ctime_ns=now, name=name)
            with self.journal.transaction() as tx:
                tx.write(self._inode_block(new.ino), new.pack())
        self._name_hint[name] = new.ino
        return new

    def mkdir(self, name: str, mode: int = 0o755, uid: int = 0, gid: int = 0) -> None:
        check_name(name)
        with self._lock:
            new = self._new_inode(name, stat_mod.S_IFDIR | (mode & 0o7777), uid, gid)
            self.log.info("mkdir %r -> ino %d gen %d", name, new.ino, new.generation)

    def rmdir(self, name: str) -> None:
        """ Remove the directory `name` if nothing is inside it.

            Directories never hold file locks, because nobody opens them for reading or
            writing. The meta lock alone protects the check for children against a
            create() on another host.
        """
        with self._lock:
            with self._meta():
                inodes = list(scan_inodes(self.dev, self.sb))
                self._check_dir(inodes, name)
                if any(i.name.startswith(f"{name}/") for i in inodes):
                    raise FsNotEmpty(name)
                inode = next(i for i in inodes if i.name == name)
                # Keep the generation, like unlink() does.
                empty = Inode(ino=inode.ino, generation=inode.generation, ctime_ns=self._now())
                with self.journal.transaction() as tx:
                    tx.write(self._inode_block(inode.ino), empty.pack())
            self._name_hint.pop(name, None)
            self.log.info("rmdir %r ino %d", name, inode.ino)

    def create(self, name: str, mode: int = 0o644, uid: int = 0, gid: int = 0) -> int:
        check_name(name)
        with self._lock:
            new = self._new_inode(name, stat_mod.S_IFREG | (mode & 0o7777), uid, gid)
            self.log.info("create %r -> ino %d gen %d", name, new.ino, new.generation)
            # The file is visible to other hosts as soon as the transaction is checkpointed,
            # but we only get the writer lock after releasing the meta lock. In between,
            # another host may open the file, and then lock_file() raises EBUSY.
            #
            # We read the epoch before requesting the lock. If the lease is lost and
            # replaced while lock_file() runs, the lock belongs to the old lease, and the
            # OpenFile must carry the old epoch so that _get() rejects it.
            epoch = self.coord.epoch
            self.coord.lock_file(new.ino, "w", generation=new.generation)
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
        if is_dir(found):
            raise FsIsDir(name)
        with self._lock:
            # If another handle on this host already holds a lock for the file, the new
            # handle shares it. Locks belong to hosts, so there is nothing to ask etcd.
            of = self._current(found.ino)
            if of is not None:
                if mode == "w" and of.mode == "r":
                    self._upgrade(of)
                fh = self._new_handle(of)
                if of.mode == "r":
                    self.coord.set_reader_count(of.ino, of.handles)
                return fh

            epoch = self.coord.epoch  # Read before locking, see create().
            self.coord.lock_file(found.ino, mode, generation=found.generation)
            try:
                inode = self._fresh_inode(found.ino, found.generation)
            except Exception:
                self.coord.unlock_file(found.ino, mode)
                raise
            self._drop_cache(inode)
            of = OpenFile(ino=inode.ino, inode=inode, mode=mode, epoch=epoch)
            self.log.info("open %r ino %d (%s)", name, inode.ino, mode)
            return self._new_handle(of)

    def _upgrade(self, of: OpenFile) -> None:
        """ Turn this host's reader lock on `of` into a writer lock.

            QEMU opens an image read-only first, and then opens it a second time with
            O_RDWR while the first descriptor is still open. Without an upgrade, every
            VM start on SHFS fails with EBUSY.

            We acquire the writer lock while we still hold the reader lock, and drop the
            reader lock only afterwards. The coordinators ignore our own reader entry
            when they check for readers, so the writer lock succeeds if no other host
            reads the file. Releasing the reader lock first would leave a moment in
            which another host could take the writer lock, and then our read-only
            handles would read a file that someone else is changing.

            The lock stays a writer lock until the last handle is released, even if the
            read-write handle is closed first. Downgrading would have the same gap.
        """
        self.coord.lock_file(of.ino, "w", generation=of.inode.generation)
        self.coord.unlock_file(of.ino, "r")
        # No other host could write while we held the reader lock, so the in-RAM inode
        # is still what is on disk.
        of.mode = "w"
        self.log.info("upgrade ino %d: r -> w", of.ino)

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
                # Our lease has expired, so another host may be the writer by now. Writing
                # our in-RAM inode would overwrite whatever that host has committed, so we
                # drop it. Data written since the last fsync may then lie beyond the
                # stored size.
                self.log.warning("release ino %d: Lease verloren, Änderungen im RAM verworfen",
                                 of.ino)
                return
            try:
                if of.mode == "w":
                    self.dev.flush()
                    if of.dirty:
                        self._commit_inode(of)
            finally:
                # Release the lock even if the commit failed. Keeping it would block the
                # file on all hosts until our lease expires, and the in-RAM changes are
                # lost either way.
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
        """ Write the in-RAM inode, with its size and mtime, to disk through the journal.

            Callers flush the file data first. This is the same ordering as ext4's
            data=ordered mode: if the stored size covers some data, that data is on
            disk. The other order could leave a file whose size includes blocks that
            were never written, and those would read back as zeros or old garbage.
        """
        with self._meta():
            self.coord.check(of.epoch)
            self._fresh_inode(of.ino, of.inode.generation)
            with self.journal.transaction() as tx:
                tx.write(self._inode_block(of.ino), of.inode.pack())
            of.dirty = False
        self.log.info("inode %d zurückgeschrieben (size %d)", of.ino, of.inode.size)

    # --- read / write ---------------------------------------------------------

    # ❯ how is this code able to achieve 1500 IOPS with 2% CPU load? this is python
    #   we're talking about, no? :D
    #
    # ● Yes, it's plain Python. 1500 IOPS just isn't much work, and the path a read or
    #   write takes is short.
    #
    #   Rough numbers (estimates, not measured): 1500 IOPS leaves about 670 µs per
    #   operation. Getting from the kernel through libfuse into a Python callback and
    #   back typically costs a few tens of µs. That's somewhere around 30–75 ms of CPU
    #   per second, or 3–7% of one core. Tools like top in summary view or the PVE
    #   graphs show load as a share of all cores, so on a machine with 4+ cores that
    #   comes out at about 2%.
    #
    #   Why each operation is so cheap:
    #   - No network or metadata on the I/O path. Locks come from etcd or /etc/pve
    #     once, at open. After that, write() (shfs/fs.py:435) does a dict lookup, a
    #     divmod, coord.check() (which compares local timestamps and never talks to
    #     etcd), and one os.pwrite. read() is the same with os.pread.
    #   - The data goes through the page cache (shfs/blockdev.py:130). Only metadata
    #     uses O_DIRECT. A pwrite usually just copies into RAM. The real disk writes
    #     happen in kernel flusher threads or on fsync, and that CPU time often isn't
    #     counted against the shfs process.
    #   - Allocation is rare. Extents are 128 MiB, so the meta lock, journal and bitmap
    #     are only needed every 128 MiB of new data. Overwriting a qcow2 that has
    #     already grown doesn't need them at all.
    #   - The real work happens in C. pread/pwrite release the GIL, and Python just
    #     hands buffers back and forth.
    #   - QEMU waits on latency, not CPU. At typical VM queue depths the process mostly
    #     sits waiting for the disk, and waiting costs no CPU.
    #
    #   Where it would show its limits:
    #   - A single RLock (fs.py) serializes all operations of a host, so more
    #     parallelism won't add throughput.
    #   - read() copies data several times (bytearray, bytes(out), and again in the
    #     FUSE binding). That hurts with large blocks.
    #   - Somewhere in the tens of thousands of IOPS, the per-operation Python overhead
    #     would become the bottleneck long before the disk does.
    #
    #   So 1500 IOPS at 2% load is plausible because the hot path does almost nothing
    #   in Python. If you want hard numbers, I can run an fio comparison on the mount
    #   against the raw image in the lab container.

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
                    out += bytes(n)  # A hole: no extent allocated yet, so it reads as zeros.
                else:
                    chunk = self.dev.read_data(ext * EXTENT_SIZE + within, n)
                    # pread returns fewer bytes only if the image file is shorter than its
                    # extents, for instance after someone truncated it by hand. We treat
                    # the missing bytes as zeros, like a hole.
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
                # Check the lease right before every write. This is cheap, because it only
                # compares timestamps, and it narrows the window in which a host that has
                # lost its lease could still write. The spec section on lease loss and the
                # fencing gap explains why it cannot close that window completely.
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
        """ Allocate the first free extent on the LUN as extent `idx` of the file.

            This is where thin provisioning happens. Files start out without any
            extents, and every 128 MiB region gets its extent when it is first written.
            Since that happens only once per 128 MiB of data, it is fine to do it under
            the single global meta lock.
        """
        with self._meta():
            self.coord.check(of.epoch)
            bits = read_bitmap(self.dev, self.sb)
            ext = bitmap.find_free(bits, 1, self.sb.total_extents)
            if ext is None:
                raise FsNoSpace("keine freien Extents")
            self._fresh_inode(of.ino, of.inode.generation)
            # The extent may contain data of a deleted file. A VM reading the parts it has
            # not written yet would see that data, so we zero the extent first. This
            # happens before the commit: if we crash after zeroing but before committing,
            # the extent is still free, and we only wasted the time it took to zero it.
            self.dev.zero_extent(ext)
            # The inode we commit below carries the current size. Flush the data written
            # so far, so that the stored size never covers data that is not on disk.
            # See _commit_inode() for why the order matters.
            self.dev.flush()
            bitmap.set(bits, ext)
            of.inode.extent_map[idx] = ext
            of.inode.ctime_ns = self._now()
            try:
                with self.journal.transaction() as tx:
                    self._bitmap_blocks(tx, bits, [ext])
                    tx.write(self._inode_block(of.ino), of.inode.pack())
            except BaseException:
                # The transaction did not happen, so the extent is still free on disk.
                # Undo the change to the in-RAM extent map as well, or we would write
                # to an extent that another host may allocate next.
                of.inode.extent_map[idx] = 0
                raise
            # The committed inode includes the size and mtime from RAM, so it is clean.
            of.dirty = False
        self.log.info("allocate ino %d [%d] -> extent %d", of.ino, idx, ext)

    # --- Operations that need the writer lock, called by name ----------------

    @contextmanager
    def _writer(self, name: str, fh: int | None = None) -> Iterator[OpenFile]:
        """ Provide an OpenFile that holds the writer lock for the file.

            truncate, chmod and friends can be called on a file that this host has
            open for writing, or on a file that nobody has open. In the first case, we
            use the existing OpenFile, so the change goes into the same in-RAM inode as
            the writes. In the second case, we acquire the writer lock for the duration
            of the `with` block, commit the inode if it was changed, and release the
            lock again.
        """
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
        self.coord.lock_file(found.ino, "w", generation=found.generation)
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
            if is_dir(inode):
                raise FsIsDir(name)
            old = inode.size
            if size < old:
                # The last extent that remains may have data past the new end of the
                # file. We zero it, because if the file grows again later, the region
                # between the old and new end has to read as zeros, not as the old data.
                idx, within = divmod(size, EXTENT_SIZE)
                if within and inode.extent_map[idx]:
                    n = min(old, (idx + 1) * EXTENT_SIZE) - size
                    self.dev.zero_range(inode.extent_map[idx] * EXTENT_SIZE + within, n)
                self.dev.flush()
                # Extents from this index onwards lie completely beyond the new size.
                # -(-a // b) rounds the division up.
                first_free = -(-size // EXTENT_SIZE)
                freed = [(i, e) for i, e in enumerate(inode.extent_map) if e and i >= first_free]
            else:
                freed = []
            # Growing the file only changes the size. The file stays sparse, and the new
            # region reads as zeros until it is written.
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
                # chmod on a directory must leave it a directory.
                inode.mode = stat_mod.S_IFMT(inode.mode) | (mode & 0o7777)
            # chown(2) passes -1 for an ID that should not change. Depending on the FUSE
            # binding, it arrives as -1 or as the unsigned 32 bit value 0xFFFFFFFF.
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
        if is_dir(found):
            raise FsIsDir(name)
        with self._lock:
            # Deleting an open file would free extents that a handle still writes to.
            # POSIX would keep the file around until the last close, but there is no
            # way to do that across hosts, so we refuse with EBUSY instead. Open handles
            # on this host share our lock, so lock_file() would not catch them.
            if self._current(found.ino) is not None:
                raise FsBusy(f"{name} ist auf diesem Host geöffnet")
            # The writer lock fails with EBUSY if any other host has the file open.
            self.coord.lock_file(found.ino, "w", generation=found.generation)
            try:
                with self._meta():
                    inode = self._fresh_inode(found.ino, found.generation)
                    exts = inode.allocated_extents()
                    bits = read_bitmap(self.dev, self.sb)
                    for e in exts:
                        if not bitmap.test(bits, e):
                            self.log.warning("unlink %r: extent %d war nicht belegt", name, e)
                        bitmap.clear(bits, e)
                    # Clear the slot, but keep its generation. The next create() that uses
                    # this slot increments it, which lets _fresh_inode() tell the new file
                    # apart from the deleted one.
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
        if is_dir(found):
            # Every name below the directory would have to change in one transaction.
            raise FsCrossDevice(f"{old} ist ein Verzeichnis")
        with self._lock:
            # Like unlink(), rename() holds the writer lock only while it runs. Open
            # handles on this host share that lock, so we check for them separately.
            if self._current(found.ino) is not None:
                raise FsBusy(f"{old} ist auf diesem Host geöffnet")
            self.coord.lock_file(found.ino, "w", generation=found.generation)
            try:
                with self._meta():
                    inodes = list(scan_inodes(self.dev, self.sb))
                    if any(i.name == new for i in inodes):
                        # POSIX rename replaces an existing target. That would mean
                        # deleting the target in the same transaction, which the spec
                        # leaves for later.
                        raise FsExists(new)
                    self._check_dir(inodes, parent_of(new))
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
