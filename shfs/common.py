"""Small things that all modules share: exceptions, logging and crash points.

This module does no I/O on the LUN and imports no other SHFS module.
"""

from __future__ import annotations

import errno
import logging
import os


# --- Exceptions ------------------------------------------------------------
# There is one exception class per errno value. The core raises these instead of
# OSError, so that it does not depend on FUSE. fuse_adapter.py reads the errno attribute
# and turns it into the error code that the calling process sees.


class FsError(Exception):
    errno: int = errno.EIO


class FsNotFound(FsError):
    errno = errno.ENOENT


class FsExists(FsError):
    errno = errno.EEXIST


class FsBusy(FsError):
    errno = errno.EBUSY


class FsNoSpace(FsError):
    errno = errno.ENOSPC


class FsAgain(FsError):
    errno = errno.EAGAIN


class FsIO(FsError):
    """ This host has lost its lease, or the handle belongs to an expired lease. """

    errno = errno.EIO


class FsCorrupt(FsError):
    """ A CRC mismatch or a damaged structure on disk. """

    errno = errno.EIO


class FsNameTooLong(FsError):
    errno = errno.ENAMETOOLONG


class FsFileTooBig(FsError):
    errno = errno.EFBIG


class FsInvalid(FsError):
    errno = errno.EINVAL


class FsBadHandle(FsError):
    errno = errno.EBADF


class FsNotDir(FsError):
    errno = errno.ENOTDIR


class FsIsDir(FsError):
    errno = errno.EISDIR


class FsNotEmpty(FsError):
    errno = errno.ENOTEMPTY


class FsCrossDevice(FsError):
    """ Renaming a directory is not supported.

        mv and shutil.move treat EXDEV like a move to another file system and fall back
        to copying the tree and deleting the original.
    """

    errno = errno.EXDEV


# --- Logging ---------------------------------------------------------------


class _HostAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        return f"[{self.extra['host']}] {msg}", kwargs


def host_logger(name: str, host_id: str) -> logging.LoggerAdapter:
    """ Return a logger that prefixes every line with the host ID.

        With the logs of two hosts side by side, you can follow which host took which
        lock and wrote which transaction.
    """
    return _HostAdapter(logging.getLogger(f"shfs.{name}"), {"host": host_id})


def setup_logging(level: int = logging.INFO) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s.%(msecs)03d %(levelname)-5s %(name)-12s %(message)s",
        datefmt="%H:%M:%S",
    )


# --- Crash points -----------------------------------------------------------

CRASH_ENV = "SHFS_CRASH_AT"


def crash_point(name: str) -> None:
    """ Exit immediately with os._exit(1) if SHFS_CRASH_AT equals `name`.

        The journal calls this at before_commit, after_commit and after_checkpoint. The
        crash tests use it to stop a transaction at each of these points, and then check
        that recovery leaves a consistent file system.

        os._exit() skips all cleanup, including finally blocks and the lease revoke on
        unmount. That is what we want, because a real crash does not clean up either.
    """
    if os.environ.get(CRASH_ENV) == name:
        logging.getLogger("shfs.crash").warning("SHFS_CRASH_AT=%s -> os._exit(1)", name)
        logging.shutdown()
        os._exit(1)
