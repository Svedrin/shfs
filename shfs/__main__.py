"""shfs <befehl>: mkfs, dump, fsck, mount."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "mkfs":
        from .mkfs import main as run
    elif cmd == "dump":
        from .dump import main as run
    elif cmd == "fsck":
        from .fsck import main as run
    else:
        print(f"unbekannter Befehl: {cmd}", file=sys.stderr)
        return 2
    return run(rest)


if __name__ == "__main__":
    sys.exit(main())
