"""Milestone 2: the file system core with LocalCoordinator, without FUSE.

Most tests use a single host. The tests at the end simulate two hosts by giving two
FileSystem instances LocalCoordinators that share one lock table.
"""

from __future__ import annotations

import os

import pytest

from shfs import bitmap
from shfs.blockdev import BlockDevice
from shfs.common import (
    FsBadHandle, FsBusy, FsCrossDevice, FsExists, FsInvalid, FsIO, FsIsDir, FsNoSpace,
    FsNotDir, FsNotEmpty, FsNotFound,
)
from shfs.coord import LocalCoordinator, LocalLockTable
from shfs.fs import FileSystem
from shfs.fsck import fsck
from shfs.layout import EXTENT_SIZE, Inode
from shfs.meta import read_bitmap

MiB = 1024 * 1024


@pytest.fixture
def table() -> LocalLockTable:
    return LocalLockTable()


@pytest.fixture
def mkhost(image, table):
    opened: list[tuple[BlockDevice, FileSystem]] = []

    def make(host_id: str = "host-a") -> FileSystem:
        dev = BlockDevice(image)
        fs = FileSystem(dev, LocalCoordinator(host_id, table))
        fs.mount()
        opened.append((dev, fs))
        return fs

    yield make
    for dev, fs in opened:
        fs.unmount()
        dev.close()


@pytest.fixture
def fs(mkhost) -> FileSystem:
    return mkhost("host-a")


def used_extents(fs: FileSystem) -> list[int]:
    return list(bitmap.iter_set(read_bitmap(fs.dev, fs.sb), 1, fs.sb.total_extents))


def assert_clean(image: str) -> None:
    r = fsck(image)
    assert r.clean, r.errors


def test_create_write_read(fs, image):
    fh = fs.create("vm01.raw")
    assert fs.write(fh, 0, b"hello") == 5
    assert fs.read(fh, 0, 100) == b"hello"  # Reading past the end of the file returns fewer bytes.
    fs.release(fh)
    assert fs.listdir() == ["vm01.raw"]
    st = fs.getattr("vm01.raw")
    assert st.size == 5 and st.allocated == EXTENT_SIZE
    fh = fs.open("vm01.raw")
    assert fs.read(fh, 1, 3) == b"ell"
    fs.release(fh)
    assert_clean(image)


def test_create_existing_and_bad_names(fs):
    fs.release(fs.create("a"))
    with pytest.raises(FsExists):
        fs.create("a")
    for bad in ("", ".", "..", "/a", "a/", "a//b", "a/../b"):
        with pytest.raises(FsInvalid):
            fs.create(bad)
    with pytest.raises(FsNotFound):
        fs.open("nope")


def test_thin_one_gib_uses_eight_extents_and_holes_read_zero(fs, image):
    """ The acceptance test of milestone 2. """
    fh = fs.create("big.raw")
    chunk = os.urandom(4 * MiB)
    for off in range(0, 1024 * MiB, len(chunk)):
        fs.write(fh, off, chunk)
    fs.release(fh)
    assert len(used_extents(fs)) == 8
    assert fs.getattr("big.raw").size == 1024 * MiB

    # Make a hole by writing one byte at the end of a 2 GiB file.
    fh = fs.open("big.raw", os.O_RDWR)
    fs.write(fh, 2048 * MiB - 1, b"x")
    assert len(used_extents(fs)) == 9
    assert fs.read(fh, 1500 * MiB, 4096) == bytes(4096)
    assert fs.read(fh, 2048 * MiB - 2, 10) == b"\0x"
    assert fs.read(fh, 512 * MiB, len(chunk)) == chunk
    fs.release(fh)
    assert_clean(image)


def test_write_across_extent_boundary(fs):
    fh = fs.create("f")
    data = os.urandom(MiB)
    fs.write(fh, EXTENT_SIZE - 1000, data)
    assert len(used_extents(fs)) == 2
    assert fs.read(fh, EXTENT_SIZE - 1000, MiB) == data
    fs.release(fh)


def test_unlink_frees_extents_and_reuses_slot(fs, image):
    fh = fs.create("a")
    fs.write(fh, 0, b"secret")
    fs.write(fh, 3 * EXTENT_SIZE, b"x")
    fs.release(fh)
    gen = fs.lookup("a").generation
    assert len(used_extents(fs)) == 2
    fs.unlink("a")
    assert used_extents(fs) == []
    assert fs.listdir() == []
    # The new file gets the same slot with the next generation, and it cannot read the
    # old data, because the extent was zeroed before it was handed out again.
    fh = fs.create("b")
    inode = fs.lookup("b")
    assert inode.generation == gen + 1
    fs.write(fh, 100, b"y")
    assert fs.read(fh, 0, 6) == bytes(6)
    fs.release(fh)
    assert_clean(image)


