"""shfs <command>

    shfs mkfs  <dev> [--size 10G]            create a file system
    shfs dump  <dev> [--inode N]             print the metadata
    shfs fsck  <dev> [--repair] [--etcd URL | --coord pve]   check consistency
    shfs mount <dev> <mnt> --etcd URL --host-id ID   coordinate through etcd
    shfs mount <dev> <mnt> --coord pve               coordinate through /etc/pve
"""

from __future__ import annotations

import argparse
import logging
import socket
import sys


def mount(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="shfs mount")
    p.add_argument("device", help="iSCSI-LUN (Blockdevice) oder Image-Datei")
    p.add_argument("mountpoint")
    p.add_argument("--coord", choices=["local", "etcd", "pve"],
                   help="Koordination: etcd, pve (/etc/pve eines Proxmox-Clusters) oder "
                   "local (nur ein Host). Standard: etcd, wenn --etcd angegeben ist, sonst local")
    p.add_argument("--etcd", help="etcd-Endpunkt, z. B. http://10.0.0.1:2379")
    p.add_argument("--pve-root", default="/etc/pve", help="Mountpunkt von pmxcfs")
    p.add_argument("--host-id", help="Host-ID für etcd und local, Standard: Hostname. "
                   "Mit --coord pve gilt immer der PVE-Node-Name")
    p.add_argument("--allow-other", action="store_true")
    p.add_argument("--debug", action="store_true", help="FUSE-Debug-Ausgabe")
    p.add_argument("-v", "--verbose", action="store_true", help="DEBUG-Logging")
    args = p.parse_args(argv)
    kind = args.coord or ("etcd" if args.etcd else "local")
    if kind == "etcd" and not args.etcd:
        p.error("--coord etcd braucht --etcd URL")
    if kind == "pve" and args.host_id:
        p.error("--coord pve nimmt den PVE-Node-Namen, --host-id geht hier nicht")
    host_id = args.host_id or socket.gethostname()

    from .blockdev import BlockDevice
    from .common import setup_logging
    from .coord import EtcdCoordinator, LocalCoordinator
    from .coord_pve import PveCoordinator
    from .fs import FileSystem
    from .fuse_adapter import run_fuse
    from .meta import read_superblock

    setup_logging(logging.DEBUG if args.verbose else logging.INFO)
    log = logging.getLogger("shfs.main")

    # The order follows the spec. We read the superblock first, because its UUID is part
    # of every etcd key and of every path below /etc/pve. Then coord.start() registers
    # the host and starts the threads that keep the lease or watch the quorum. FUSE comes
    # last, so that no request can arrive before this host is allowed to take locks.
    dev = BlockDevice(args.device)
    sb = read_superblock(dev)
    if kind == "etcd":
        coord = EtcdCoordinator(args.etcd, str(sb.fs_uuid), host_id)
    elif kind == "pve":
        coord = PveCoordinator(str(sb.fs_uuid), root=args.pve_root)
    else:
        log.warning("kein --etcd: LocalCoordinator, KEIN Schutz gegen andere Hosts")
        coord = LocalCoordinator(host_id)
    coord.start()
    host_id = coord.host_id
    try:
        fs = FileSystem(dev, coord)
        fs.mount()
        log.info("[%s] mounte %s auf %s", host_id, args.device, args.mountpoint)
        run_fuse(fs, args.mountpoint, allow_other=args.allow_other, debug=args.debug)
        fs.unmount()
    finally:
        coord.stop()
        dev.close()
        log.info("[%s] unmount fertig", host_id)
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "mount":
        return mount(rest)
    if cmd == "mkfs":
        from .mkfs import main as run
    elif cmd == "dump":
        from .dump import main as run
    elif cmd == "fsck":
        from .fsck import main as run
    else:
        print(f"unbekannter Befehl: {cmd}\n{__doc__}", file=sys.stderr)
        return 2
    return run(rest)


if __name__ == "__main__":
    sys.exit(main())
