"""Coordination between hosts: leases, the meta lock, file locks and fencing.

The disk holds all data and metadata, but it cannot tell a host whether another host
is in the middle of changing something. etcd answers that question. It stores who
holds which lock, and nothing else, so if etcd is lost, the file system on disk is
still complete.

Every lock key is attached to the host's etcd lease. A lease is a timer in etcd. The
host has to refresh it every few seconds, and if the host crashes or loses its network
connection, etcd deletes the lease after its TTL of 10 seconds, together with every key
attached to it. This is how the locks of a crashed host get released without anyone
having to clean up after it.

There are two implementations with the same interface. They don't share a base class,
the file system just calls the same methods on either of them:

* EtcdCoordinator talks to the JSON HTTP gateway of etcd v3 using requests. Keys and
  values are base64 encoded there. Where a client would normally watch a key for
  changes, we poll instead, which keeps the client small.
* LocalCoordinator keeps everything in memory. Several instances that share one
  LocalLockTable simulate several hosts within a single process, for the tests.

Key layout below /shfs/<fs_uuid>/, where every key is attached to the host's lease:

    hosts/<host_id>               hostname, PID and mount time, for information only
    meta-lock                     host_id of the holder
    files/<ino>/writer            host_id of the writer
    files/<ino>/readers/<host_id> number of handles the reader has open

Locks belong to hosts. fs.py counts the handles within a host, and only asks the
coordinator for a lock when a host opens its first handle for a file.
"""

from __future__ import annotations

import base64
import json
import os
import random
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Literal

import requests

from .common import FsAgain, FsBusy, FsIO, host_logger

LockMode = Literal["r", "w"]

LEASE_TTL = 10.0
KEEPALIVE_INTERVAL = 3.0
# A host stops writing once it has gone 7 seconds without a successful keepalive. etcd
# expires the lease after 10 seconds, so the 3 second gap gives the host time to notice
# before another host can take over its locks. Since the 7 seconds are measured by the
# host's clock and the 10 seconds by etcd's, this is not a guarantee. The spec calls
# this the fencing gap.
FENCE_AFTER = LEASE_TTL - 3.0
META_LOCK_TIMEOUT = 30.0
# Hosts that wait for the meta lock retry after a random delay in this range, so that
# they do not all retry at the same moment.
META_LOCK_RETRY = (0.100, 0.200)


# --- etcd client ------------------------------------------------------------


def _b64(s: str | bytes) -> str:
    if isinstance(s, str):
        s = s.encode()
    return base64.b64encode(s).decode()


def _unb64(s: str) -> str:
    return base64.b64decode(s).decode()


def prefix_end(prefix: str) -> str:
    """ Return the range_end that makes an etcd range query match all keys with `prefix`.

        etcd returns all keys from key up to, but not including, range_end. Incrementing
        the last byte of the prefix gives the first key that no longer has that prefix.
    """
    raw = bytearray(prefix.encode())
    raw[-1] += 1
    return raw.decode()


@dataclass
class KeyValue:
    key: str
    value: str
    create_revision: int
    lease: int


