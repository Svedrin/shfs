"""The shared metadata journal.

Changing a file usually touches more than one metadata block. Allocating an extent, for
instance, sets a bit in the bitmap and writes the extent number into the inode. If a
host crashes after writing one of those blocks but before the other, the disk is
inconsistent. Either the bitmap marks an extent as used that no file references, and
that extent is lost until fsck frees it. Or a file references an extent that the bitmap
considers free, and the next allocation hands that extent out a second time.

The journal makes such multi-block updates atomic. Before any block is written to its
final location, all new block contents are written to the journal area first. Only
once they are safely on disk, a single header write marks the transaction as committed.
Then the blocks are copied to their final locations, which is called the checkpoint,
and the header is cleared again. If the host crashes at any point, the next host to look at the
journal can tell from the header whether the transaction counts or not:

* Header not committed: the crash happened before the commit. The final locations have
  not been touched, so the transaction simply never happened.
* Header committed: all new block contents are in the journal, but the checkpoint may
  be incomplete. Copying the blocks again finishes the job.

This is physical logging: the journal stores complete 4 KiB block images, not
descriptions of changes like "set bit 17". Copying a block image to its location twice
yields the same result as copying it once, so replaying a transaction is harmless even
if the previous replay was itself interrupted.

There is only one journal, shared by all hosts. Only the holder of the meta lock may
use it, so no two hosts ever write to it at the same time.

Layout, with block numbers relative to the start of the journal area:

    0      Header: magic "JRNL", crc32, seq, state (EMPTY or COMMITTED), n_blocks
    1      Descriptor: the target block numbers, as u64
    2...   The new block contents, in the same order as the descriptor (at most 1022)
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
    """ Collects block images until the transaction is committed.

        If the same block is written twice, the second write replaces the first, so that
        each block appears in the journal only once.
    """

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
                 check: Callable[[], None] | None = None,
                 guard: Callable[[], None] | None = None) -> None:
        """ `check` is called before every write to the disk.

            The file system passes the coordinator's fencing check here. A host that has
            lost its etcd lease no longer holds the meta lock, so another host may
            already be using the journal, and we must not write to it anymore.

            `guard` is called once before a transaction is committed. The file system
            passes the coordinator's check_meta_lock() here. With the PveCoordinator,
            the meta lock expires after a fixed time, and the guard aborts a
            transaction that would start too close to that point. It runs only before
            the commit, because a transaction that has been committed must be finished,
            or the caller's view in RAM would disagree with what recovery replays.
        """
        self.dev = dev
        self.start = sb.journal_start
        self.sb = sb
        self.log = host_logger("journal", host_id)
        self.check = check or (lambda: None)
        self.guard = guard or (lambda: None)

    def _read_header(self) -> JournalHeader | None:
        return JournalHeader.unpack(self.dev.read_block(self.start))

    def _load_committed(self, hdr: JournalHeader) -> list[tuple[int, bytes]] | None:
        """ Read the blocks of a committed transaction from the journal.

            Returns a list of (target block, data) tuples, or None if the CRC does not
            match. The CRC covers the header, the descriptor and all data blocks. A
            mismatch means that what we read is not what the committing host wrote,
            so we must not copy any of it to the metadata area.
        """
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
        """ Return whether `block` is a block that the journal may overwrite.

            Transactions only ever contain bitmap and inode blocks. If a descriptor
            names any other block, the journal is damaged, and replaying it could
            overwrite the superblock or the data of some VM image.
        """
        sb = self.sb
        return (sb.bitmap_start <= block < sb.bitmap_start + sb.bitmap_blocks
                or sb.inode_start <= block < sb.inode_start + sb.inode_count)

    def recover(self) -> bool:
        """ Finish a transaction whose committer crashed. Returns True if there was one.

            This runs at mount time and every time a host acquires the meta lock. The
            meta lock lives on an etcd lease, so if a host crashes in the middle of a
            transaction, its lease expires and the meta lock is released. Whoever gets
            the meta lock next calls this function before doing anything else, and
            thereby cleans up after the crashed host.
        """
        hdr = self._read_header()
        if hdr is None:
            raise FsCorrupt("Journal-Header hat kein gültiges magic")
        if hdr.state != J_COMMITTED:
            return False
        blocks = self._load_committed(hdr)
        if blocks is None:
            # We only ever write the COMMITTED header after the descriptor and data
            # blocks are on disk, and the header write itself is a single block. So a
            # committed header with a broken CRC cannot be the result of a crash during
            # a transaction. Something else damaged the journal, and the safest thing
            # we can do is to not replay anything.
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
        """ Collect block writes and commit them atomically.

            Usage:

                with journal.transaction() as tx:
                    tx.write(block, data)

            The transaction is committed when the `with` block is left normally. If an
            exception is raised inside the `with` block, nothing is written to disk.
            The caller must hold the meta lock.
        """
        tx = Transaction()
        yield tx
        if tx.blocks:
            self.commit(tx)

    def commit(self, tx: Transaction) -> None:
        """ Write `tx` to the journal, commit it, and copy it to its final locations.

            Every step ends with an fsync, because the order in which the blocks reach
            the disk matters. Without the fsync, the device may write the COMMITTED
            header before the data blocks, and a crash at that moment would leave a
            committed transaction with garbage in it.

            1. Write the descriptor and data blocks into the journal, then fsync.
            2. Write the header with state COMMITTED and a valid CRC, then fsync.
               From this point on, the transaction counts.
            3. Checkpoint: write every block to its final location, then fsync.
            4. Write the header with state EMPTY and seq + 1, then fsync.

            Only after step 4 may the caller release the meta lock.
        """
        hdr = self._read_header()
        if hdr is None or hdr.state != J_EMPTY:
            # A committed header here means that a previous transaction has not been
            # checkpointed yet. Every host calls recover() right after acquiring the
            # meta lock, which checkpoints and clears such a transaction. So if we find
            # one now, the caller has skipped recover(). Writing our transaction would
            # overwrite the old one before it reached its final locations, so we refuse.
            raise FsCorrupt("Journal ist nicht leer, recover() fehlt")
        self.guard()
        seq = hdr.seq
        targets = list(tx.blocks)
        data = [tx.blocks[b] for b in targets]
        desc = pack_descriptor(targets)

        # Step 1: descriptor and data blocks.
        self.check()
        self.dev.write_blocks(self.start + 1, desc + b"".join(data))
        self.dev.sync_meta()
        crash_point("before_commit")

        # Step 2: the commit header.
        committed = JournalHeader(seq=seq, state=J_COMMITTED, n_blocks=len(targets))
        committed.crc = journal_crc(committed, desc, data)
        self.check()
        self.dev.write_block(self.start, committed.pack())
        self.dev.sync_meta()
        self.log.info("journal: commit seq=%d Blöcke %s", seq, targets)
        crash_point("after_commit")

        # Steps 3 and 4: checkpoint, then clear the header.
        self._checkpoint(list(zip(targets, data)))
        crash_point("after_checkpoint")
        self._finish(seq)

    def _checkpoint(self, blocks: list[tuple[int, bytes]]) -> None:
        self.check()
        for block, data in blocks:
            self.dev.write_block(block, data)
        self.dev.sync_meta()

    def _finish(self, seq: int) -> None:
        # Increasing seq means that every transaction header differs from the previous
        # one, which makes the transactions easy to tell apart in `shfs dump` output.
        self.check()
        self.dev.write_block(self.start, JournalHeader(seq=seq + 1, state=J_EMPTY).pack())
        self.dev.sync_meta()
        self.log.info("journal: checkpoint seq=%d fertig", seq)
