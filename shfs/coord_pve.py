"""PveCoordinator: coordination through /etc/pve on a Proxmox VE cluster, without etcd.

Every PVE node mounts the cluster file system pmxcfs at /etc/pve. Corosync keeps its
contents in sync, and pmxcfs offers three things that can replace etcd for SHFS:

* A directory created below /etc/pve/priv/lock/ is a cluster-wide lock. mkdir succeeds
  on exactly one node. pmxcfs expires such a lock after 120 seconds, and setting the
  directory's times to 0 with utime asks pmxcfs to check for expired locks right away.
  PVE's own cfs_lock works this way, and PVE never holds such a lock longer than 60 s.
* Without quorum, /etc/pve turns read-only and no lock can be created anymore. The
  quorum of the PVE cluster thus prevents split brain, like the Raft majority in etcd.
* /etc/pve/.members says whether the cluster is quorate and which nodes are online.
  This replaces the host registry and the lease timeout of the etcd variant.

etcd attaches every lock to a lease, and deletes the locks of a crashed host when its
lease expires. pmxcfs has nothing like that. So the file locks are small JSON files,
which are only changed while holding the meta lock, and the hosts clean up the entries
of nodes that have gone offline themselves, after a grace period. Since the meta lock
serializes all changes, the lock rules are a simple read, check and write.

Layout, with <uuid> being the file system UUID from the superblock:

    /etc/pve/priv/lock/shfs-<uuid>-meta/   the meta lock, exists only while held
    /etc/pve/priv/shfs/<uuid>/
        mounts/<node>.json                 who has mounted: node, PID, mount time
        locks/<ino>.json                   the file lock of an inode

A lock file looks like {"generation": 7, "writer": "pve2", "readers": {}}, or with
readers like {"generation": 7, "writer": null, "readers": {"pve1": 2, "pve3": 1}}. The
reader count is the number of handles the node has open, for information only.

The paths come in as parameters, so the tests run the class on an ordinary directory.
mkdir is just as exclusive there, only the 120 second expiry is missing.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from .common import FsAgain, FsBusy, FsCorrupt, FsError, FsIO, FsNotFound, host_logger
from .coord import META_LOCK_TIMEOUT, LockMode

PVE_ROOT = "/etc/pve"
QUORUM_POLL = 1.0
# A node that has lost quorum stops writing once its last quorate observation of
# .members is 4 seconds old. Corosync notices a partition within a few seconds, so this
# is the time the node needs to notice on its own.
FENCE_AFTER = 4.0
# Other nodes clean up the lock entries of a node only after it has been offline for 30
# seconds without interruption. By then, the node has fenced itself long ago, because it
# lost quorum when it went offline. Like the fencing gap of the etcd variant, this
# relies on the node actually stopping, see the spec.
OFFLINE_GRACE = 30.0
META_LOCK_RETRY = 1.0
# pmxcfs expires the meta lock after 120 seconds. If we were still writing to the journal
# by then, another node could take the lock and write to the journal at the same time.
# So we do not start a commit once we have held the lock for 45 seconds. That leaves 75
# seconds to finish a transaction that has started, which takes milliseconds normally.
META_LOCK_MAX_HOLD = 45.0
META_LOCK_EXPIRY = 120.0
SWEEP_INTERVAL = 60.0


# --- Helpers ----------------------------------------------------------------


@dataclass
class Members:
    """ The parts of /etc/pve/.members that SHFS uses. """

    nodename: str
    quorate: bool
    online: dict[str, bool] = field(default_factory=dict)


def read_members(path: str) -> Members:
    """ Read .members. Raises OSError or ValueError if the file is missing or broken.

        The file looks like this on a cluster:

            {"nodename": "pve1", "version": 5,
             "cluster": {"name": "lab", "version": 3, "nodes": 3, "quorate": 1},
             "nodelist": {"pve1": {"id": 1, "online": 1, "ip": "10.0.0.1"}, ...}}

        A node that is not part of a cluster has no "cluster" key. We count that as not
        quorate, because the spec requires a cluster that has a meaningful quorum.
    """
    with open(path) as f:
        data = json.load(f)
    cluster = data.get("cluster") or {}
    nodes = data.get("nodelist") or {}
    return Members(nodename=data["nodename"], quorate=bool(cluster.get("quorate", 0)),
                   online={n: bool(v.get("online", 0)) for n, v in nodes.items()})


def atomic_write_json(path: str, data: dict) -> None:
    """ Write `data` to `path` so that no reader ever sees a half written file.

        We write a temporary file in the same directory and rename it over the target.
        rename replaces the target in one step, and pmxcfs supports it, which is how PVE
        writes its own config files. The temporary name contains the host name and PID,
        so that two processes can never write to the same temporary file. We don't
        fsync, because pmxcfs has sent the write to the whole cluster when close returns.
    """
    d, name = os.path.split(path)
    tmp = os.path.join(d, f".{name}.tmp.{socket.gethostname()}.{os.getpid()}")
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.rename(tmp, path)


def _boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return ""


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# --- Quorum watcher ---------------------------------------------------------


class QuorumWatcher:
    """ Reads .members once per second and remembers what it saw.

        `last_quorate` is the monotonic time of the last observation with quorum. The
        coordinator compares it against FENCE_AFTER to decide whether to fence itself.
        If reading .members hangs, `last_quorate` stops advancing, and the comparison
        fences the host all the same.

        The watcher also tracks since when each node has been offline, which decides
        when the entries of that node count as orphaned. The time only counts while we
        see quorum ourselves without a gap. Without quorum, .members shows the other
        nodes as offline, although it is us who are cut off. If we counted that time,
        we would remove the locks of healthy nodes right after getting quorum back.
    """

    def __init__(self, path: str, log, interval: float = QUORUM_POLL,
                 fence_after: float = FENCE_AFTER) -> None:
        self.path = path
        self.log = log
        self.interval = interval
        self.fence_after = fence_after
        self.last_quorate = 0.0
        self._last_seen = 0.0
        self._online: set[str] = set()
        self._offline_since: dict[str, float] = {}
        self._mutex = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def observe(self) -> Members | None:
        """ Read .members once and update the state. Returns None if reading failed. """
        try:
            m = read_members(self.path)
        except (OSError, ValueError, KeyError) as e:
            self.log.warning("%s nicht lesbar: %s", self.path, e)
            self.forget_offline()
            return None
        now = time.monotonic()
        with self._mutex:
            if not m.quorate or now - self._last_seen > self.fence_after:
                # Either we are cut off, or this thread did not get to read .members for
                # a while. In both cases we cannot tell what happened to the other nodes
                # in the meantime, so their offline time starts over.
                self._offline_since.clear()
            self._last_seen = now
            if m.quorate:
                self.last_quorate = now
                self._online = {n for n, up in m.online.items() if up}
                for n in self._online:
                    self._offline_since.pop(n, None)
                for n, up in m.online.items():
                    if not up:
                        self._offline_since.setdefault(n, now)
        return m

    def forget_offline(self) -> None:
        with self._mutex:
            self._offline_since.clear()

    def offline_for(self, node: str) -> float:
        """ Return how many seconds `node` has been offline without interruption.

            A node that is not in .members at all, because it was removed from the
            cluster, counts as offline from the first time we ask about it.
        """
        now = time.monotonic()
        with self._mutex:
            if node in self._online:
                return 0.0
            return now - self._offline_since.setdefault(node, now)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="shfs-quorum", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.interval + 1)

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.observe()


# --- Coordinator ------------------------------------------------------------


class PveCoordinator:
    def __init__(self, fs_uuid: str, *, root: str = PVE_ROOT, node: str | None = None,
                 fence_after: float = FENCE_AFTER, offline_grace: float = OFFLINE_GRACE,
                 meta_lock_timeout: float = META_LOCK_TIMEOUT,
                 meta_lock_retry: float = META_LOCK_RETRY,
                 meta_lock_max_hold: float = META_LOCK_MAX_HOLD,
                 meta_lock_expiry: float = META_LOCK_EXPIRY,
                 quorum_poll: float = QUORUM_POLL,
                 sweep_interval: float = SWEEP_INTERVAL) -> None:
        """ Prepare the coordinator. Reads .members to find out the node name.

            The host_id is the name of the PVE node, because that is the name .members
            uses to say whether a node is online. `node` overrides it, which only the
            tests need, so that several coordinators can share one simulated /etc/pve.
        """
        self.members_path = os.path.join(root, ".members")
        self.host_id = node or read_members(self.members_path).nodename
        if "/" in self.host_id or not self.host_id:
            raise ValueError(f"ungültiger Node-Name {self.host_id!r}")
        self.lockdir = os.path.join(root, "priv", "lock", f"shfs-{fs_uuid}-meta")
        self.base = os.path.join(root, "priv", "shfs", fs_uuid)
        self.locks_dir = os.path.join(self.base, "locks")
        self.mounts_dir = os.path.join(self.base, "mounts")
        self.fence_after = fence_after
        self.offline_grace = offline_grace
        self.meta_lock_timeout = meta_lock_timeout
        self.meta_lock_retry = meta_lock_retry
        self.meta_lock_max_hold = meta_lock_max_hold
        self.meta_lock_expiry = meta_lock_expiry
        self.sweep_interval = sweep_interval
        self.log = host_logger("coord", self.host_id)
        self.watcher = QuorumWatcher(self.members_path, self.log, quorum_poll, fence_after)

        # Incremented whenever we register again after being fenced. fs.py refuses to use
        # files opened in an earlier epoch, because other nodes may have removed their
        # lock entries in the meantime.
        self.epoch = 0
        self._fenced = True
        self._registered = False
        self._state_lock = threading.Lock()
        # Identifies this process's entry in mounts/<node>.json, so that a second daemon
        # for the same file system on the same node can tell that the entry is not its own.
        self._mount_id = uuid.uuid4().hex
        # The inodes we hold a lock on, with the mode and the inode generation. unlock_file
        # only touches lock files that we have locked in the current epoch.
        self._held: dict[int, tuple[LockMode, int]] = {}

        # mkdir only keeps other nodes out of the meta lock. Threads of this process would
        # all see EEXIST and wait for each other's lock like for a foreign one, so they
        # queue up on this local lock first.
        self._local_meta = threading.Lock()
        self._meta_owner: int | None = None
        self._meta_since = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- Start and stop -------------------------------------------------------

    def start(self, register: bool = True) -> None:
        """ Check quorum, register this node, and start the background threads.

            Registering removes entries that this node left behind in the lock files
            when it crashed or was fenced, and writes mounts/<node>.json. fsck passes
            register=False. It only needs the meta lock, and must not touch the entries
            of a daemon that is running on the same node.
        """
        # The watcher has to run before we register. Registering may wait up to 30
        # seconds for the meta lock, and checks quorum before every attempt. Without
        # fresh observations, that check would fail after 4 seconds.
        self.watcher.observe()
        self.watcher.start()
        try:
            if register:
                self._register()
            else:
                self._require_quorum()
                with self._state_lock:
                    self.epoch += 1
                    self._fenced = False
        except BaseException:
            self.watcher.stop()
            raise
        if register:
            self._thread = threading.Thread(target=self._maintenance_loop,
                                            name="shfs-pve-maint", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """ Remove our entries and the mount file on a clean unmount.

            fs.unmount() has released all handles before, which removed the lock
            entries one by one. We go over all lock files once more for entries whose
            release failed, so that other nodes don't have to wait for the grace period.
        """
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.meta_lock_timeout + 2)
        if self._registered and not self.is_fenced():
            try:
                with self.meta_lock():
                    self._purge_own()
                    os.unlink(self._mount_file())
                self.log.info("abgemeldet, %s entfernt", self._mount_file())
            except (FsError, OSError) as e:
                self.log.warning("abmelden fehlgeschlagen: %s", e)
        self.watcher.stop()

    def _mount_file(self) -> str:
        return os.path.join(self.mounts_dir, f"{self.host_id}.json")

    def _register(self) -> None:
        self._require_quorum()
        os.makedirs(os.path.dirname(self.lockdir), exist_ok=True)
        with self._meta_lock(self._require_quorum):
            os.makedirs(self.locks_dir, exist_ok=True)
            os.makedirs(self.mounts_dir, exist_ok=True)
            self._refuse_second_daemon()
            purged = self._purge_own()
            atomic_write_json(self._mount_file(), {
                "node": self.host_id, "hostname": socket.gethostname(), "pid": os.getpid(),
                "boot_id": _boot_id(), "mount_id": self._mount_id, "mount_time": time.time()})
        # Offline times that were counted before we got here may include time in which
        # we had no quorum ourselves, see QuorumWatcher.
        self.watcher.forget_offline()
        with self._state_lock:
            self.epoch += 1
            self._held.clear()
            self._registered = True
            self._fenced = False
        self.log.info("registriert, epoch %d, alte eigene Einträge entfernt: %s",
                      self.epoch, purged or "keine")

    def _refuse_second_daemon(self) -> None:
        """ Raise FsBusy if another daemon on this node has this file system mounted.

            Both daemons would use the same node name in the lock files, and each would
            release the other's locks. The mount file of a daemon that crashed stays
            behind, so we only refuse if it was written in the current boot by a process
            that is still alive.
        """
        try:
            with open(self._mount_file()) as f:
                info = json.load(f)
        except (OSError, ValueError):
            return
        if (info.get("mount_id") != self._mount_id and info.get("boot_id") == _boot_id()
                and _pid_alive(int(info.get("pid", 0)))):
            raise FsBusy(f"{self.host_id} hat das Dateisystem schon gemountet (PID "
                         f"{info.get('pid')}). Falls das nicht stimmt: "
                         f"{self._mount_file()} löschen")

    def _maintenance_loop(self) -> None:
        """ Register again after fencing, and clean up orphaned entries once a minute.

            This runs in its own thread, separate from the QuorumWatcher, because both
            jobs may wait up to 30 seconds for the meta lock. If the watcher waited that
            long, it would stop observing quorum, and we would fence ourselves for that.
        """
        last_sweep = time.monotonic()
        while not self._stop.wait(1.0):
            if self.is_fenced():
                if self._quorate():
                    try:
                        self._register()
                        self.log.warning("nach Fencing neu registriert, neue open() gehen wieder")
                    except (FsError, OSError) as e:
                        self.log.debug("neu registrieren fehlgeschlagen: %s", e)
                continue
            if time.monotonic() - last_sweep >= self.sweep_interval:
                last_sweep = time.monotonic()
                try:
                    self.sweep()
                except (FsError, OSError) as e:
                    self.log.warning("Aufräumen fehlgeschlagen: %s", e)

    # --- Fencing ------------------------------------------------------------

    def _quorate(self) -> bool:
        return time.monotonic() - self.watcher.last_quorate <= self.fence_after

    def _require_quorum(self) -> None:
        if not self._quorate():
            raise FsIO("Cluster ist nicht quorate")

    def _fence(self, reason: str) -> None:
        with self._state_lock:
            if self._fenced:
                return
            self._fenced = True
        # There is nothing to give back, unlike the etcd lease. /etc/pve is read-only
        # for us now. The other nodes remove our entries after the grace period, or we
        # do it ourselves when we register again.
        self.log.error("FENCED: %s. Alle Handles liefern ab jetzt EIO.", reason)

    def is_fenced(self) -> bool:
        """ Return whether this host has to stop writing, and fence it if it is overdue.

            Like in the EtcdCoordinator, every caller compares the time of the last
            quorate observation on its own. The watcher thread may hang in a read of
            /etc/pve, and then it would not fence us in time.
        """
        if not self._fenced and not self._quorate():
            self._fence(f"seit {self.fence_after:.0f} s kein Quorum gesehen")
        return self._fenced

    def check(self, epoch: int | None = None) -> None:
        """ Raise FsIO if this host must not access the LUN.

            This only compares timestamps and does not read /etc/pve, so fs.py can call
            it before every write.
        """
        if self.is_fenced():
            raise FsIO("host ist gefenced (kein Quorum)")
        if epoch is not None and epoch != self.epoch:
            raise FsIO("Handle stammt aus der Zeit vor dem Fencing")

    # --- Meta lock ------------------------------------------------------------

    def check_meta_lock(self) -> None:
        """ Raise FsAgain if we have held the meta lock for META_LOCK_MAX_HOLD or longer.

            The journal calls this before every commit. The exception aborts the
            transaction, and leaving the `with` block releases the meta lock. Without
            this check, a slow operation could still be writing to the journal when
            pmxcfs expires our lock, and another node starts writing to it as well.
        """
        if self._meta_owner != threading.get_ident():
            return
        held = time.monotonic() - self._meta_since
        if held >= self.meta_lock_max_hold:
            self.log.error("meta-lock: seit %.0f s gehalten, Transaktion abgebrochen", held)
            raise FsAgain(f"meta-lock seit {held:.0f} s gehalten, mehr als "
                          f"{self.meta_lock_max_hold:.0f} s erlaubt")

    @contextmanager
    def meta_lock(self) -> Iterator[None]:
        """ Hold the global meta lock for the duration of the `with` block. """
        with self._meta_lock(self.check):
            yield

    @contextmanager
    def _meta_lock(self, check: Callable[[], None]) -> Iterator[None]:
        """ Acquire the meta lock like PVE's cfs_lock does.

            We try to create the lock directory. If it exists, another node holds the
            lock, or a node crashed while holding it. We set the directory's times to 0,
            which asks pmxcfs to remove the lock if it has expired, and retry after a
            second. After META_LOCK_TIMEOUT we give up with FsAgain.

            `check` runs before every attempt. It is self.check for normal use, and only
            the quorum check while registering, because we are still fenced then.
        """
        if self._meta_owner == threading.get_ident():
            # The lock directory exists already, and it is ours. Waiting for it would
            # wait for ourselves until the timeout.
            raise RuntimeError("meta-lock ist nicht reentrant")
        deadline = time.monotonic() + self.meta_lock_timeout
        if not self._local_meta.acquire(timeout=self.meta_lock_timeout):
            raise FsAgain(f"meta-lock: Timeout nach {self.meta_lock_timeout:.0f} s")
        try:
            waited = False
            while True:
                check()
                try:
                    os.mkdir(self.lockdir)
                    break
                except FileExistsError:
                    pass
                except OSError as e:
                    # pmxcfs refuses the mkdir if we have lost quorum.
                    raise FsIO(f"meta-lock: {e}") from e
                if time.monotonic() > deadline:
                    raise FsAgain(f"meta-lock: Timeout nach {self.meta_lock_timeout:.0f} s")
                if not waited:
                    self.log.info("meta-lock: belegt, warte")
                    waited = True
                try:
                    os.utime(self.lockdir, (0, 0))
                except OSError:
                    pass  # The holder released the lock in between, so the next mkdir may work.
                time.sleep(self.meta_lock_retry)
            self._meta_since = time.monotonic()
            self._meta_owner = threading.get_ident()
            self.log.info("meta-lock: erhalten")
            try:
                yield
            finally:
                held = time.monotonic() - self._meta_since
                self._meta_owner = None
                self._release_meta(held)
        finally:
            self._local_meta.release()

    def _release_meta(self, held: float) -> None:
        if held >= self.meta_lock_expiry:
            # pmxcfs has expired our lock, so another node may hold it by now, using the
            # very same directory name. Removing the directory would release that node's
            # lock, so we leave it alone.
            self.log.error("meta-lock: %.0f s gehalten, verfallen, nicht entfernt", held)
            return
        try:
            os.rmdir(self.lockdir)
        except OSError as e:
            # The directory stays until pmxcfs expires it after 120 seconds. That blocks
            # the other nodes for a while, but does no harm.
            self.log.warning("meta-lock: nicht entfernt: %s", e)
            return
        self.log.info("meta-lock: freigegeben nach %.1f s", held)

    # --- Lock files -----------------------------------------------------------

    def _lock_path(self, ino: int) -> str:
        return os.path.join(self.locks_dir, f"{ino}.json")

    def _read_lock(self, path: str) -> dict | None:
        try:
            with open(path) as f:
                state = json.load(f)
        except FileNotFoundError:
            return None
        except ValueError as e:
            # Every node reads this file. Guessing what a damaged lock file meant could
            # hand out a lock twice, so we refuse to open the file until someone looks.
            raise FsCorrupt(f"{path}: kein gültiges JSON: {e}") from e
        state.setdefault("writer", None)
        state.setdefault("readers", {})
        return state

    def _write_lock(self, path: str, state: dict) -> None:
        """ Write a lock file, or delete it if no writer and no reader is left. """
        if state["writer"] is None and not state["readers"]:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
        else:
            atomic_write_json(path, state)

    def _drop_orphans(self, ino: int, state: dict) -> bool:
        """ Remove the entries of nodes that have been offline longer than the grace period.

            Returns whether anything was removed. The caller holds the meta lock and
            writes the file.
        """
        nodes = set(state["readers"]) | ({state["writer"]} if state["writer"] else set())
        orphans = sorted(n for n in nodes if n != self.host_id
                         and self.watcher.offline_for(n) > self.offline_grace)
        for n in orphans:
            state["readers"].pop(n, None)
            if state["writer"] == n:
                state["writer"] = None
        if orphans:
            self.log.info("ino %d: verwaiste Einträge von %s entfernt", ino, orphans)
        return bool(orphans)

    def _purge_own(self) -> list[int]:
        """ Remove this node's entries from all lock files. The caller holds the meta lock.

            Entries can only be left behind if this node crashed or was fenced while it
            had files open. Those handles are gone, so none of the entries is valid.
        """
        purged = []
        for name in os.listdir(self.locks_dir):
            path = os.path.join(self.locks_dir, name)
            if name.startswith(".") and f".tmp.{socket.gethostname()}." in name:
                # A temporary file of ours that a crash left behind before the rename.
                os.unlink(path)
                continue
            if not name.endswith(".json"):
                continue
            state = self._read_lock(path)
            if state is None:
                continue
            mine = state["writer"] == self.host_id or self.host_id in state["readers"]
            if mine:
                state["readers"].pop(self.host_id, None)
                if state["writer"] == self.host_id:
                    state["writer"] = None
                self._write_lock(path, state)
                purged.append(int(name.removesuffix(".json")))
        return sorted(purged)

    def sweep(self) -> None:
        """ Remove orphaned entries from all lock files.

            lock_file() cleans up the lock file it touches anyway, so this is only for
            files that nobody opens. It reads the lock files without the meta lock
            first, which is safe because they are replaced by rename. Only if one of
            them has an orphaned entry, it takes the meta lock and cleans up.
        """
        def has_orphans(state: dict | None) -> bool:
            if state is None:
                return False
            nodes = set(state["readers"]) | ({state["writer"]} if state["writer"] else set())
            return any(n != self.host_id and self.watcher.offline_for(n) > self.offline_grace
                       for n in nodes)

        names = [n for n in os.listdir(self.locks_dir)
                 if n.endswith(".json") and not n.startswith(".")]
        todo = [n for n in names if has_orphans(self._read_lock(os.path.join(self.locks_dir, n)))]
        if not todo:
            return
        with self.meta_lock():
            for name in todo:
                path = os.path.join(self.locks_dir, name)
                state = self._read_lock(path)
                if state is not None and self._drop_orphans(int(name.removesuffix(".json")), state):
                    self._write_lock(path, state)

    # --- File locks -----------------------------------------------------------

    def lock_file(self, ino: int, mode: LockMode, count: int = 1, generation: int = 0) -> None:
        """ Acquire a reader ("r") or writer ("w") lock on inode `ino`.

            Under the meta lock we read the lock file, drop orphaned entries, apply the
            rules and write the file back. A reader needs that there is no writer. A
            writer needs that there is neither a writer nor a reader on another node.
            Like the etcd variant, this does not wait, and raises FsBusy on a conflict.

            `generation` is the generation of the inode the caller looked up. Deleting a
            file does not remove its lock file, so the slot may have a lock file of an
            older file. Such a file has a lower generation, and we overwrite it. A higher
            generation means that the file the caller looked up has been deleted, and a
            new file uses the slot. Then we raise FsNotFound, because applying the rules
            to the new file's entries and later deleting them in unlock_file would
            release the new file's lock.
        """
        self.check()
        path = self._lock_path(ino)
        try:
            with self.meta_lock():
                state = self._read_lock(path)
                if state is not None and state.get("generation", 0) > generation:
                    raise FsNotFound(f"ino {ino} gen {generation} gibt es nicht mehr")
                if state is None or state.get("generation", 0) < generation:
                    state = {"generation": generation, "writer": None, "readers": {}}
                changed = self._drop_orphans(ino, state)
                others = sorted(n for n in state["readers"] if n != self.host_id)
                if state["writer"] is not None:
                    busy = f"Writer ist {state['writer']}"
                elif mode == "w" and others:
                    busy = f"Reader auf {others}"
                else:
                    busy = ""
                if busy:
                    if changed:
                        self._write_lock(path, state)
                    self.log.info("lock %s ino=%d: EBUSY, %s", mode, ino, busy)
                    raise FsBusy(f"ino {ino}: {busy}")
                if mode == "r":
                    state["readers"][self.host_id] = count
                else:
                    state["writer"] = self.host_id
                self._write_lock(path, state)
                self._held[ino] = (mode, generation)
        except OSError as e:
            raise FsIO(f"{path}: {e}") from e
        self.log.info("lock %s ino=%d: erhalten", mode, ino)

    def _change_own(self, ino: int, what: str, change: Callable[[dict], None]) -> None:
        """ Apply `change` to our entry in the lock file of `ino`, under the meta lock.

            Does nothing if we don't hold a lock on `ino` in this epoch, or if the lock
            file now belongs to another generation. Errors are only logged. The entry
            then stays until we register again, or until other nodes clean it up after
            we went offline. That blocks the file, but does no harm.
        """
        held = self._held.get(ino)
        if held is None:
            return
        if self.is_fenced():
            self.log.warning("%s ino=%d: gefenced, Eintrag bleibt stehen", what, ino)
            return
        path = self._lock_path(ino)
        try:
            with self.meta_lock():
                state = self._read_lock(path)
                if state is None or state.get("generation", 0) != held[1]:
                    self.log.warning("%s ino=%d: Lock-Datei gehört nicht mehr zu uns", what, ino)
                    return
                change(state)
                self._write_lock(path, state)
        except (FsError, OSError) as e:
            self.log.warning("%s ino=%d fehlgeschlagen: %s", what, ino, e)

    def set_reader_count(self, ino: int, count: int) -> None:
        """ Store the number of local handles in our reader entry, for information only. """
        def change(state: dict) -> None:
            if self.host_id in state["readers"]:
                state["readers"][self.host_id] = count
        held = self._held.get(ino)
        if held is not None and held[0] == "r":
            self._change_own(ino, "reader count", change)

    def unlock_file(self, ino: int, mode: LockMode) -> None:
        def change(state: dict) -> None:
            if mode == "r":
                state["readers"].pop(self.host_id, None)
            elif state["writer"] == self.host_id:
                state["writer"] = None
        self._change_own(ino, "unlock", change)
        # During an upgrade from reader to writer, lock_file() has already replaced our
        # entry with ("w", generation) when the reader lock is released. Forgetting the
        # entry then would make the later unlock of the writer lock a no-op, and the
        # writer entry would block the file on all nodes until our next registration.
        held = self._held.get(ino)
        if held is not None and held[0] == mode:
            del self._held[ino]
            self.log.info("unlock %s ino=%d", mode, ino)
