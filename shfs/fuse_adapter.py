"""FUSE-Callbacks (mfusepy) -> FileSystem. Übersetzt Pfade in Namen und Exceptions in errno.

Flacher Namespace: "/" ist das einzige Verzeichnis, alles darunter sind Dateien.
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
    """FsError -> FuseOSError(errno). Alles Unerwartete wird geloggt und zu EIO."""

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
        if not name or "/" in name:
            raise FsNotFound(path)  # es gibt keine Unterverzeichnisse
        return name

    # --- Attribute ---------------------------------------------------------

    @translate_errors
    def getattr(self, path: str, fh: int | None = None) -> dict[str, Any]:
        if path == "/":
            return {"st_mode": stat.S_IFDIR | 0o755, "st_nlink": 2, "st_mtime": self.mount_ns,
                    "st_ctime": self.mount_ns, "st_atime": self.mount_ns}
        st = self.fs.getattr(self._name(path))
        return {
            "st_ino": st.ino + 1, "st_mode": st.mode, "st_nlink": 1,
            "st_uid": st.uid, "st_gid": st.gid, "st_size": st.size,
            "st_mtime": st.mtime_ns, "st_ctime": st.ctime_ns, "st_atime": st.mtime_ns,
            "st_blocks": st.allocated // 512, "st_blksize": BLOCK_SIZE,
        }

    @translate_errors
    def readdir(self, path: str, fh: int) -> list[str]:
        if path != "/":
            raise FsNotFound(path)
        return [".", "..", *self.fs.listdir()]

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

    # --- Dateien -----------------------------------------------------------

    @translate_errors
    def create(self, path: str, mode: int, flags: int = os.O_RDWR) -> int:
        uid, gid, _pid = fuse.fuse_get_context()
        return self.fs.create(self._name(path), mode, uid, gid)

    @translate_errors
    def open(self, path: str, flags: int) -> int:
        name = self._name(path)
        fh = self.fs.open(name, flags)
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

    # --- gibt es nicht im flachen Namespace ----------------------------------

    def mkdir(self, path: str, mode: int) -> int:
        raise fuse.FuseOSError(errno.EPERM)

    def rmdir(self, path: str) -> int:
        raise fuse.FuseOSError(errno.EPERM)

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
    """Blockiert, bis der Mount beendet wird (fusermount -u, SIGINT/SIGTERM).

    Kernel-Cache aus: direct_io, kein keep_cache, attr/entry_timeout 1 s. Sonst hält der
    Kernel eine zweite Kopie der Daten, die SHFS nicht kontrolliert.
    """
    opts: dict[str, Any] = {
        "foreground": True,  # kein fork: der Keepalive-Thread muss weiterleben
        "debug": debug,
        "fsname": f"shfs:{fs.sb.fs_uuid}",
        "direct_io": True,
        "attr_timeout": 1,
        "entry_timeout": 1,
    }
    if allow_other:
        opts["allow_other"] = True
    fuse.FUSE(ShfsOperations(fs), mountpoint, **opts)
