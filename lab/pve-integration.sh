#!/bin/bash
# Integration test for the PveCoordinator with FUSE. Two daemons on one machine simulate
# two PVE nodes, without a real cluster.
#
#   lab/run-integration.sh lab/pve-integration.sh
#
# On a real cluster, every node sees its own /etc/pve/.members, in which "nodename" is
# the node itself, while everything below priv/ is shared through pmxcfs. The simulation
# copies that: each node gets a directory of its own with its .members, and a symlink
# priv pointing to one shared directory. The lab can't simulate the 120 second expiry
# of the meta lock, or a read-only /etc/pve without quorum.
set -u
WORK=${WORK:-/tmp/shfs-pve-it}
IMG=$WORK/lun.img
FAILS=0
declare -A PID

rm -rf "$WORK"; mkdir -p "$WORK/a" "$WORK/b" "$WORK/shared/lock"

ok()   { echo "  ok    $*"; }
fail() { echo "  FAIL  $*"; FAILS=$((FAILS + 1)); }
step() { echo; echo "== $*"; }
check() { local what=$1; shift; if "$@"; then ok "$what"; else fail "$what"; fi; }
expect_err() {
    local want=$1 what=$2; shift 2
    local out; out=$("$@" 2>&1)
    if [ $? -ne 0 ] && grep -q "$want" <<<"$out"; then ok "$what -> $want"
    else fail "$what: erwartet '$want', bekommen: $out"; fi
}

# members <node> <quorate 0|1> <pve1 online> <pve2 online> writes the .members of <node>.
members() {
    local dir=$WORK/pve-$1
    mkdir -p "$dir"; ln -sfn "$WORK/shared" "$dir/priv"
    cat >"$dir/.members.tmp" <<EOF
{"nodename": "$1", "version": 5,
 "cluster": {"name": "lab", "version": 3, "nodes": 3, "quorate": $2},
 "nodelist": {"pve1": {"id": 1, "online": $3, "ip": "10.0.0.1"},
              "pve2": {"id": 2, "online": $4, "ip": "10.0.0.2"},
              "pve3": {"id": 3, "online": 1, "ip": "10.0.0.3"}}}
EOF
    mv "$dir/.members.tmp" "$dir/.members"
}

start_daemon() {  # start_daemon <node> <mnt>
    shfs mount "$IMG" "$2" --coord pve --pve-root "$WORK/pve-$1" >"$WORK/$1.log" 2>&1 &
    PID[$1]=$!
    for _ in $(seq 50); do mountpoint -q "$2" && return 0; sleep 0.1; done
    echo "Daemon $1 startet nicht:"; cat "$WORK/$1.log"; exit 1
}

stop_daemon() { fusermount3 -u "$1" 2>/dev/null || fusermount3 -uz "$1"; }

# FUSE sends release asynchronously, see lab/integration.sh. Taking the meta lock in
# /etc/pve makes the gap a little longer here.
open_fd() {
    for _ in $(seq 30); do
        eval "exec $1$2\"\$3\"" 2>/dev/null && return 0
        sleep 0.1
    done
    fail "open $3 ($2) auf fd $1"; return 1
}

# Only one file is open at a time, so there is at most one lock file to show.
lockfile() { cat "$WORK/shared/shfs/$UUID/locks/"*.json 2>/dev/null; }

shfs mkfs "$IMG" --size 10G >/dev/null
UUID=$(shfs dump "$IMG" | awk '/fs_uuid/ {print $2}')
members pve1 1 1 1
members pve2 1 1 1
start_daemon pve1 "$WORK/a"
start_daemon pve2 "$WORK/b"
A=$WORK/a B=$WORK/b

step "Mount auf beiden Nodes"
check "mounts/pve1.json und mounts/pve2.json" \
    test -f "$WORK/shared/shfs/$UUID/mounts/pve1.json" -a -f "$WORK/shared/shfs/$UUID/mounts/pve2.json"
expect_err "schon gemountet" "zweiter Daemon auf pve1" \
    timeout 10 shfs mount "$IMG" "$WORK/a2" --coord pve --pve-root "$WORK/pve-pve1"

