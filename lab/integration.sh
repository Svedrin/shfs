#!/bin/bash
# Integration test for milestones 4 and 5. Two daemons on one machine simulate two hosts.
#
#   lab/integration.sh [etcd-url]      # defaults to $SHFS_TEST_ETCD
#
# Needs FUSE, qemu-img and a reachable etcd. lab/run-integration.sh provides all three
# in a container.
set -u
ETCD=${1:-${SHFS_TEST_ETCD:?etcd-URL fehlt}}
WORK=${WORK:-/tmp/shfs-it}
IMG=$WORK/lun.img
A=$WORK/a
B=$WORK/b
FAILS=0
declare -A PID

rm -rf "$WORK"; mkdir -p "$A" "$B"

ok()   { echo "  ok    $*"; }
fail() { echo "  FAIL  $*"; FAILS=$((FAILS + 1)); }
step() { echo; echo "== $*"; }
check() { local what=$1; shift; if "$@"; then ok "$what"; else fail "$what"; fi; }
# expect_err <error text> <description> <command...>
# Passes if the command fails and its output contains the error text.
expect_err() {
    local want=$1 what=$2; shift 2
    local out; out=$("$@" 2>&1)
    if [ $? -ne 0 ] && grep -q "$want" <<<"$out"; then ok "$what -> $want"
    else fail "$what: erwartet '$want', bekommen: $out"; fi
}

start_daemon() {  # start_daemon <host-id> <mnt>
    shfs mount "$IMG" "$2" --etcd "$ETCD" --host-id "$1" >"$WORK/$1.log" 2>&1 &
    PID[$1]=$!
    for _ in $(seq 50); do mountpoint -q "$2" && return 0; sleep 0.1; done
    echo "Daemon $1 startet nicht:"; cat "$WORK/$1.log"; exit 1
}

stop_daemon() {  # stop_daemon <mnt>
    fusermount3 -u "$1" 2>/dev/null || fusermount3 -uz "$1"
}

# The kernel sends FUSE's release request asynchronously. close() returns before the
# daemon has released the lock, so an open on another host right afterwards may still
# get EBUSY for a moment. open_fd retries to cover that gap.
open_fd() {  # open_fd <fd> <redirect> <file>, retries for up to 2 seconds
    for _ in $(seq 20); do
        eval "exec $1$2\"\$3\"" 2>/dev/null && return 0
        sleep 0.1
    done
    fail "open $3 ($2) auf fd $1"; return 1
}

etcd_keys() {
    python3 - "$ETCD" "$1" <<'EOF'
import sys
from shfs.coord import EtcdClient, prefix_end
c = EtcdClient(sys.argv[1])
for kv in c.range(sys.argv[2], prefix_end(sys.argv[2])):
    print(kv.key, kv.value)
EOF
}

shfs mkfs "$IMG" --size 10G >/dev/null
UUID=$(shfs dump "$IMG" | awk '/fs_uuid/ {print $2}')
PREFIX="/shfs/$UUID/"

start_daemon host-a "$A"
start_daemon host-b "$B"

step "Milestone 4: qemu-img und dd auf dem Mount"
check "qemu-img create -f qcow2" qemu-img create -q -f qcow2 "$A/vm01.qcow2" 20G
check "qemu-img check" qemu-img check -q "$A/vm01.qcow2"
head -c 300M /dev/urandom >"$WORK/payload"
check "dd 300 MiB" dd if="$WORK/payload" of="$A/vm02.raw" bs=1M status=none conv=fsync
check "Inhalt auf Host B identisch" cmp -s "$WORK/payload" "$B/vm02.raw"
check "Thin: 300 MiB belegen 3 Extents" \
    bash -c "[ \$(stat -c %b '$A/vm02.raw') -eq $((3 * 128 * 2048)) ]"
check "truncate -s 50G bleibt sparse" truncate -s 50G "$A/vm03.raw"
check "ls auf B zeigt 3 Dateien" bash -c "[ \$(ls '$B' | wc -l) -eq 3 ]"
check "direct_io: kein shared mmap" python3 -c "
import mmap, os, sys
fd = os.open('$A/vm02.raw', os.O_RDONLY)
try:
    mmap.mmap(fd, 4096, mmap.MAP_SHARED, mmap.PROT_READ)
except OSError:
    sys.exit(0)
sys.exit(1)"

step "Milestone 5: Reader/Writer-Locks über etcd"
open_fd 3 ">>" "$A/vm02.raw"   # A keeps the file open for writing.
etcd_keys "$PREFIX" | grep -q "files/1/writer host-a" && ok "etcd: files/1/writer = host-a" \
    || fail "etcd: writer-Key fehlt"
