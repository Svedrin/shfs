"""Koordination: wer darf gerade was. Leases, Meta-Lock, Datei-Locks, Fencing.

Zwei Implementierungen mit derselben Schnittstelle (keine Basisklasse, Duck Typing):

* ``EtcdCoordinator`` spricht die JSON-HTTP-Schnittstelle von etcd v3 (gRPC-Gateway)
  mit ``requests``. Keys und Values sind dort Base64-kodiert. Watches ersetzt Polling.
* ``LocalCoordinator`` hält alles im Speicher. Mehrere Instanzen mit derselben
  ``LocalLockTable`` simulieren mehrere Hosts in einem Prozess (für Tests).

Key-Layout unter ``/shfs/<fs_uuid>/``::

    hosts/<host_id>               Hostname, PID, Mount-Zeit     (Lease)
    meta-lock                     host_id                       (Lease)
    files/<ino>/writer            host_id                       (Lease)
    files/<ino>/readers/<host_id> Anzahl lokaler Handles        (Lease)

Locks gelten pro Host. Die Handles innerhalb eines Hosts zählt fs.py.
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
FENCE_AFTER = LEASE_TTL - 3.0  # 7 s ohne erfolgreichen Keepalive -> Selbst-Fencing
META_LOCK_TIMEOUT = 30.0
META_LOCK_RETRY = (0.100, 0.200)


# --- etcd-Client ------------------------------------------------------------


def _b64(s: str | bytes) -> str:
    if isinstance(s, str):
        s = s.encode()
    return base64.b64encode(s).decode()


def _unb64(s: str) -> str:
    return base64.b64decode(s).decode()


def prefix_end(prefix: str) -> str:
    """range_end für eine Prefix-Abfrage: letztes Byte + 1."""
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
    """Die paar Aufrufe der etcd-v3-JSON-API, die SHFS braucht."""

    def __init__(self, endpoint: str, timeout: float = 5.0) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.trust_env = False  # nie über einen HTTP-Proxy

    def _post(self, path: str, body: dict, timeout: float | None = None) -> dict:
        r = self.session.post(self.endpoint + path, data=json.dumps(body),
                              timeout=timeout or self.timeout)
        r.raise_for_status()
        return r.json()

    def lease_grant(self, ttl: float) -> int:
        return int(self._post("/v3/lease/grant", {"TTL": int(ttl)})["ID"])

    def lease_keepalive(self, lease: int, timeout: float | None = None) -> int:
        """Restlaufzeit der Lease in Sekunden, 0 wenn sie abgelaufen ist."""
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

    # Bausteine für txn()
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


# --- etcd-Coordinator ---------------------------------------------------------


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
        self.epoch = 0  # +1 pro Lease; Handles aus einer alten Epoche sind tot
        self._fenced = True
        self._last_ok = 0.0
        self._state_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Create-Revisionen unserer Lock-Keys, damit wir nur eigene Keys löschen.
        self._revs: dict[str, int] = {}

    def _k(self, suffix: str) -> str:
        return self.prefix + suffix

    # --- Lebenszyklus -------------------------------------------------------

    def start(self) -> None:
        existing = self.etcd.get(self._k(f"hosts/{self.host_id}"))
        if existing is not None:
            raise FsBusy(f"host_id {self.host_id} ist schon registriert: {existing.value}")
        self._register()
        self._thread = threading.Thread(target=self._keepalive_loop, name="shfs-keepalive",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Sauberes Unmount: Lease widerrufen, damit alle Locks sofort verschwinden."""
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
                self.is_fenced()
                continue
            if ttl <= 0:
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
        # Alte Lease best-effort widerrufen, damit die verwaisten Keys sofort verschwinden.
        try:
            self.etcd.lease_revoke(old, timeout=1)
        except requests.RequestException:
            pass

    # --- Fencing ------------------------------------------------------------

    def is_fenced(self) -> bool:
        if not self._fenced and time.monotonic() - self._last_ok > self.fence_after:
            self._fence(f"{self.fence_after:.0f} s ohne erfolgreichen Keepalive")
        return self._fenced

    def check(self, epoch: int | None = None) -> None:
        """Billige lokale Prüfung vor jedem Zugriff auf die LUN. Wirft FsIO."""
        if self.is_fenced():
            raise FsIO("host ist gefenced (Lease verloren)")
        if epoch is not None and epoch != self.epoch:
            raise FsIO("Handle stammt aus einer verlorenen Lease")

    # --- Meta-Lock ----------------------------------------------------------

    @contextmanager
    def meta_lock(self) -> Iterator[None]:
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
        """Key nur löschen, wenn er noch unserer ist (gleiche create_revision)."""
        try:
            self.etcd.txn([self.etcd.cmp_created_at(key, rev)], [self.etcd.op_delete(key)])
        except requests.RequestException as e:
            # Die Lease räumt den Key spätestens nach Ablauf der TTL weg.
            self.log.warning("%s nicht gelöscht: %s", key, e)

    # --- Datei-Locks --------------------------------------------------------

    def lock_file(self, ino: int, mode: LockMode, count: int = 1) -> None:
        """Nicht blockierend. Wirft FsBusy, wenn ein anderer Host im Weg ist."""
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
                # Erst Key setzen, dann nach Readern schauen: Jeder frühere Reader steht in
                # der Liste, jeder spätere scheitert an seiner Bedingung.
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
        """Wert des eigenen Reader-Keys aktualisieren (nur Information)."""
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


# --- In-Memory-Coordinator für Tests ------------------------------------------


@dataclass
class LocalLockTable:
    """Gemeinsamer Zustand mehrerer LocalCoordinator: das 'etcd' im Speicher."""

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
        """Wie ein Ablauf der Lease: alle Locks dieses Hosts verschwinden auf einmal."""
        t = self.table
        with t.mutex:
            if t.meta_holder == self.host_id:
                t.meta_holder = None
            for ino in [i for i, h in t.writers.items() if h == self.host_id]:
                del t.writers[ino]
            for rs in t.readers.values():
                rs.pop(self.host_id, None)

    def fence(self) -> None:
        """Für Tests: Lease-Verlust simulieren."""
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

    def lock_file(self, ino: int, mode: LockMode, count: int = 1) -> None:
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
