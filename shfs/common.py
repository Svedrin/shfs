"""Gemeinsame Kleinigkeiten: Exceptions (eine pro errno), Logging mit Host-ID, Crash-Punkte.

Keine I/O auf der LUN, keine Abhängigkeiten zu anderen SHFS-Modulen.
"""

from __future__ import annotations

import errno
import logging
import os


# --- Exceptions ------------------------------------------------------------
# Jede Exception trägt ihren errno. Erst fuse_adapter.py übersetzt sie in Fehlercodes.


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
    """Fencing, verlorene Lease, ungültiges Handle."""

    errno = errno.EIO


class FsCorrupt(FsError):
    """CRC-Fehler oder kaputte Strukturen auf der Disk."""

    errno = errno.EIO


class FsNameTooLong(FsError):
    errno = errno.ENAMETOOLONG


class FsFileTooBig(FsError):
    errno = errno.EFBIG


class FsInvalid(FsError):
    errno = errno.EINVAL


class FsBadHandle(FsError):
    errno = errno.EBADF


# --- Logging ---------------------------------------------------------------


class _HostAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        return f"[{self.extra['host']}] {msg}", kwargs


def host_logger(name: str, host_id: str) -> logging.LoggerAdapter:
    """Logger, der jeder Zeile die Host-ID voranstellt.

    Mit zwei Hosts nebeneinander liest sich das Log dann wie ein Protokoll.
    """
    return _HostAdapter(logging.getLogger(f"shfs.{name}"), {"host": host_id})


def setup_logging(level: int = logging.INFO) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s.%(msecs)03d %(levelname)-5s %(name)-12s %(message)s",
        datefmt="%H:%M:%S",
    )


# --- Crash-Punkte ----------------------------------------------------------

CRASH_ENV = "SHFS_CRASH_AT"


def crash_point(name: str) -> None:
    """Stirbt sofort mit os._exit(1), wenn SHFS_CRASH_AT == name.

    Bekannte Punkte: before_commit, after_commit, after_checkpoint.
    """
    if os.environ.get(CRASH_ENV) == name:
        logging.getLogger("shfs.crash").warning("SHFS_CRASH_AT=%s -> os._exit(1)", name)
        logging.shutdown()
        os._exit(1)