class EtcdClient:
    """ The few calls of the etcd v3 JSON API that SHFS needs. """

    def __init__(self, endpoint: str, timeout: float = 5.0) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        # Ignore HTTP_PROXY and friends. A proxy between us and etcd would add another
        # place where requests can hang, and lease timing depends on fast answers.
        self.session.trust_env = False

    def _post(self, path: str, body: dict, timeout: float | None = None) -> dict:
        r = self.session.post(self.endpoint + path, data=json.dumps(body),
                              timeout=timeout or self.timeout)
        r.raise_for_status()
        return r.json()

    def lease_grant(self, ttl: float) -> int:
        return int(self._post("/v3/lease/grant", {"TTL": int(ttl)})["ID"])

    def lease_keepalive(self, lease: int, timeout: float | None = None) -> int:
        """ Refresh the lease. Returns its remaining TTL in seconds, or 0 if it has expired.

            etcd answers a keepalive for an expired lease with a response that has no
            TTL field, so a missing TTL means the lease is gone.
        """
        res = self._post("/v3/lease/keepalive", {"ID": str(lease)}, timeout)
        return int(res.get("result", {}).get("TTL", 0))

    def lease_revoke(self, lease: int, timeout: float | None = None) -> None:
        self._post("/v3/lease/revoke", {"ID": str(lease)}, timeout)

    def put(self, key: str, value: str, lease: int = 0) -> None:
        body: dict = {"key": _b64(key), "value": _b64(value)}
        if lease:
            body["lease"] = str(lease)
        self._post("/v3/kv/put", body)

    def range(self, key: str, range_end: str | None = None) -> list[KeyValue]:
        body = {"key": _b64(key)}
        if range_end is not None:
            body["range_end"] = _b64(range_end)
        res = self._post("/v3/kv/range", body)
        return [self._kv(kv) for kv in res.get("kvs", [])]

    def get(self, key: str) -> KeyValue | None:
        kvs = self.range(key)
        return kvs[0] if kvs else None

    def delete(self, key: str) -> int:
        return int(self._post("/v3/kv/deleterange", {"key": _b64(key)}).get("deleted", 0))

    def txn(self, compare: list[dict], success: list[dict],
            failure: list[dict] | None = None) -> tuple[bool, dict]:
        res = self._post("/v3/kv/txn",
                         {"compare": compare, "success": success, "failure": failure or []})
        return bool(res.get("succeeded", False)), res

    @staticmethod
    def _kv(kv: dict) -> KeyValue:
        return KeyValue(key=_unb64(kv["key"]), value=_unb64(kv.get("value", "")),
                        create_revision=int(kv.get("create_revision", 0)),
                        lease=int(kv.get("lease", 0)))

    # Building blocks for txn(). A transaction is a list of comparisons, a list of
    # operations to run if all comparisons succeed, and a list to run otherwise.
    # Comparing a key's create_revision to 0 checks that the key does not exist.
    @staticmethod
    def cmp_missing(key: str) -> dict:
        return {"key": _b64(key), "target": "CREATE", "result": "EQUAL", "create_revision": "0"}

    @staticmethod
    def cmp_created_at(key: str, revision: int) -> dict:
        return {"key": _b64(key), "target": "CREATE", "result": "EQUAL",
                "create_revision": str(revision)}

    @staticmethod
    def op_put(key: str, value: str, lease: int = 0) -> dict:
        req: dict = {"key": _b64(key), "value": _b64(value)}
        if lease:
            req["lease"] = str(lease)
        return {"requestPut": req}

    @staticmethod
    def op_delete(key: str) -> dict:
        return {"requestDeleteRange": {"key": _b64(key)}}


# --- etcd coordinator ---------------------------------------------------------


