"""Zugriff auf die LUN (Blockdevice oder Image-Datei).

Zwei Dateideskriptoren auf dasselbe Device:

* Metadaten über ``O_DIRECT`` am Page Cache vorbei, mit ausgerichteten Puffern
  (``mmap.mmap(-1, n)`` liefert seitenausgerichteten Speicher). Andere Hosts schreiben
  dieselben Blöcke, ein lokaler Cache wäre sofort veraltet.
* Daten gepuffert. Kohärenz kommt über ``drop_cache`` beim open und ``flush`` beim
  release, weil Reader und Writer einer Datei nie gleichzeitig existieren.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import fcntl
import logging
import mmap
import os
import stat
import struct

from .layout import BLOCK_SIZE, EXTENT_SIZE

log = logging.getLogger("shfs.blockdev")

BLKGETSIZE64 = 0x80081272
BLKZEROOUT = 0x127F
FALLOC_FL_KEEP_SIZE = 0x01
FALLOC_FL_PUNCH_HOLE = 0x02
FALLOC_FL_ZERO_RANGE = 0x10

_libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
_libc.fallocate.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int64, ctypes.c_int64]


def _fallocate(fd: int, mode: int, offset: int, length: int) -> None:
    if _libc.fallocate(fd, mode, offset, length) != 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))


class BlockDevice:
    def __init__(self, path: str, *, readonly: bool = False) -> None:
        self.path = path
        flags = os.O_RDONLY if readonly else os.O_RDWR
        self.is_blockdev = stat.S_ISBLK(os.stat(path).st_mode)
        self.direct = True
        try:
            self.fd_meta = os.open(path, flags | os.O_DIRECT)
        except OSError as e:
            # tmpfs & Co. können kein O_DIRECT. Für Tests auf einem einzelnen Rechner geht
            # es auch ohne, weil dort alle "Hosts" denselben Page Cache sehen.
            if e.errno != errno.EINVAL:
                raise
            log.warning("%s: O_DIRECT nicht unterstützt, Metadaten laufen gepuffert", path)
            self.direct = False
            self.fd_meta = os.open(path, flags)
        self.fd_data = os.open(path, flags)
        self.size = self._get_size()

    def _get_size(self) -> int:
        if self.is_blockdev:
            buf = fcntl.ioctl(self.fd_data, BLKGETSIZE64, b"\0" * 8)
            return struct.unpack("<Q", buf)[0]
        return os.fstat(self.fd_data).st_size

    def close(self) -> None:
        for fd in (self.fd_meta, self.fd_data):
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> BlockDevice:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- Metadaten (O_DIRECT, 4-KiB-Blöcke) -------------------------------

    def read_blocks(self, start: int, count: int) -> bytes:
        buf = mmap.mmap(-1, count * BLOCK_SIZE)
        try:
            n = os.preadv(self.fd_meta, [buf], start * BLOCK_SIZE)
            if n != count * BLOCK_SIZE:
                raise OSError(errno.EIO, f"kurzer Read bei Block {start}: {n} Byte")
            return bytes(buf)
        finally:
            buf.close()

    def read_block(self, n: int) -> bytes:
        return self.read_blocks(n, 1)

    def write_block(self, n: int, data: bytes) -> None:
        self.write_blocks(n, data)

    def write_blocks(self, start: int, data: bytes) -> None:
        if len(data) % BLOCK_SIZE:
            raise ValueError("Metadaten-Schreibzugriffe müssen ganze Blöcke sein")
        buf = mmap.mmap(-1, len(data))
        try:
            buf.write(data)
            n = os.pwritev(self.fd_meta, [buf], start * BLOCK_SIZE)
            if n != len(data):
                raise OSError(errno.EIO, f"kurzer Write bei Block {start}: {n} Byte")
        finally:
            buf.close()

    def sync_meta(self) -> None:
        """O_DIRECT umgeht den Page Cache, aber nicht den Schreibcache des Geräts."""
        os.fsync(self.fd_meta)

    # --- Daten (gepuffert) -------------------------------------------------

    def read_data(self, offset: int, length: int) -> bytes:
        return os.pread(self.fd_data, length, offset)

    def write_data(self, offset: int, data: bytes) -> int:
        view = memoryview(data)
        done = 0
        while done < len(view):
            done += os.pwrite(self.fd_data, view[done:], offset + done)
        return done

    def flush(self) -> None:
        os.fdatasync(self.fd_data)

    def drop_cache(self, offset: int, length: int) -> None:
        os.posix_fadvise(self.fd_data, offset, length, os.POSIX_FADV_DONTNEED)

    def zero_range(self, offset: int, length: int) -> None:
        """Beliebigen Datenbereich nullen (z. B. das Ende eines Extents beim Verkleinern)."""
        zeros = bytes(min(length, 1024 * 1024))
        end = offset + length
        while offset < end:
            n = min(len(zeros), end - offset)
            self.write_data(offset, zeros[:n])
            offset += n

    def zero_extent(self, ext: int) -> None:
        """Extent auf der LUN nullen, bevor er einer Datei gehört.

        Blockdevice: BLKZEROOUT. Image-Datei: Loch stanzen (bleibt sparse), ersatzweise
        FALLOC_FL_ZERO_RANGE, im Notfall echte Nullen schreiben.
        """
        off = ext * EXTENT_SIZE
        if self.is_blockdev:
            fcntl.ioctl(self.fd_data, BLKZEROOUT, struct.pack("<QQ", off, EXTENT_SIZE))
        else:
            for mode in (FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, FALLOC_FL_ZERO_RANGE):
                try:
                    _fallocate(self.fd_data, mode, off, EXTENT_SIZE)
                    break
                except OSError as e:
                    if e.errno not in (errno.EOPNOTSUPP, errno.EINVAL):
                        raise
            else:
                zeros = bytes(4 * 1024 * 1024)
                for pos in range(off, off + EXTENT_SIZE, len(zeros)):
                    self.write_data(pos, zeros)
        self.flush()
        self.drop_cache(off, EXTENT_SIZE)