def test_unlink_busy_when_open(fs):
    fh = fs.create("a")
    with pytest.raises(FsBusy):
        fs.unlink("a")
    fs.release(fh)
    fs.unlink("a")


def test_truncate_grow_and_shrink(fs, image):
    fh = fs.create("t")
    fs.truncate("t", 10 * 2**30, fh=fh)  # Grow without allocating extents.
    assert used_extents(fs) == []
    fs.write(fh, 0, b"a" * 100)
    fs.write(fh, 2 * EXTENT_SIZE, b"b" * 100)
    assert len(used_extents(fs)) == 2
    fs.truncate("t", 50, fh=fh)
    assert len(used_extents(fs)) == 1
    fs.truncate("t", 200, fh=fh)
    # Data that was cut off by shrinking does not come back when the file grows.
    assert fs.read(fh, 0, 200) == b"a" * 50 + bytes(150)
    fs.release(fh)
    assert fs.getattr("t").size == 200
    # Truncating by name, without an open handle, takes the writer lock for the call.
    fs.truncate("t", 0)
    assert used_extents(fs) == []
    assert fs.getattr("t").size == 0
    assert_clean(image)


def test_rename(fs):
    fs.release(fs.create("a"))
    fs.release(fs.create("b"))
    with pytest.raises(FsExists):
        fs.rename("a", "b")
    fs.rename("a", "c")
    assert sorted(fs.listdir()) == ["b", "c"]


def test_directories(fs, image):
    with pytest.raises(FsNotFound):
        fs.create("images/100/vm.raw")  # The parent directories do not exist yet.
    fs.mkdir("images")
    fs.mkdir("images/100")
    with pytest.raises(FsExists):
        fs.mkdir("images")
    fh = fs.create("images/100/vm.raw")
    fs.write(fh, 0, b"x")
    fs.release(fh)
    fs.release(fs.create("top.raw"))
    assert sorted(fs.listdir()) == ["images", "top.raw"]
    assert fs.listdir("images") == ["100"]
    assert fs.listdir("images/100") == ["vm.raw"]
    with pytest.raises(FsNotDir):
        fs.listdir("top.raw")
    with pytest.raises(FsNotDir):
        fs.create("top.raw/x")
    with pytest.raises(FsNotFound):
        fs.listdir("nope")
    assert fs.getattr("images").allocated == 0
    fs.setattr("images", mode=0o700)
    assert fs.getattr("images").mode == 0o40700

    with pytest.raises(FsIsDir):
        fs.open("images")
    with pytest.raises(FsIsDir):
        fs.unlink("images")
    with pytest.raises(FsIsDir):
        fs.truncate("images", 0)
    with pytest.raises(FsNotDir):
        fs.rmdir("top.raw")
    with pytest.raises(FsNotEmpty):
        fs.rmdir("images")
    with pytest.raises(FsCrossDevice):
        fs.rename("images", "imgs")

    # Files move between directories, but only into one that exists.
    with pytest.raises(FsNotFound):
        fs.rename("images/100/vm.raw", "images/101/vm.raw")
    fs.mkdir("images/101")
    fs.rename("images/100/vm.raw", "images/101/vm.raw")
    fs.rmdir("images/100")
    assert fs.listdir("images") == ["101"]
    fh = fs.open("images/101/vm.raw")
    assert fs.read(fh, 0, 1) == b"x"
    fs.release(fh)
    assert_clean(image)


def test_rmdir_and_create_on_two_hosts(mkhost):
    """ The parent check happens under the meta lock, against what is on disk.

        B looked up the directory before A removed it. Without the check in the same
        scan that allocates the inode, B would create a file below a missing directory.
    """
    a, b = mkhost("a"), mkhost("b")
    a.mkdir("d")
    assert b.listdir("d") == []
    a.rmdir("d")
    with pytest.raises(FsNotFound):
        b.create("d/f")
    b.mkdir("d")
    b.release(b.create("d/f"))
    with pytest.raises(FsNotEmpty):
        a.rmdir("d")


def test_fsck_reports_missing_parent(fs, image):
    fs.mkdir("d")
    fs.release(fs.create("d/f"))
    # Clear the directory's slot behind the file system's back, like a bug would.
    d = fs.lookup("d")
    fs.dev.write_block(fs.sb.inode_block(d.ino), Inode(ino=d.ino, generation=d.generation).pack())
    r = fsck(image)
    assert any("'d' fehlt" in e for e in r.errors), r.errors


def test_read_only_handle_cannot_write(fs):
    fs.release(fs.create("a"))
    fh = fs.open("a", os.O_RDONLY)
    with pytest.raises(FsBadHandle):
        fs.write(fh, 0, b"x")
    fs.release(fh)