class EtcdCoordinator:
    def __init__(self, endpoint: str, fs_uuid: str, host_id: str, *,
                 ttl: float = LEASE_TTL, keepalive: float = KEEPALIVE_INTERVAL,
                 fence_after: float = FENCE_AFTER,
                 meta_lock_timeout: float = META_LOCK_TIMEOUT) -> None:
        if "/" in host_id or not host_id:
            raise ValueError(f"ungültige host_id {host_id!r}")
        self.etcd = EtcdClient(endpoint)
        self.prefix = f"/shfs/{fs_uuid}/"
        self.host_id = host_id
        self.ttl, self.keepalive_interval, self.fence_after = ttl, keepalive, fence_after
        self.meta_lock_timeout = meta_lock_timeout
        self.log = host_logger("coord", host_id)

        self.lease = 0
        # Incremented for every new lease. fs.py stores the epoch with every open file,
        # and refuses to use files whose epoch is outdated, because their locks were
        # attached to a lease that no longer exists.
        self.epoch = 0
        self._fenced = True
        self._last_ok = 0.0
        self._state_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # The create_revision of each lock key we hold. When we release a lock, we only
        # delete the key if its create_revision still matches, see _delete_own().
        self._revs: dict[str, int] = {}

    def _k(self, suffix: str) -> str:
        return self.prefix + suffix

    # --- Start and stop -------------------------------------------------------

    def start(self) -> None:
        # Two daemons with the same host_id would share one set of lock keys, and each
        # would release the other's locks. So we refuse to start if the host_id is taken.
        existing = self.etcd.get(self._k(f"hosts/{self.host_id}"))
        if existing is not None:
            raise FsBusy(f"host_id {self.host_id} ist schon registriert: {existing.value}")
        self._register()
        self._thread = threading.Thread(target=self._keepalive_loop, name="shfs-keepalive",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """ Revoke the lease on a clean unmount.

            Revoking deletes all keys attached to the lease right away. Other hosts can
            then open our files immediately, instead of waiting for the TTL to expire.
        """
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.keepalive_interval + 1)
        if self.lease:
            try:
                self.etcd.lease_revoke(self.lease, timeout=2)
                self.log.info("lease %x widerrufen", self.lease)
            except requests.RequestException as e:
                self.log.warning("lease %x nicht widerrufen: %s", self.lease, e)

    def _register(self) -> None:
        lease = self.etcd.lease_grant(self.ttl)
        info = json.dumps({"hostname": socket.gethostname(), "pid": os.getpid(),
                           "mount_time": time.time()})
        self.etcd.put(self._k(f"hosts/{self.host_id}"), info, lease)
        with self._state_lock:
            self.lease = lease
            self.epoch += 1
            self._revs.clear()
            self._last_ok = time.monotonic()
            self._fenced = False
        self.log.info("lease %x erhalten (TTL %ds), epoch %d, registriert",
                      lease, self.ttl, self.epoch)

    def _keepalive_loop(self) -> None:
        while not self._stop.wait(self.keepalive_interval if not self._fenced else 1.0):
            # While fenced, we try to get a new lease every second. Existing handles stay
            # dead because of the epoch, but new opens work again once this succeeds.
            if self.is_fenced():
                try:
                    self._register()
                    self.log.warning("nach Fencing neu registriert, neue open() gehen wieder")
                except requests.RequestException as e:
                    self.log.debug("neu registrieren fehlgeschlagen: %s", e)
                continue
            try:
                ttl = self.etcd.lease_keepalive(self.lease, timeout=2)
            except requests.RequestException as e:
                self.log.warning("keepalive fehlgeschlagen: %s", e)
                # is_fenced() fences us if the last successful keepalive is too old.
                self.is_fenced()
                continue
            if ttl <= 0:
                # etcd is reachable but has already expired the lease. This happens if
                # this process was paused or the network was down for longer than the
                # TTL, and the time-based check has not noticed yet.
                self._fence("lease ist in etcd abgelaufen")
            else:
                self._last_ok = time.monotonic()

    def _fence(self, reason: str) -> None:
        with self._state_lock:
            if self._fenced:
                return
            self._fenced = True
            old = self.lease
        self.log.error("FENCED: %s. Alle Handles liefern ab jetzt EIO.", reason)
        # The lease may still be alive in etcd, for instance if only the last few
        # keepalives failed. Revoking it releases our locks now instead of after the TTL.
        # If etcd is unreachable, this fails, and etcd expires the lease on its own.
        try:
            self.etcd.lease_revoke(old, timeout=1)
        except requests.RequestException:
            pass

    # --- Fencing ------------------------------------------------------------

    def is_fenced(self) -> bool:
        """ Return whether this host has to stop writing, and fence it if it is overdue.

            Besides reading the flag, this compares the time of the last successful
            keepalive against FENCE_AFTER. The keepalive thread may itself be stuck in a
            request to an unreachable etcd, so we cannot rely on it to set the flag in
            time. Every caller of check() performs this comparison on its own.
        """
        if not self._fenced and time.monotonic() - self._last_ok > self.fence_after:
            self._fence(f"{self.fence_after:.0f} s ohne erfolgreichen Keepalive")
        return self._fenced

    def check(self, epoch: int | None = None) -> None:
        """ Raise FsIO if this host must not access the LUN.

            fs.py calls this before every write to the LUN. It does not talk to etcd,
            it only compares local timestamps, so it is cheap enough to call that often.
            If `epoch` is given, it also fails for handles opened under an earlier lease.
        """
        if self.is_fenced():
            raise FsIO("host ist gefenced (Lease verloren)")
        if epoch is not None and epoch != self.epoch:
            raise FsIO("Handle stammt aus einer verlorenen Lease")

    # --- Meta lock ------------------------------------------------------------

    def check_meta_lock(self) -> None:
        """ Do nothing. The journal calls this before every commit.

            The etcd meta lock lives as long as our lease, however long we hold it, so
            there is no time limit to check. The PveCoordinator has one.
        """

    @contextmanager
    def meta_lock(self) -> Iterator[None]:
        """ Hold the global meta lock for the duration of the `with` block.

            We acquire it with a transaction that creates the key only if it does not
            exist yet. If another host holds it, we retry until META_LOCK_TIMEOUT and
            then raise FsAgain. The failure branch of the transaction reads the key, so
            we can log who is holding the lock.
        """
        key = self._k("meta-lock")
        deadline = time.monotonic() + self.meta_lock_timeout
        waited = False
        while True:
            self.check()
            try:
                ok, res = self.etcd.txn([self.etcd.cmp_missing(key)],
                                        [self.etcd.op_put(key, self.host_id, self.lease)],
                                        [{"requestRange": {"key": _b64(key)}}])
            except requests.RequestException as e:
                self.log.warning("meta-lock: etcd nicht erreichbar: %s", e)
                ok, res = False, {}
            if ok:
                # The revision of the transaction is the create_revision of the key we
                # just created. We need it to release the lock, see _delete_own().
                rev = int(res["header"]["revision"])
                break
            if time.monotonic() > deadline:
                raise FsAgain(f"meta-lock: Timeout nach {self.meta_lock_timeout:.0f} s")
            if not waited:
                holder = self._holder(res)
                self.log.info("meta-lock: belegt von %s, warte", holder)
                waited = True
            time.sleep(random.uniform(*META_LOCK_RETRY))
        self.log.info("meta-lock: erhalten (rev %d)", rev)
        try:
            yield
        finally:
            self._delete_own(key, rev)
            self.log.info("meta-lock: freigegeben")

    @staticmethod
    def _holder(res: dict) -> str:
        try:
            kvs = res["responses"][0]["response_range"]["kvs"]
            return _unb64(kvs[0]["value"])
        except (KeyError, IndexError):
            return "?"

    def _delete_own(self, key: str, rev: int) -> None:
        """ Delete `key`, but only if it is still the key we created at revision `rev`.

            If our lease expired while we held a lock, etcd deleted our key, and another
            host may have created the same key since. A plain delete would then remove
            that host's lock. Comparing the create_revision makes sure that we only ever
            delete the key we created ourselves.
        """
        try:
            self.etcd.txn([self.etcd.cmp_created_at(key, rev)], [self.etcd.op_delete(key)])
        except requests.RequestException as e:
            # If etcd is unreachable, the key stays until our lease expires. That blocks
            # other hosts for up to 10 seconds, but does no harm.
            self.log.warning("%s nicht gelöscht: %s", key, e)

    # --- File locks -----------------------------------------------------------

    def lock_file(self, ino: int, mode: LockMode, count: int = 1, generation: int = 0) -> None:
        """ Acquire a reader ("r") or writer ("w") lock on inode `ino`.

            This does not wait. If another host holds a conflicting lock, it raises
            FsBusy right away, and open() returns EBUSY to the caller.

            `generation` is the generation of the inode the caller looked up. The etcd
            keys don't need it. Keys of a deleted file are gone with the lock that
            protected the delete, so a new file in the same slot always starts without
            keys. The PveCoordinator does need it, see there.

            A reader creates its key only if there is no writer key, in a single
            transaction. A writer first creates the writer key if none exists, and then
            lists the reader keys. If it finds a reader from another host, it deletes
            the writer key again and gives up.
        """
        self.check()
        writer = self._k(f"files/{ino}/writer")
        readers = self._k(f"files/{ino}/readers/")
        try:
            if mode == "r":
                mine = readers + self.host_id
                ok, res = self.etcd.txn([self.etcd.cmp_missing(writer)],
                                        [self.etcd.op_put(mine, str(count), self.lease)])
                if not ok:
                    self.log.info("lock r ino=%d: EBUSY, es gibt einen Writer", ino)
                    raise FsBusy(f"ino {ino} ist zum Schreiben geöffnet")
                self._revs[mine] = int(res["header"]["revision"])
            else:
                ok, res = self.etcd.txn([self.etcd.cmp_missing(writer)],
                                        [self.etcd.op_put(writer, self.host_id, self.lease)],
                                        [{"requestRange": {"key": _b64(writer)}}])
                if not ok:
                    self.log.info("lock w ino=%d: EBUSY, Writer ist %s", ino, self._holder(res))
                    raise FsBusy(f"ino {ino} hat schon einen Writer")
                rev = int(res["header"]["revision"])
                # The writer key exists now. Why checking the readers afterwards is safe:
                # a reader that created its key before our writer key appears in the list
                # below. A reader that comes after our writer key fails its own condition
                # that no writer key exists. So no reader can slip through in between.
                others = [kv.key.removeprefix(readers)
                          for kv in self.etcd.range(readers, prefix_end(readers))
                          if kv.key.removeprefix(readers) != self.host_id]
                if others:
                    self._delete_own(writer, rev)
                    self.log.info("lock w ino=%d: EBUSY, Reader auf %s", ino, others)
                    raise FsBusy(f"ino {ino} ist auf {others} zum Lesen geöffnet")
                self._revs[writer] = rev
        except requests.RequestException as e:
            raise FsIO(f"etcd nicht erreichbar: {e}") from e
        self.log.info("lock %s ino=%d: erhalten", mode, ino)

    def set_reader_count(self, ino: int, count: int) -> None:
        """ Store the number of local handles in our reader key, for information only. """
        key = self._k(f"files/{ino}/readers/{self.host_id}")
        rev = self._revs.get(key)
        if rev is None:
            return
        try:
            self.etcd.txn([self.etcd.cmp_created_at(key, rev)],
                          [self.etcd.op_put(key, str(count), self.lease)])
        except requests.RequestException:
            pass

    def unlock_file(self, ino: int, mode: LockMode) -> None:
        if mode == "r":
            key = self._k(f"files/{ino}/readers/{self.host_id}")
        else:
            key = self._k(f"files/{ino}/writer")
        rev = self._revs.pop(key, None)
        if rev is not None:
            self._delete_own(key, rev)
            self.log.info("unlock %s ino=%d", mode, ino)