expect_err "busy" "zweites schreibendes open auf B" bash -c "echo x >> '$B/vm02.raw'"
expect_err "busy" "lesendes open auf B, während A schreibt" cat "$B/vm02.raw"
expect_err "busy" "rm auf B, während A schreibt" rm "$B/vm02.raw"
exec 3>&-

open_fd 3 "<" "$A/vm02.raw"    # Two readers.
open_fd 4 "<" "$B/vm02.raw"
check "zwei lesende opens auf A und B" cmp -s "$WORK/payload" "$B/vm02.raw"
etcd_keys "$PREFIX" | grep -q "files/1/readers/host-a" && \
etcd_keys "$PREFIX" | grep -q "files/1/readers/host-b" && ok "etcd: zwei Reader-Keys" \
    || fail "etcd: Reader-Keys fehlen"
expect_err "busy" "schreibendes open auf A, während B liest" bash -c "echo x >> '$A/vm02.raw'"
exec 3<&- 4<&-
check "nach dem Schließen: B schreibt" bash -c "echo neu >> '$B/vm02.raw'"

# QEMU opens an image read-only first, and then a second time with O_RDWR while the
# first descriptor stays open.
open_fd 3 "<" "$A/vm02.raw"
open_fd 4 "<>" "$A/vm02.raw" && ok "Upgrade: O_RDWR neben O_RDONLY auf A"
etcd_keys "$PREFIX" | grep -q "files/1/writer host-a" && \
! etcd_keys "$PREFIX" | grep -q "files/1/readers/host-a" && ok "etcd: Reader-Key durch Writer-Key ersetzt" \
    || fail "etcd: Upgrade nicht in etcd sichtbar"
expect_err "busy" "lesendes open auf B nach dem Upgrade" cat "$B/vm02.raw"
exec 3<&- 4<&-

step "Verzeichnisse"
check "mkdir -p auf A" mkdir -p "$A/images/100" "$A/template/iso"
check "B sieht images/100" test -d "$B/images/100"
check "qemu-img create in images/100" \
    qemu-img create -q -f qcow2 "$A/images/100/vm-100-disk-0.qcow2" 1G
check "ls auf B" bash -c "[ \"\$(ls '$B/images/100')\" = vm-100-disk-0.qcow2 ]"
check "find zählt 5 Verzeichnisse" bash -c "[ \$(find '$B' -type d | wc -l) -eq 5 ]"
expect_err "not empty" "rmdir images/100 auf B" rmdir "$B/images/100"
check "mv Datei zwischen Verzeichnissen" \
    mv "$A/images/100/vm-100-disk-0.qcow2" "$A/template/iso/x.qcow2"
check "qemu-img check nach mv" qemu-img check -q "$B/template/iso/x.qcow2"
# rename(2) on a directory gets EXDEV, and mv falls back to copy and delete.
check "mv Verzeichnis (Kopie über EXDEV)" mv "$A/template" "$A/tmpl"
check "Kopie auf B vollständig" qemu-img check -q "$B/tmpl/iso/x.qcow2"
check "Original auf A weg" bash -c "! test -e '$A/template'"
# B looked up template/ a moment ago, and the kernel keeps that entry for entry_timeout.
sleep 1.1
check "Original auf B weg" bash -c "! test -e '$B/template'"
check "rm -r" rm -r "$B/tmpl" "$B/images"
check "nur noch die 3 Dateien" bash -c "[ \$(ls '$A' | wc -l) -eq 3 ]"

step "Milestone 5: kill -9 gibt die Locks nach etwa 10 s frei"
open_fd 3 ">>" "$A/vm02.raw"
kill -9 "${PID[host-a]}"
exec 3>&-
stop_daemon "$A"
T0=$(date +%s)
expect_err "busy" "direkt nach kill -9 ist die Datei noch gesperrt" bash -c "echo x >> '$B/vm02.raw'"
while ! (echo x >> "$B/vm02.raw") 2>/dev/null; do
    sleep 0.5
    [ $(( $(date +%s) - T0 )) -gt 20 ] && break
done
DT=$(( $(date +%s) - T0 ))
if [ $DT -ge 5 ] && [ $DT -le 13 ]; then ok "Lock nach ${DT} s frei (Lease-TTL 10 s)"
else fail "Lock nach ${DT} s frei, erwartet etwa 10 s"; fi
etcd_keys "$PREFIX" | grep -q "hosts/host-a" && fail "hosts/host-a noch da" || ok "hosts/host-a verschwunden"

step "Aufräumen und fsck"
stop_daemon "$B"
wait 2>/dev/null
FSCK=$(shfs fsck "$IMG"); echo "  $FSCK"
grep -q sauber <<<"$FSCK" && ok "fsck sauber" || fail "fsck"

echo
if [ $FAILS -eq 0 ]; then echo "ALLE INTEGRATIONSTESTS BESTANDEN"; else echo "$FAILS FEHLER"; fi
exit $FAILS