def test_upgrade_reader_to_writer(mkhost):
    """ QEMU opens an image read-only and then O_RDWR, while the first handle stays open. """
    a, b = mkhost("a"), mkhost("b")
    a.release(a.create("vm.qcow2"))
    r = a.open("vm.qcow2")
    rb = b.open("vm.qcow2")
    with pytest.raises(FsBusy):  # B reads the file, so A cannot become the writer.
        a.open("vm.qcow2", os.O_RDWR)
    b.release(rb)
    w = a.open("vm.qcow2", os.O_RDWR)
    a.write(w, 0, b"upgraded")
    assert a.read(r, 0, 8) == b"upgraded"
    with pytest.raises(FsBusy):
        b.open("vm.qcow2")
    # The writer lock stays until the last handle is gone, also the read-only one.
    a.release(w)
    with pytest.raises(FsBusy):
        b.open("vm.qcow2")
    a.release(r)
    rb = b.open("vm.qcow2")
    assert b.read(rb, 0, 8) == b"upgraded"
    b.release(rb)


def test_persistence_across_remount(image, table):
    dev = BlockDevice(image)
    fs = FileSystem(dev, LocalCoordinator("a", table))
    fs.mount()
    fh = fs.create("p")
    fs.write(fh, 5, b"persist")
    fs.release(fh)
    dev.close()

    dev = BlockDevice(image)
    fs = FileSystem(dev, LocalCoordinator("b", table))
    fs.mount()
    fh = fs.open("p")
    assert fs.read(fh, 0, 100) == b"\0" * 5 + b"persist"
    fs.release(fh)
    dev.close()


def test_no_space(tmp_path):
    from shfs.mkfs import mkfs
    path = str(tmp_path / "small.img")
    with open(path, "wb") as f:
        os.ftruncate(f.fileno(), 3 * EXTENT_SIZE)  # Two data extents.
    mkfs(path)
    with BlockDevice(path) as dev:
        fs = FileSystem(dev, LocalCoordinator())
        fs.mount()
        fh = fs.create("f")
        fs.write(fh, 0, b"1")
        fs.write(fh, EXTENT_SIZE, b"2")
        with pytest.raises(FsNoSpace):
            fs.write(fh, 2 * EXTENT_SIZE, b"3")
        fs.release(fh)
    assert_clean(path)


# --- Two simulated hosts --------------------------------------------------------


def test_two_hosts_reader_writer_rules(mkhost):
    a, b = mkhost("a"), mkhost("b")
    fh = a.create("vm.raw")
    a.write(fh, 0, b"from a")
    with pytest.raises(FsBusy):
        b.open("vm.raw", os.O_RDONLY)
    with pytest.raises(FsBusy):
        b.open("vm.raw", os.O_RDWR)
    # B can list the file, although the size it sees may be outdated.
    assert b.listdir() == ["vm.raw"]
    a.release(fh)

    r1 = a.open("vm.raw")
    r2 = b.open("vm.raw")
    assert b.read(r2, 0, 6) == b"from a"
    with pytest.raises(FsBusy):
        b.open("vm.raw", os.O_WRONLY)  # A holds a reader lock.
    with pytest.raises(FsBusy):
        b.unlink("vm.raw")
    a.release(r1)
    b.release(r2)
    w = b.open("vm.raw", os.O_RDWR)
    b.write(w, 0, b"from b")
    b.release(w)
    r = a.open("vm.raw")
    assert a.read(r, 0, 6) == b"from b"
    a.release(r)


def test_two_hosts_share_free_map(mkhost, image):
    a, b = mkhost("a"), mkhost("b")
    fa, fb = a.create("a.raw"), b.create("b.raw")
    for i in range(3):
        a.write(fa, i * EXTENT_SIZE, b"a")
        b.write(fb, i * EXTENT_SIZE, b"b")
    a.release(fa)
    b.release(fb)
    ea = set(a.lookup("a.raw").allocated_extents())
    eb = set(a.lookup("b.raw").allocated_extents())
    assert len(ea) == len(eb) == 3 and not ea & eb
    assert_clean(image)


def test_fencing_makes_handles_unusable(mkhost):
    a, b = mkhost("a"), mkhost("b")
    fh = a.create("vm.raw")
    a.write(fh, 0, b"x")
    a.coord.fence()
    with pytest.raises(FsIO):
        a.write(fh, 0, b"y")
    with pytest.raises(FsIO):
        a.read(fh, 0, 1)
    with pytest.raises(FsIO):
        a.open("vm.raw")
    # The other host can take over the image.
    w = b.open("vm.raw", os.O_RDWR)
    b.release(w)
    # After getting a new lease, old handles stay unusable, but new opens work.
    a.coord.reregister()
    with pytest.raises(FsIO):
        a.read(fh, 0, 1)
    a.release(fh)
    a.release(a.open("vm.raw"))
