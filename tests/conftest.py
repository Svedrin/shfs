from __future__ import annotations

import os
import uuid

import pytest

from shfs.mkfs import mkfs

FS_UUID = uuid.UUID("12345678-1234-5678-1234-567812345678")


@pytest.fixture
def image(tmp_path) -> str:
    """Frisch formatiertes, sparses 10-GiB-Image (80 Extents)."""
    path = str(tmp_path / "lun.img")
    with open(path, "wb") as f:
        os.ftruncate(f.fileno(), 10 * 2**30)
    mkfs(path, fs_uuid=FS_UUID)
    return path
