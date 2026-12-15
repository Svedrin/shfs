# SHFS – Hinweise für die Arbeit am Code

Experimentelles Shared-Disk-Dateisystem (Python, FUSE über mfusepy, Koordination über etcd
oder `/etc/pve` eines Proxmox-Clusters).
Überblick, Bedienung und Abweichungen von der Spec: README.md. Die Spec ist das PDF im
Projektverzeichnis.

## Entwicklung

- venv: `uv venv .venv && uv pip install -p .venv -e '.[test]'`
- Unit-Tests: `.venv/bin/pytest -q` (etcd-Tests werden ohne `SHFS_TEST_ETCD` übersprungen)
- In dieser Sandbox geht FUSE nur in Docker-Containern: `lab/run-integration.sh` (FUSE +
  etcd), `lab/run-integration.sh pytest -q` (alle Tests inkl. etcd), `lab/lease-loss.sh`.
  etcd-Image: `gcr.io/etcd-development/etcd:v3.5.17` (quay.io ist blockiert).
- PveCoordinator (`coord_pve.py`, Spec: `SHFS-Erweiterung_PveCoordinator.pdf`): Unit-Tests
  in `tests/test_pve.py` gegen ein simuliertes `/etc/pve`, FUSE mit zwei simulierten Nodes:
  `lab/run-integration.sh lab/pve-integration.sh` (dauert gut eine Minute wegen 30 s
  Karenzzeit). Ein echter PVE-Cluster steht hier nicht zur Verfügung.

## Konventionen (aus der Spec)

- Schichten: layout → blockdev/bitmap → meta/journal → coord → fs → fuse_adapter. Ein Modul
  kennt nur die darunter; `fs.py` weiß nichts von FUSE und HTTP.
- Type Hints, `@dataclass`, keine Vererbungshierarchien (Coordinator per Duck Typing).
- Eine Exception pro errno in `common.py`; erst `fuse_adapter.py` übersetzt in errno.
- Locks nur als Context-Manager; Metadaten-Änderungen nur unter dem Meta-Lock und durch
  das Journal, vorher frisch von der Disk lesen.
- Jede Lock-, Journal- und Allokationsaktion auf INFO mit Host-ID loggen (`host_logger`).
- Comments and docstrings are in English. Log messages and CLI output are still German.
- Comments explain why: which failure case a step guards against, what would break
  without it, what another host may do in between. Docstrings use the style
  `""" Summary.` with the body indented to match. Plain words, whole sentences, no
  dashes or parentheses as asides.
