"""Milestone 5 without FUSE: EtcdCoordinator against a real etcd.

These tests only run if SHFS_TEST_ETCD is set, for instance through
lab/run-integration.sh pytest.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
import time
import uuid

import pytest

from shfs.blockdev import BlockDevice
from shfs.common import FsAgain, FsBusy, FsIO
from shfs.coord import EtcdClient, EtcdCoordinator, prefix_end
from shfs.fs import FileSystem

ETCD = os.environ.get("SHFS_TEST_ETCD")
pytestmark = pytest.mark.skipif(not ETCD, reason="SHFS_TEST_ETCD nicht gesetzt")


@pytest.fixture
def fs_uuid() -> str:
    return str(uuid.uuid4())  # A key prefix of its own for every test.


@pytest.fixture
def coords(fs_uuid):
    made: list[EtcdCoordinator] = []

    def make(host_id: str, **kw) -> EtcdCoordinator:
        c = EtcdCoordinator(ETCD, fs_uuid, host_id, **kw)
        c.start()
        made.append(c)
        return c

    yield make
    for c in made:
        c.stop()


def keys(fs_uuid: str) -> dict[str, str]:
    p = f"/shfs/{fs_uuid}/"
    return {kv.key.removeprefix(p): kv.value
            for kv in EtcdClient(ETCD).range(p, prefix_end(p))}


def test_register_and_duplicate_host_id(coords, fs_uuid):
    coords("a")
    assert "hosts/a" in keys(fs_uuid)
    with pytest.raises(FsBusy):
        coords("a")


def test_meta_lock_is_exclusive(coords, fs_uuid):
    a, b = coords("a"), coords("b", meta_lock_timeout=1)
    with a.meta_lock():
        assert keys(fs_uuid)["meta-lock"] == "a"
        with pytest.raises(FsAgain):
            with b.meta_lock():
                pass
        got = threading.Event()

        def wait_for_lock():
            b.meta_lock_timeout = 10
            with b.meta_lock():
                got.set()

        t = threading.Thread(target=wait_for_lock)
        t.start()
        time.sleep(0.5)
        assert not got.is_set()
    t.join(5)
    assert got.is_set()
    assert "meta-lock" not in keys(fs_uuid)


def test_file_lock_rules(coords, fs_uuid):
    a, b = coords("a"), coords("b")
    a.lock_file(1, "r")
    b.lock_file(1, "r")
    with pytest.raises(FsBusy):
        a.lock_file(1, "w")  # b holds a reader lock.
    assert "files/1/writer" not in keys(fs_uuid)  # The failed writer removed its key again.
    a.unlock_file(1, "r")
    b.unlock_file(1, "r")
    b.lock_file(1, "w")
    with pytest.raises(FsBusy):
        a.lock_file(1, "r")
    with pytest.raises(FsBusy):
        a.lock_file(1, "w")
    b.unlock_file(1, "w")
    a.lock_file(1, "w")
    assert keys(fs_uuid)["files/1/writer"] == "a"


def test_upgrade_reader_to_writer(coords, fs_uuid):
    a = coords("a")
    a.lock_file(1, "r")
    a.lock_file(1, "w")  # Our own reader key does not conflict.
    a.unlock_file(1, "r")
    assert keys(fs_uuid)["files/1/writer"] == "a"
    assert "files/1/readers/a" not in keys(fs_uuid)
    a.unlock_file(1, "w")
    assert "files/1/writer" not in keys(fs_uuid)


def test_unlock_does_not_delete_foreign_key(coords, fs_uuid):
    a, b = coords("a"), coords("b")
    a.lock_file(5, "w")
    a._revs.clear()  # a forgets its lock, as it does after getting a new lease.
    a.unlock_file(5, "w")
    assert keys(fs_uuid)["files/5/writer"] == "a"
    with pytest.raises(FsBusy):
        b.lock_file(5, "w")


def test_killed_host_releases_locks_after_ttl(fs_uuid):
    code = textwrap.dedent(f"""
        import os, sys, time
        from shfs.coord import EtcdCoordinator
        c = EtcdCoordinator({ETCD!r}, {fs_uuid!r}, "victim", ttl=3, keepalive=1)
        c.start()
        c.lock_file(9, "w")
        print("LOCKED", flush=True)
        time.sleep(60)
    """)
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "LOCKED"
    p.kill()
    p.wait()
    assert keys(fs_uuid)["files/9/writer"] == "victim"
    t0 = time.monotonic()
    while "files/9/writer" in keys(fs_uuid):
        assert time.monotonic() - t0 < 10
        time.sleep(0.2)
    assert "hosts/victim" not in keys(fs_uuid)


def test_self_fencing_and_reregister(coords, fs_uuid):
    a = coords("a", ttl=5, keepalive=0.5, fence_after=2)
    epoch = a.epoch
    a.lock_file(3, "w")
    good = a.etcd.endpoint
    a.etcd.endpoint = "http://127.0.0.1:9"  # Nothing listens there, so etcd is unreachable.
    t0 = time.monotonic()
    while not a.is_fenced():
        assert time.monotonic() - t0 < 5
        time.sleep(0.1)
    with pytest.raises(FsIO):
        a.check()
    with pytest.raises(FsIO):
        a.lock_file(4, "w")
    a.etcd.endpoint = good
    t0 = time.monotonic()
    while a.is_fenced():
        assert time.monotonic() - t0 < 10
        time.sleep(0.1)
    assert a.epoch == epoch + 1
    with pytest.raises(FsIO):
        a.check(epoch)  # Handles from the old lease stay unusable.
    a.check(a.epoch)


def test_filesystem_with_two_etcd_hosts(image):
    with BlockDevice(image) as dev:
        from shfs.meta import read_superblock
        u = str(read_superblock(dev).fs_uuid) + "-" + uuid.uuid4().hex[:6]
    devs = [BlockDevice(image), BlockDevice(image)]
    ca = EtcdCoordinator(ETCD, u, "a")
    cb = EtcdCoordinator(ETCD, u, "b")
    ca.start()
    cb.start()
    try:
        a, b = FileSystem(devs[0], ca), FileSystem(devs[1], cb)
        a.mount()
        b.mount()
        fh = a.create("vm.raw")
        a.write(fh, 0, b"hello")
        with pytest.raises(FsBusy):
            b.open("vm.raw")
        a.release(fh)
        r1, r2 = a.open("vm.raw"), b.open("vm.raw")
        assert b.read(r2, 0, 5) == b"hello"
        with pytest.raises(FsBusy):
            b.unlink("vm.raw")
        a.release(r1)
        b.release(r2)
        b.unlink("vm.raw")
        assert a.listdir() == []
    finally:
        ca.stop()
        cb.stop()
        for d in devs:
            d.close()