step "Reader/Writer-Locks über Lock-Dateien"
check "qemu-img create -f qcow2" qemu-img create -q -f qcow2 "$A/vm01.qcow2" 1G
open_fd 3 ">>" "$A/vm01.qcow2"
lockfile | grep -q '"writer": "pve1"' && ok "Lock-Datei: writer pve1" || fail "Lock-Datei: $(lockfile)"
expect_err "busy" "zweites schreibendes open auf pve2" bash -c "echo x >> '$B/vm01.qcow2'"
expect_err "busy" "lesendes open auf pve2" cat "$B/vm01.qcow2"
exec 3>&-
open_fd 3 "<" "$A/vm01.qcow2"
open_fd 4 "<" "$B/vm01.qcow2"
lockfile | grep -q '"pve2": 1' && ok "zwei Reader in der Lock-Datei" || fail "Lock-Datei: $(lockfile)"
expect_err "busy" "schreibendes open auf pve1, während pve2 liest" bash -c "echo x >> '$A/vm01.qcow2'"
exec 3<&- 4<&-
# Both releases may arrive at the same moment. One of them then finds the meta lock taken
# and retries after a second, like PVE's cfs_lock.
for _ in $(seq 30); do [ -z "$(ls -A "$WORK/shared/shfs/$UUID/locks")" ] && break; sleep 0.1; done
LEFT=$(ls -A "$WORK/shared/shfs/$UUID/locks")
[ -z "$LEFT" ] && ok "Lock-Datei nach dem Schließen gelöscht" || fail "Lock-Datei bleibt: $LEFT $(lockfile)"
check "dd 200 MiB auf pve2" dd if=/dev/urandom of="$B/vm02.raw" bs=1M count=200 status=none conv=fsync
check "Inhalt auf pve1 identisch" cmp -s "$A/vm02.raw" "$B/vm02.raw"

step "Quorum-Verlust auf pve1: EIO nach höchstens 4 s"
open_fd 3 ">>" "$A/vm02.raw"
members pve1 0 1 0
T0=$(date +%s.%N)
while echo x >&3 2>/dev/null; do
    sleep 0.2
    [ "$(echo "$(date +%s.%N) - $T0 > 10" | bc)" = 1 ] && break
done
DT=$(echo "$(date +%s.%N) - $T0" | bc)
if [ "$(echo "$DT <= 5.5" | bc)" = 1 ]; then ok "EIO nach ${DT%.*} s"; else fail "EIO erst nach $DT s"; fi
exec 3>&-

step "pve1 offline: pve2 übernimmt nach etwa 30 s Karenzzeit"
members pve2 1 0 1
T0=$(date +%s)
expect_err "busy" "direkt danach ist die Datei noch gesperrt" bash -c "echo x >> '$B/vm02.raw'"
while ! (echo x >> "$B/vm02.raw") 2>/dev/null; do
    sleep 1
    [ $(( $(date +%s) - T0 )) -gt 45 ] && break
done
DT=$(( $(date +%s) - T0 ))
if [ $DT -ge 28 ] && [ $DT -le 34 ]; then ok "Lock nach ${DT} s frei (Karenzzeit 30 s)"
else fail "Lock nach ${DT} s frei, erwartet etwa 30 s"; fi

step "pve1 bekommt das Quorum zurück und registriert sich neu"
members pve1 1 1 1
members pve2 1 1 1
for _ in $(seq 50); do grep -q "neu registriert" "$WORK/pve1.log" && break; sleep 0.1; done
grep -q "neu registriert" "$WORK/pve1.log" && ok "pve1 neu registriert" || fail "pve1 nicht neu registriert"
check "neues open auf pve1 geht wieder" cmp -s "$A/vm02.raw" "$B/vm02.raw"

step "Aufräumen und fsck"
stop_daemon "$A"; stop_daemon "$B"
wait 2>/dev/null
check "mounts/ leer nach Unmount" bash -c "[ -z \"\$(ls '$WORK/shared/shfs/$UUID/mounts')\" ]"
check "locks/ leer nach Unmount" bash -c "[ -z \"\$(ls -A '$WORK/shared/shfs/$UUID/locks')\" ]"
FSCK=$(shfs fsck "$IMG"); echo "  $FSCK"
grep -q sauber <<<"$FSCK" && ok "fsck sauber" || fail "fsck"

echo
if [ $FAILS -eq 0 ]; then echo "ALLE PVE-INTEGRATIONSTESTS BESTANDEN"; else echo "$FAILS FEHLER"; fi
exit $FAILS