# --- In-memory coordinator for tests ------------------------------------------


@dataclass
class LocalLockTable:
    """ The state that several LocalCoordinators share, playing the part of etcd. """

    mutex: threading.Lock = field(default_factory=threading.Lock)
    meta_holder: str | None = None
    writers: dict[int, str] = field(default_factory=dict)
    readers: dict[int, dict[str, int]] = field(default_factory=dict)


class LocalCoordinator:
    def __init__(self, host_id: str = "local", table: LocalLockTable | None = None) -> None:
        self.host_id = host_id
        self.table = table or LocalLockTable()
        self.log = host_logger("coord", host_id)
        self.epoch = 1
        self.fenced = False

    def start(self) -> None:
        self.log.info("LocalCoordinator gestartet (keine Koordination mit anderen Hosts)")

    def stop(self) -> None:
        self.drop_all_locks()

    def drop_all_locks(self) -> None:
        """ Release all locks of this host at once, like an expiring etcd lease does. """
        t = self.table
        with t.mutex:
            if t.meta_holder == self.host_id:
                t.meta_holder = None
            for ino in [i for i, h in t.writers.items() if h == self.host_id]:
                del t.writers[ino]
            for rs in t.readers.values():
                rs.pop(self.host_id, None)

    def fence(self) -> None:
        """ Simulate losing the lease: stop writing and lose all locks. """
        self.fenced = True
        self.drop_all_locks()

    def reregister(self) -> None:
        self.fenced = False
        self.epoch += 1

    def is_fenced(self) -> bool:
        return self.fenced

    def check(self, epoch: int | None = None) -> None:
        if self.fenced:
            raise FsIO("host ist gefenced")
        if epoch is not None and epoch != self.epoch:
            raise FsIO("Handle stammt aus einer verlorenen Lease")

    def check_meta_lock(self) -> None:
        pass

    @contextmanager
    def meta_lock(self) -> Iterator[None]:
        deadline = time.monotonic() + META_LOCK_TIMEOUT
        while True:
            self.check()
            with self.table.mutex:
                if self.table.meta_holder is None:
                    self.table.meta_holder = self.host_id
                    break
            if time.monotonic() > deadline:
                raise FsAgain("meta-lock: Timeout")
            time.sleep(random.uniform(*META_LOCK_RETRY) / 10)
        self.log.info("meta-lock: erhalten")
        try:
            yield
        finally:
            with self.table.mutex:
                if self.table.meta_holder == self.host_id:
                    self.table.meta_holder = None
            self.log.info("meta-lock: freigegeben")

    def lock_file(self, ino: int, mode: LockMode, count: int = 1, generation: int = 0) -> None:
        self.check()
        t = self.table
        with t.mutex:
            if mode == "r":
                if ino in t.writers:
                    raise FsBusy(f"ino {ino} hat einen Writer ({t.writers[ino]})")
                t.readers.setdefault(ino, {})[self.host_id] = count
            else:
                if ino in t.writers:
                    raise FsBusy(f"ino {ino} hat schon einen Writer ({t.writers[ino]})")
                others = [h for h in t.readers.get(ino, {}) if h != self.host_id]
                if others:
                    raise FsBusy(f"ino {ino} ist auf {others} zum Lesen geöffnet")
                t.writers[ino] = self.host_id
        self.log.info("lock %s ino=%d: erhalten", mode, ino)

    def set_reader_count(self, ino: int, count: int) -> None:
        with self.table.mutex:
            rs = self.table.readers.get(ino, {})
            if self.host_id in rs:
                rs[self.host_id] = count

    def unlock_file(self, ino: int, mode: LockMode) -> None:
        t = self.table
        with t.mutex:
            if mode == "r":
                t.readers.get(ino, {}).pop(self.host_id, None)
            elif t.writers.get(ino) == self.host_id:
                del t.writers[ino]
        self.log.info("unlock %s ino=%d", mode, ino)
