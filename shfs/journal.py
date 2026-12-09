"""Ein gemeinsames Metadaten-Journal mit physischem Logging (komplette 4-KiB-Blöcke).

Nur der Inhaber des Meta-Locks benutzt es, deshalb schreiben nie zwei Hosts gleichzeitig
hinein. Format (Blocknummern relativ zum Journal-Start):

    0      Header: magic "JRNL", crc32, seq, state (EMPTY/COMMITTED), n_blocks
    1      Deskriptor: Ziel-Blocknummern (u64)
    2...   neue Blockinhalte in derselben Reihenfolge (max. 1022)

Ablauf einer Transaktion:

    1. Deskriptor + Daten schreiben, fsync
    2. Header COMMITTED mit CRC schreiben, fsync     <- ab hier gilt sie
    3. Checkpoint: Blöcke an ihre Zieladresse, fsync
    4. Header EMPTY mit seq + 1, fsync

recover() wiederholt Schritt 3 und 4, wenn ein gültiger COMMITTED-Header gefunden wird.
Das Einspielen ist idempotent, weil ganze Blockabbilder gespeichert sind.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from .blockdev import BlockDevice
from .common import FsCorrupt, crash_point, host_logger
from .layout import (
    BLOCK_SIZE, J_COMMITTED, J_EMPTY, JOURNAL_MAX_BLOCKS, JournalHeader, Superblock,
    journal_crc, pack_descriptor, unpack_descriptor,
)


class Transaction:
    """Sammelt Blockabbilder. Mehrfach geschriebene Blöcke: der letzte Inhalt gewinnt."""

    def __init__(self) -> None:
        self.blocks: dict[int, bytes] = {}

    def write(self, block: int, data: bytes) -> None:
        if len(data) != BLOCK_SIZE:
            raise ValueError("Journal-Blöcke sind genau 4 KiB groß")
        if block not in self.blocks and len(self.blocks) >= JOURNAL_MAX_BLOCKS:
            raise ValueError("Transaktion zu groß")
        self.blocks[block] = data


class Journal:
    def __init__(self, dev: BlockDevice, sb: Superblock, host_id: str,
                 check: Callable[[], None] | None = None) -> None:
        """``check`` wird vor jedem Schreibzugriff aufgerufen (Fencing-Prüfung)."""
        self.dev = dev
        self.start = sb.journal_start
        self.sb = sb
        self.log = host_logger("journal", host_id)
        self.check = check or (lambda: None)

    def _read_header(self) -> JournalHeader | None:
        return JournalHeader.unpack(self.dev.read_block(self.start))

    def _load_committed(self, hdr: JournalHeader) -> list[tuple[int, bytes]] | None:
        """Die Blöcke einer COMMITTED-Transaktion, oder None, wenn die CRC nicht stimmt."""
        if hdr.n_blocks > JOURNAL_MAX_BLOCKS:
            return None
        desc = self.dev.read_block(self.start + 1)
        try:
            targets = unpack_descriptor(desc, hdr.n_blocks)
        except FsCorrupt:
            return None
        data = []
        if hdr.n_blocks:
            raw = self.dev.read_blocks(self.start + 2, hdr.n_blocks)
            data = [raw[i * BLOCK_SIZE:(i + 1) * BLOCK_SIZE] for i in range(hdr.n_blocks)]
        if journal_crc(hdr, desc, data) != hdr.crc:
            return None
        return list(zip(targets, data))

    def _valid_target(self, block: int) -> bool:
        """Das Journal darf nur Bitmap- und Inode-Blöcke überschreiben."""
        sb = self.sb
        return (sb.bitmap_start <= block < sb.bitmap_start + sb.bitmap_blocks
                or sb.inode_start <= block < sb.inode_start + sb.inode_count)

    def recover(self) -> bool:
        """Spielt eine unterbrochene, aber committete Transaktion ein. True, wenn ja."""
        hdr = self._read_header()
        if hdr is None:
            raise FsCorrupt("Journal-Header hat kein gültiges magic")
        if hdr.state != J_COMMITTED:
            return False
        blocks = self._load_committed(hdr)
        if blocks is None:
            self.log.warning("journal: COMMITTED-Header seq=%d mit falscher CRC, ignoriert",
                             hdr.seq)
            return False
        if not all(self._valid_target(b) for b, _ in blocks):
            raise FsCorrupt(f"Journal seq={hdr.seq} zielt auf Blöcke außerhalb der Metadaten")
        self.log.warning("journal: recover seq=%d, spiele %d Blöcke erneut ein %s",
                         hdr.seq, len(blocks), [b for b, _ in blocks])
        self._checkpoint(blocks)
        self._finish(hdr.seq)
        return True

    @contextmanager
    def transaction(self) -> Iterator[Transaction]:
        """``with journal.transaction() as tx: tx.write(block, data)``

        Committet beim normalen Verlassen. Bei einer Exception im Block passiert nichts
        auf der Disk. Nur unter dem Meta-Lock aufrufen.
        """
        tx = Transaction()
        yield tx
        if tx.blocks:
            self.commit(tx)

    def commit(self, tx: Transaction) -> None:
        hdr = self._read_header()
        if hdr is None or hdr.state != J_EMPTY:
            # Der Meta-Lock-Inhaber hat recover() schon aufgerufen, das darf nicht sein.
            raise FsCorrupt("Journal ist nicht leer, recover() fehlt")
        seq = hdr.seq
        targets = list(tx.blocks)
        data = [tx.blocks[b] for b in targets]
        desc = pack_descriptor(targets)

        # 1. Deskriptor und Daten
        self.check()
        self.dev.write_blocks(self.start + 1, desc + b"".join(data))
        self.dev.sync_meta()
        crash_point("before_commit")

        # 2. Commit-Header
        committed = JournalHeader(seq=seq, state=J_COMMITTED, n_blocks=len(targets))
        committed.crc = journal_crc(committed, desc, data)
        self.check()
        self.dev.write_block(self.start, committed.pack())
        self.dev.sync_meta()
        self.log.info("journal: commit seq=%d Blöcke %s", seq, targets)
        crash_point("after_commit")

        # 3. Checkpoint, 4. Header leeren
        self._checkpoint(list(zip(targets, data)))
        crash_point("after_checkpoint")
        self._finish(seq)

    def _checkpoint(self, blocks: list[tuple[int, bytes]]) -> None:
        self.check()
        for block, data in blocks:
            self.dev.write_block(block, data)
        self.dev.sync_meta()

    def _finish(self, seq: int) -> None:
        self.check()
        self.dev.write_block(self.start, JournalHeader(seq=seq + 1, state=J_EMPTY).pack())
        self.dev.sync_meta()
        self.log.info("journal: checkpoint seq=%d fertig", seq)
