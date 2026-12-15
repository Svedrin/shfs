"""Milestone 3: the journal and crash recovery, tested with SHFS_CRASH_AT.

Each case runs one operation in a child process, which dies with os._exit(1) at one of
the crash points. Running the operation in a separate process makes the crash real:
no finally block runs, and nothing is flushed that the code did not flush itself.

After the crash, fsck must report a clean file system as soon as recover() has run.
The operation must either have happened completely, if the crash came after the
commit, or not at all, if it came before.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest

from shfs.blockdev import BlockDevice
from shfs.coord import LocalCoordinator
from shfs.fs import FileSystem
from shfs.fsck import fsck
from shfs.journal import Journal
from shfs.layout import EXTENT_SIZE, J_COMMITTED, JournalHeader
from shfs.meta import read_superblock

CRASH_POINTS = ["before_commit", "after_commit", "after_checkpoint"]

PRELUDE = """
import os, sys
from shfs.blockdev import BlockDevice
from shfs.coord import LocalCoordinator
from shfs.fs import FileSystem
fs = FileSystem(BlockDevice(sys.argv[1]), LocalCoordinator("crashy"))
fs.mount()
"""

OPS = {
    # Each entry maps a name to three things: a setup function that runs in the test
    # process, the operation that runs in the child process, and a function that tells
    # whether the operation took effect.
    "create": (
        None,
        "fs.create('new.raw')",
        lambda fs: "new.raw" in fs.listdir(),
    ),
    "allocate": (
        lambda fs: fs.release(fs.create("vm.raw")),
        "fh = fs.open('vm.raw', os.O_RDWR); fs.write(fh, 2 * 2**27 + 5, b'data')",
        lambda fs: len(fs.lookup("vm.raw").allocated_extents()) == 1,
    ),
    "unlink": (
        lambda fs: _file_with_extents(fs, "gone.raw", 3),
        "fs.unlink('gone.raw')",
        lambda fs: "gone.raw" not in fs.listdir(),
    ),
    "truncate": (
        lambda fs: _file_with_extents(fs, "t.raw", 3),
        "fs.truncate('t.raw', 100)",
        lambda fs: fs.getattr("t.raw").size == 100,
    ),
    "rename": (
        lambda fs: fs.release(fs.create("old.raw")),
        "fs.rename('old.raw', 'new.raw')",
        lambda fs: fs.listdir() == ["new.raw"],
    ),
}


def _file_with_extents(fs: FileSystem, name: str, n: int) -> None:
    fh = fs.create(name)
    for i in range(n):
        fs.write(fh, i * EXTENT_SIZE, b"x")
    fs.release(fh)


def run_crashing(image: str, op: str, point: str) -> subprocess.CompletedProcess:
    code = PRELUDE + textwrap.dedent(op) + "\nprint('NICHT ABGESTÜRZT')\n"
    env = dict(os.environ, SHFS_CRASH_AT=point)
    return subprocess.run([sys.executable, "-c", code, image], env=env,
                          capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("point", CRASH_POINTS)
@pytest.mark.parametrize("op", list(OPS))
def test_crash_and_recover(image, op, point):
    prepare, child_op, happened = OPS[op]
    if prepare:
        with BlockDevice(image) as dev:
            fs = FileSystem(dev, LocalCoordinator("prep"))
            fs.mount()
            prepare(fs)
        assert fsck(image).clean

    proc = run_crashing(image, child_op, point)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "NICHT ABGESTÜRZT" not in proc.stdout

    # From step 2 of a commit onwards, the header says COMMITTED until step 4 clears it.
    # So after a crash at after_commit or after_checkpoint, the journal is not empty.
    before = fsck(image)
    assert before.journal_pending == (point != "before_commit"), before.errors

    # The next holder of the meta lock cleans up. Here that happens during mount.
    with BlockDevice(image) as dev:
        fs = FileSystem(dev, LocalCoordinator("next"))
        fs.mount()
        assert happened(fs) == (point != "before_commit")
    report = fsck(image)
    assert report.clean, report.errors


def test_recover_is_idempotent(image):
    """ Crash during recover() itself, then recover again.

        Because the journal stores whole blocks, replaying a transaction a second time
        writes the same blocks again and gives the same result.
    """
    proc = run_crashing(image, "fs.create('x')", "after_commit")
    assert proc.returncode == 1
    with BlockDevice(image) as dev:
        sb = read_superblock(dev)
        j = Journal(dev, sb, "test")
        j._finish = lambda seq: (_ for _ in ()).throw(RuntimeError("crash in recover"))
        with pytest.raises(RuntimeError):
            j.recover()
        j2 = Journal(dev, sb, "test")
        assert j2.recover() is True
        assert j2.recover() is False
    assert fsck(image).clean


def test_committed_header_with_bad_crc_is_ignored(image):
    proc = run_crashing(image, "fs.create('x')", "before_commit")
    assert proc.returncode == 1
    with BlockDevice(image) as dev:
        sb = read_superblock(dev)
        bogus = JournalHeader(seq=1, state=J_COMMITTED, n_blocks=1, crc=12345)
        dev.write_block(sb.journal_start, bogus.pack())
        assert Journal(dev, sb, "test").recover() is False
        fs = FileSystem(dev, LocalCoordinator())
        assert fs.listdir() == []


def test_fsck_repair_frees_orphans(image):
    """ An extent that the bitmap marks as used, but that no file references. """
    from shfs import bitmap
    from shfs.meta import read_bitmap
    with BlockDevice(image) as dev:
        sb = read_superblock(dev)
        bits = read_bitmap(dev, sb)
        bitmap.set(bits, 7)
        dev.write_block(sb.bitmap_start, bytes(bits[:4096]))
    r = fsck(image)
    assert r.orphans == [7] and not r.clean
    r = fsck(image, do_repair=True)
    assert r.clean and r.repaired
