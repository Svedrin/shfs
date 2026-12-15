"""PVE milestone 1: PveCoordinator against a simulated /etc/pve in a temporary directory.

The lock tests are the same as in test_etcd.py. The simulation writes .members by
hand, and several coordinators share one directory, each with its own node name.
mkdir is exclusive on an ordinary directory too, only the expiry of the meta lock after
120 seconds is missing, which the tests don't need.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from shfs.blockdev import BlockDevice
from shfs.common import FsAgain, FsBusy, FsIO, FsNotFound
from shfs.coord_pve import PveCoordinator, read_members
from shfs.fs import FileSystem
from shfs.fsck import fsck

UUID = "12345678-1234-5678-1234-567812345678"
NODES = ("pve1", "pve2", "pve3")


class FakePve:
    """ A directory that looks like /etc/pve to the PveCoordinator. """

    def __init__(self, root: str) -> None:
        self.root = root
        self.online = {n: True for n in NODES}
        self.quorate = True
        os.makedirs(os.path.join(root, "priv", "lock"))
        self.write()

    def write(self) -> None:
        data = {"nodename": NODES[0], "version": 5,
                "cluster": {"name": "lab", "version": 3, "nodes": len(NODES),
                            "quorate": int(self.quorate)},
                "nodelist": {n: {"id": i + 1, "online": int(up), "ip": f"10.0.0.{i + 1}"}
                             for i, (n, up) in enumerate(self.online.items())}}
        with open(os.path.join(self.root, ".members.tmp"), "w") as f:
            json.dump(data, f)
        os.rename(os.path.join(self.root, ".members.tmp"), os.path.join(self.root, ".members"))

    def set(self, *, quorate: bool | None = None, **online: bool) -> None:
        if quorate is not None:
            self.quorate = quorate
        self.online.update(online)
        self.write()

    def lock_file(self, ino: int) -> dict | None:
        try:
            with open(os.path.join(self.root, "priv", "shfs", UUID, "locks", f"{ino}.json")) as f:
                return json.load(f)
        except FileNotFoundError:
            return None

    def meta_held(self) -> bool:
        return os.path.isdir(os.path.join(self.root, "priv", "lock", f"shfs-{UUID}-meta"))


@pytest.fixture
def pve(tmp_path) -> FakePve:
    return FakePve(str(tmp_path / "etc-pve"))


@pytest.fixture
def coords(pve):
    made: list[PveCoordinator] = []

    def make(node: str, **kw) -> PveCoordinator:
        kw.setdefault("quorum_poll", 0.1)
        kw.setdefault("meta_lock_retry", 0.05)
        c = PveCoordinator(UUID, root=pve.root, node=node, **kw)
        c.start()
        made.append(c)
        return c

    yield make
    for c in made:
        c.stop()


def test_read_members(pve):
    pve.set(pve2=False)
    m = read_members(os.path.join(pve.root, ".members"))
    assert m.nodename == "pve1" and m.quorate
    assert m.online == {"pve1": True, "pve2": False, "pve3": True}


def test_host_id_is_node_name(pve):
    c = PveCoordinator(UUID, root=pve.root)
    assert c.host_id == "pve1"


def test_mount_refused_without_quorum(pve):
    pve.set(quorate=False)
    with pytest.raises(FsIO):
        PveCoordinator(UUID, root=pve.root).start()


def test_register_and_second_daemon_on_same_node(coords, pve):
    coords("pve1")
    info = json.load(open(os.path.join(pve.root, "priv", "shfs", UUID, "mounts", "pve1.json")))
    assert info["pid"] == os.getpid()
    with pytest.raises(FsBusy):
        coords("pve1")


def test_mount_file_of_dead_daemon_is_ignored(pve):
    code = textwrap.dedent(f"""
        from shfs.coord_pve import PveCoordinator
        c = PveCoordinator({UUID!r}, root={pve.root!r}, node="pve1")
        c.start()
        c.lock_file(9, "w")
        print("LOCKED", flush=True)
        import time; time.sleep(60)
    """)
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "LOCKED"
    p.kill()
    p.wait()
    assert pve.lock_file(9)["writer"] == "pve1"
    # The node comes back after a crash. The old daemon is dead, so the mount works,
    # and registering removes the entry that the old daemon left behind.
    c = PveCoordinator(UUID, root=pve.root, node="pve1")
    c.start()
    try:
        assert pve.lock_file(9) is None
    finally:
        c.stop()


def test_meta_lock_is_exclusive(coords, pve):
    a, b = coords("pve1"), coords("pve2", meta_lock_timeout=0.5)
    with a.meta_lock():
        assert pve.meta_held()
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
    assert not pve.meta_held()


def test_meta_lock_is_not_reentrant(coords):
    a = coords("pve1")
    with a.meta_lock():
        with pytest.raises(RuntimeError):
            with a.meta_lock():
                pass


def test_file_lock_rules(coords, pve):
    a, b = coords("pve1"), coords("pve2")
    a.lock_file(1, "r")
    b.lock_file(1, "r")
    assert pve.lock_file(1)["readers"] == {"pve1": 1, "pve2": 1}
    with pytest.raises(FsBusy):
        a.lock_file(1, "w")  # pve2 holds a reader lock.
    assert pve.lock_file(1)["writer"] is None
    a.unlock_file(1, "r")
    b.unlock_file(1, "r")
    assert pve.lock_file(1) is None  # The last entry is gone, and so is the file.
    b.lock_file(1, "w")
    with pytest.raises(FsBusy):
        a.lock_file(1, "r")
    with pytest.raises(FsBusy):
        a.lock_file(1, "w")
    b.unlock_file(1, "w")
    a.lock_file(1, "w")
    assert pve.lock_file(1)["writer"] == "pve1"


def test_upgrade_reader_to_writer(coords, pve):
    a = coords("pve1")
    a.lock_file(1, "r")
    a.lock_file(1, "w")  # Our own reader entry does not conflict.
    a.unlock_file(1, "r")
    assert pve.lock_file(1)["writer"] == "pve1"
    assert pve.lock_file(1)["readers"] == {}
    a.unlock_file(1, "w")
    assert pve.lock_file(1) is None


def test_reader_count(coords, pve):
    a = coords("pve1")
    a.lock_file(2, "r")
    a.set_reader_count(2, 3)
    assert pve.lock_file(2)["readers"] == {"pve1": 3}


def test_unlock_does_not_delete_foreign_entry(coords, pve):
    a, b = coords("pve1"), coords("pve2")
    a.lock_file(5, "w")
    a._held.clear()  # a forgets its lock, as it does after registering again.
    a.unlock_file(5, "w")
    assert pve.lock_file(5)["writer"] == "pve1"
    with pytest.raises(FsBusy):
        b.lock_file(5, "w")


def test_generation(coords, pve):
    a, b = coords("pve1"), coords("pve2")
    a.lock_file(7, "w", generation=3)
    assert pve.lock_file(7)["generation"] == 3
    # A lock file with an older generation belongs to a deleted file and is overwritten.
    b.lock_file(7, "w", generation=4)
    assert pve.lock_file(7) == {"generation": 4, "writer": "pve2", "readers": {}}
    # a's unlock must not touch the lock of the new file.
    a.unlock_file(7, "w")
    assert pve.lock_file(7)["writer"] == "pve2"
    # A caller with an outdated lookup learns that its file is gone.
    with pytest.raises(FsNotFound):
        a.lock_file(7, "r", generation=3)


def test_offline_node_is_cleaned_up_after_grace(coords, pve):
    a, b = coords("pve1", offline_grace=1.0), coords("pve2")
    b.lock_file(9, "w")
    pve.set(pve2=False)
    time.sleep(0.3)
    with pytest.raises(FsBusy):
        a.lock_file(9, "w")  # Still within the grace period.
    time.sleep(1.0)
    a.lock_file(9, "w")
    assert pve.lock_file(9)["writer"] == "pve1"


def test_offline_time_does_not_count_without_quorum(coords, pve):
    a, b = coords("pve1", offline_grace=1.0, fence_after=0.5), coords("pve2", fence_after=60)
    b.lock_file(9, "w")
    # pve1 is cut off. Its .members shows the other nodes offline and no quorum.
    pve.set(quorate=False, pve2=False, pve3=False)
    time.sleep(1.5)
    assert a.is_fenced()
    pve.set(quorate=True, pve2=True, pve3=True)
    t0 = time.monotonic()
    while a.is_fenced():
        assert time.monotonic() - t0 < 5
        time.sleep(0.1)
    # pve2 was online all along, so its lock must survive.
    with pytest.raises(FsBusy):
        a.lock_file(9, "w")


def test_sweep_cleans_files_nobody_opens(coords, pve):
    a, b = coords("pve1", offline_grace=0.5), coords("pve2")
    b.lock_file(11, "r")
    pve.set(pve2=False)
    time.sleep(0.3)
    a.sweep()
    assert pve.lock_file(11) is not None
    time.sleep(0.5)
    a.sweep()
    assert pve.lock_file(11) is None


def test_self_fencing_and_reregister(coords, pve):
    a = coords("pve1", fence_after=0.5)
    epoch = a.epoch
    a.lock_file(3, "w")
    pve.set(quorate=False)
    t0 = time.monotonic()
    while not a.is_fenced():
        assert time.monotonic() - t0 < 2
        time.sleep(0.05)
    with pytest.raises(FsIO):
        a.check()
    with pytest.raises(FsIO):
        a.lock_file(4, "w")
    pve.set(quorate=True)
    t0 = time.monotonic()
    while a.is_fenced():
        assert time.monotonic() - t0 < 5
        time.sleep(0.1)
    assert a.epoch == epoch + 1
    with pytest.raises(FsIO):
        a.check(epoch)  # Handles from before the fencing stay unusable.
    a.check(a.epoch)
    # Registering again removed the entry from before the fencing.
    assert pve.lock_file(3) is None


def test_meta_lock_time_guard(coords, pve, image):
    a = coords("pve1", meta_lock_max_hold=0.3)
    with BlockDevice(image) as dev:
        fs = FileSystem(dev, a)
        fs.mount()
        fh = fs.create("vm.raw")
        fs.release(fh)
        with a.meta_lock():
            a.check_meta_lock()
            time.sleep(0.4)
            with pytest.raises(FsAgain):
                a.check_meta_lock()
        a.check_meta_lock()  # Without the meta lock, there is nothing to check.
        # The journal calls the guard before committing, so a slow allocation is aborted.
        orig = fs.dev.zero_extent
        fs.dev.zero_extent = lambda ext: (time.sleep(0.4), orig(ext))
        fh = fs.open("vm.raw", os.O_RDWR)
        with pytest.raises(FsAgain):
            fs.write(fh, 0, b"x")
        assert fs.lookup("vm.raw").allocated_extents() == []
        fs.dev.zero_extent = orig
        fs.write(fh, 0, b"x")
        fs.release(fh)
        assert not pve.meta_held()
    assert fsck(image).clean


def test_filesystem_with_two_pve_hosts(coords, pve, image):
    devs = [BlockDevice(image), BlockDevice(image)]
    try:
        a, b = FileSystem(devs[0], coords("pve1")), FileSystem(devs[1], coords("pve2"))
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
        # The slot is reused with a higher generation, and the old lock file, if any,
        # does not get in the way.
        fh = b.create("vm2.raw")
        b.release(fh)
        a.release(a.open("vm2.raw", os.O_RDWR))
    finally:
        for d in devs:
            d.close()
    assert fsck(image).clean


def test_online_fsck_next_to_running_daemon(coords, pve, image):
    a = coords("pve1")
    a.lock_file(1, "w")
    # fsck runs on the same node, so it has the same node name. It must neither be
    # refused as a second daemon nor remove the daemon's lock entries.
    assert fsck(image, pve_root=pve.root).clean
    assert pve.lock_file(1)["writer"] == "pve1"
    assert not pve.meta_held()
