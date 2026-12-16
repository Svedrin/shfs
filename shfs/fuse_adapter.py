"""Glue between the mfusepy callbacks and FileSystem.

It turns paths into file names and FsError exceptions into errno values. The core
stores full paths without the leading "/" as names, so this module only strips that.
"""

from __future__ import annotations

import errno
import functools
import logging
import os
import stat
import time
from typing import Any

import mfusepy as fuse

from .common import FsError, FsNotFound
from .fs import FileSystem
from .layout import BLOCK_SIZE, BLOCKS_PER_EXTENT, MAX_NAME_LEN

log = logging.getLogger("shfs.fuse")


def translate_errors(func):
    """ Turn an FsError into a FuseOSError with the same errno.

        Any other exception is a bug. We log it with its traceback and return EIO, so
        that the calling process gets an error instead of the FUSE thread dying.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except FsError as e:
            if e.errno != errno.ENOENT:
                log.info("%s%r -> %s: %s", func.__name__, args[1:3],
                         errno.errorcode.get(e.errno, e.errno), e)
            raise fuse.FuseOSError(e.errno) from e
        except fuse.FuseOSError:
            raise
        except Exception:
            log.exception("%s%r: unerwarteter Fehler", func.__name__, args[1:3])
            raise fuse.FuseOSError(errno.EIO) from None

    return wrapper


class ShfsOperations(fuse.Operations):
    use_ns = True

    def __init__(self, fs: FileSystem) -> None:
        self.fs = fs
        self.mount_ns = time.time_ns()

    @staticmethod
    def _name(path: str) -> str:
        name = path.lstrip("/")
        if not name:
            raise FsNotFound(path)  # The root directory has no inode.
        return name

    # --- Attributes ------------------------------------------------------------

    @translate_errors
    def getattr(self, path: str, fh: int | None = None) -> dict[str, Any]:
        if path == "/":
            return {"st_mode": stat.S_IFDIR | 0o755, "st_nlink": 2, "st_mtime": self.mount_ns,
                    "st_ctime": self.mount_ns, "st_atime": self.mount_ns}
        st = self.fs.getattr(self._name(path))
        return {
            # SHFS numbers inodes from 0, but many tools treat inode number 0 as "no
            # file", and readdir skips such entries. Adding 1 keeps the numbers unique.
            "st_ino": st.ino + 1, "st_mode": st.mode,
            # find and some versions of du take a link count of 2 or more as the
            # number of subdirectories plus 2. A directory with 1 would confuse them.
            "st_nlink": 2 if stat.S_ISDIR(st.mode) else 1,
            "st_uid": st.uid, "st_gid": st.gid, "st_size": st.size,
            "st_mtime": st.mtime_ns, "st_ctime": st.ctime_ns, "st_atime": st.mtime_ns,
            "st_blocks": st.allocated // 512, "st_blksize": BLOCK_SIZE,
        }

    @translate_errors
    def readdir(self, path: str, fh: int) -> list[str]:
        return [".", "..", *self.fs.listdir(path.lstrip("/"))]

    @translate_errors
    def statfs(self, path: str) -> dict[str, int]:
        s = self.fs.statfs()
        return {
            "f_bsize": BLOCK_SIZE, "f_frsize": BLOCK_SIZE,
            "f_blocks": s.total_extents * BLOCKS_PER_EXTENT,
            "f_bfree": s.free_extents * BLOCKS_PER_EXTENT,
            "f_bavail": s.free_extents * BLOCKS_PER_EXTENT,
            "f_files": s.total_inodes, "f_ffree": s.free_inodes, "f_favail": s.free_inodes,
            "f_namemax": MAX_NAME_LEN,
        }

    @translate_errors
    def chmod(self, path: str, mode: int) -> int:
        self.fs.setattr(self._name(path), mode=mode)
        return 0

    @translate_errors
    def chown(self, path: str, uid: int, gid: int) -> int:
        self.fs.setattr(self._name(path), uid=uid, gid=gid)
        return 0

    @translate_errors
    def utimens(self, path: str, times: tuple[int, int] | None = None) -> int:
        mtime = times[1] if times else time.time_ns()
        self.fs.setattr(self._name(path), mtime_ns=mtime)
        return 0

    # --- Files -----------------------------------------------------------------

    @translate_errors
    def create(self, path: str, mode: int, flags: int = os.O_RDWR) -> int:
        uid, gid, _pid = fuse.fuse_get_context()
        return self.fs.create(self._name(path), mode, uid, gid)

    @translate_errors
    def open(self, path: str, flags: int) -> int:
        name = self._name(path)
        fh = self.fs.open(name, flags)
        # If libfuse enables the atomic_o_trunc capability, the kernel passes O_TRUNC to
        # open and expects us to truncate. Otherwise it strips the flag and sends a
        # separate truncate call. This handles the first case.
        if flags & os.O_TRUNC and flags & os.O_ACCMODE != os.O_RDONLY:
            try:
                self.fs.truncate(name, 0, fh=fh)
            except Exception:
                self.fs.release(fh)
                raise
        return fh

    @translate_errors
    def read(self, path: str, size: int, offset: int, fh: int) -> bytes:
        return self.fs.read(fh, offset, size)

    @translate_errors
    def write(self, path: str, data: bytes, offset: int, fh: int) -> int:
        return self.fs.write(fh, offset, data)

    @translate_errors
    def truncate(self, path: str, length: int, fh: int | None = None) -> int:
        self.fs.truncate(self._name(path), length, fh=fh)
        return 0

    @translate_errors
    def flush(self, path: str, fh: int) -> int:
        return 0

    @translate_errors
    def fsync(self, path: str, datasync: int, fh: int) -> int:
        self.fs.fsync(fh)
        return 0

    @translate_errors
    def release(self, path: str, fh: int) -> int:
        self.fs.release(fh)
        return 0

    @translate_errors
    def unlink(self, path: str) -> int:
        self.fs.unlink(self._name(path))
        return 0

    @translate_errors
    def rename(self, old: str, new: str) -> int:
        self.fs.rename(self._name(old), self._name(new))
        return 0

    @translate_errors
    def mkdir(self, path: str, mode: int) -> int:
        uid, gid, _pid = fuse.fuse_get_context()
        self.fs.mkdir(self._name(path), mode, uid, gid)
        return 0

    @translate_errors
    def rmdir(self, path: str) -> int:
        self.fs.rmdir(self._name(path))
        return 0

    # --- Not supported ---------------------------------------------------------

    def symlink(self, target: str, source: str) -> int:
        raise fuse.FuseOSError(errno.EPERM)

    def link(self, target: str, source: str) -> int:
        raise fuse.FuseOSError(errno.EPERM)

    def mknod(self, path: str, mode: int, dev: int) -> int:
        raise fuse.FuseOSError(errno.EPERM)

    def destroy(self, path: str) -> None:
        self.fs.unmount()


def run_fuse(fs: FileSystem, mountpoint: str, *, allow_other: bool = False,
             debug: bool = False) -> None:
    """ Run the FUSE main loop until the file system is unmounted.

        Unmounting happens through fusermount -u, SIGINT or SIGTERM.

        We switch off the kernel's FUSE caching. direct_io sends every read and write
        to us instead of serving it from the page cache. We don't set keep_cache, and
        attributes and directory entries expire after 1 second. Otherwise the kernel
        would keep its own copy of data and attributes, which another host could change
        on disk without the kernel noticing.
    """
    opts: dict[str, Any] = {
        # Running in the background would fork, and the child process would not have
        # the keepalive thread. The lease would expire 10 seconds after mounting.
        "foreground": True,
        "debug": debug,
        "fsname": f"shfs:{fs.sb.fs_uuid}",
        "direct_io": True,
        "attr_timeout": 1,
        "entry_timeout": 1,
    }
    if allow_other:
        opts["allow_other"] = True
    fuse.FUSE(ShfsOperations(fs), mountpoint, **opts)
