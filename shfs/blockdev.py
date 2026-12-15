"""Access to the LUN, which is either a block device or an image file.

Every host has its own page cache, and the kernel has no idea that other hosts write
to the same device. If host A cached a block and host B overwrote it on disk, A would
keep reading its old copy. To avoid that, we open the device twice:

* Metadata goes through a file descriptor opened with O_DIRECT, which bypasses the page
  cache. Every read of a metadata block goes to the disk and sees what other hosts have
  written. O_DIRECT requires buffers aligned to the block size. An anonymous
  mmap.mmap(-1, n) is aligned to a page boundary, which satisfies that.
* Data goes through a second, normal file descriptor, because FUSE hands us arbitrary
  offsets and lengths that O_DIRECT would not accept. The page cache is safe here as
  long as we drop the cached pages of a file when a host opens it, and flush the dirty
  pages when the writer releases it. Reader and writer locks never exist at the same
  time, so no host can cache a file while another host writes to it.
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
            # Some file systems, tmpfs for instance, do not support O_DIRECT. For tests on
            # a single machine, we can do without it, because all simulated hosts share
            # the same page cache and therefore never see stale data.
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

    # --- Metadata, through O_DIRECT, in 4 KiB blocks ------------------------

    #  Why mmap.mmap(-1, count * BLOCK_SIZE) ?
    #
    #  It creates a buffer in memory that is guaranteed to start on a page boundary.
    #  The metadata writes need that because of O_DIRECT.
    #
    #  What the call does: mmap.mmap(-1, n) asks the kernel for n bytes of anonymous
    #  memory. The -1 means "no file behind it", so it's just fresh memory that you
    #  can read and write like a bytearray. The kernel always hands out mmap memory in
    #  whole pages, so the buffer starts at a multiple of 4096.
    #
    #  Why that matters: the metadata file descriptor is opened with O_DIRECT
    #  (shfs/blockdev.py:57), which bypasses the page cache. That's how every host
    #  sees what other hosts have written to the metadata. But O_DIRECT has strict
    #  rules:
    #  - The offset and length must be multiples of the block size. The code handles
    #    that itself, since it only reads and writes whole 4 KiB blocks.
    #  - The memory address of the buffer must also be aligned. You have no control
    #    over where a normal Python bytes or bytearray lands in memory. If it's
    #    misaligned, pwrite fails with EINVAL.
    #
    #  How write_blocks() uses it (shfs/blockdev.py:107):
    #  1. buf = mmap.mmap(-1, len(data)) gets an aligned buffer of the right size.
    #  2. buf.write(data) copies the metadata into it.
    #  3. os.pwritev(self.fd_meta, [buf], …) hands that buffer straight to the kernel.
    #     pwritev is used instead of pwrite because it takes a buffer object without
    #     making another copy into an unaligned bytes.
    #  4. buf.close() frees the memory again.
    #
    #  read_blocks() does the same thing in reverse: aligned buffer, preadv into it,
    #  then bytes(buf) copies the result out.
    #
    #  The copy is needed here: the finally block closes the mmap right after, which
    #  releases its memory. A bytes object that still pointed into that memory would
    #  point at freed memory. Python wouldn't even let you try that: mmap.close()
    #  raises BufferError as long as a memoryview on it still exists.
    #
    #  Ways to avoid it, and why they aren't worth it:
    #  - Return a memoryview and don't close the mmap: the mmap would then live as
    #    long as the caller holds on to the data. All callers would get a memoryview
    #    instead of bytes. The parsing code (struct.unpack, CRC) could handle that,
    #    but buffer lifetimes would be scattered across the code.
    #  - Reuse one aligned buffer for the whole time: that saves the mmap/munmap per
    #    read, but the copy out stays. Callers keep the data, and the next read would
    #    overwrite the buffer.
    #
    #  The cost is negligible: a metadata read is usually one 4 KiB block. Copying
    #  that takes well under a microsecond. The preadv before it goes to the disk with
    #  O_DIRECT, which means tens of microseconds to milliseconds. Even the
    #  mmap/munmap syscalls around it cost more than the copy. And none of this is on
    #  the hot path: reads and writes of VM data go through read_data/write_data
    #  without mmap.
    #
    #  It's the Python version of posix_memalign() in C, which Python has no direct
    #  equivalent for.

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
        """ Make metadata writes durable.

            O_DIRECT bypasses the page cache, but the device may still keep the data in
            its own write cache. fsync tells the device to write that cache to stable
            storage. The journal depends on this to get its writes to disk in order.
        """
        os.fsync(self.fd_meta)

    # --- Data, through the page cache ----------------------------------------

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
        """ Write zeros over a range of data, such as the end of an extent when a file shrinks. """
        zeros = bytes(min(length, 1024 * 1024))
        end = offset + length
        while offset < end:
            n = min(len(zeros), end - offset)
            self.write_data(offset, zeros[:n])
            offset += n

    def zero_extent(self, ext: int) -> None:
        """ Zero extent `ext` on the LUN, before it gets assigned to a file.

            On a block device, the BLKZEROOUT ioctl lets the device zero the range, which
            avoids sending 128 MiB of zeros over iSCSI. On an image file, we punch a hole
            instead, so the image stays sparse. If the file system does not support
            that, we try FALLOC_FL_ZERO_RANGE, and as a last resort we write zeros.

            Afterwards, we drop the extent from the page cache, because the cache may
            still hold the data that was there before.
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
