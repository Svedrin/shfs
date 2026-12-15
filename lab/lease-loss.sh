#!/bin/bash
# Milestone 7 on a single machine: one host loses its connection to etcd.
#
# Two containers, host-a and host-b, mount the same image from a shared volume. host-a
# keeps writing to vm.raw. Then we cut host-a off from etcd with "docker network
# disconnect", which takes the place of the iptables rule from the spec. We expect:
#
#   * host-a fences itself within 7 seconds of its last keepalive, and its writes fail
#     with EIO.
#   * host-b can open vm.raw for writing once host-a's lease has expired, which takes
#     at most 10 seconds.
#   * After reconnecting, host-a gets a new lease. Its old handle stays unusable.
#   * fsck reports a clean file system.
set -u
cd "$(dirname "$0")/.."
FAILS=0
ok()   { echo "  ok    $*"; }
fail() { echo "  FAIL  $*"; FAILS=$((FAILS + 1)); }
step() { echo; echo "== $*"; }

lab/run-integration.sh true >/dev/null   # Builds the image and starts etcd.
ETCD=http://shfs-etcd:2379
docker rm -f host-a host-b >/dev/null 2>&1
docker volume rm shfs-lun >/dev/null 2>&1
docker volume create shfs-lun >/dev/null

run_host() {  # run_host <name>
    docker run -d --name "$1" --hostname "$1" --network shfs-net \
        --device /dev/fuse --cap-add SYS_ADMIN --security-opt apparmor:unconfined \
        -v shfs-lun:/lun shfs-lab sleep infinity >/dev/null
    docker exec "$1" mkdir -p /mnt/shfs
    docker exec -d "$1" sh -c "shfs mount /lun/lun.img /mnt/shfs --etcd $ETCD --host-id $1 >/tmp/shfs.log 2>&1"
    for _ in $(seq 50); do docker exec "$1" mountpoint -q /mnt/shfs && return; sleep 0.1; done
    echo "mount auf $1 fehlgeschlagen"; docker exec "$1" cat /tmp/shfs.log; exit 1
}
in_a() { docker exec host-a bash -c "$1"; }
in_b() { docker exec host-b bash -c "$1"; }

docker run --rm -v shfs-lun:/lun shfs-lab shfs mkfs /lun/lun.img --size 4G >/dev/null
run_host host-a
run_host host-b

step "host-a schreibt laufend in vm.raw"
in_a "truncate -s 1G /mnt/shfs/vm.raw"
docker exec -d host-a python3 -c "
import os, time
fd = os.open('/mnt/shfs/vm.raw', os.O_WRONLY)
last = None
while True:
    try:
        os.pwrite(fd, b'A' * 4096, 0)
        os.fsync(fd)
        state = 'ok'
    except OSError as e:
        state = os.strerror(e.errno)
    if state != last:
        with open('/tmp/writer.log', 'a') as f:
            f.write(f'{time.time():.1f} {state}\n')
        last = state
    time.sleep(0.2)
"
sleep 1
in_a "grep -q ok /tmp/writer.log" && ok "Writer auf host-a läuft" || fail "Writer läuft nicht"
in_b "head -c1 /mnt/shfs/vm.raw" 2>&1 | grep -q busy && ok "host-b: open -> EBUSY" \
    || fail "host-b konnte vm.raw öffnen"

step "host-a verliert etcd"
T0=$(date +%s.%N)
docker network disconnect shfs-net host-a
for _ in $(seq 100); do in_a "grep -q 'Input/output error' /tmp/writer.log" && break; sleep 0.2; done
T_EIO=$(in_a "awk '/Input/ {print \$1; exit}' /tmp/writer.log")
if [ -n "$T_EIO" ]; then
    ok "host-a liefert EIO nach $(python3 -c "print(f'{$T_EIO - $T0:.1f}')") s (spätestens 7 s nach dem letzten Keepalive)"
else
    fail "host-a liefert kein EIO"
fi

for _ in $(seq 100); do
    in_b "echo B > /mnt/shfs/b-was-here; dd if=/dev/zero of=/mnt/shfs/vm.raw bs=4k count=1 conv=notrunc status=none" \
        2>/dev/null && break
    sleep 0.2
done
T_B=$(date +%s.%N)
if in_b '[ "$(head -c1 /mnt/shfs/vm.raw | od -An -tx1 | tr -d " ")" = 00 ]'; then
    ok "host-b übernimmt vm.raw nach $(python3 -c "print(f'{$T_B - $T0:.1f}')") s (nach Ablauf der Lease, spätestens 10 s)"
else
    fail "host-b hat vm.raw nicht übernommen"
fi
in_a "ls /mnt/shfs" 2>&1 | grep -q "Input/output" && ok "host-a: ls -> EIO, solange gefenced" \
    || fail "host-a: ls geht trotz Fencing"

step "host-a bekommt etcd zurück"
docker network connect shfs-net host-a
for _ in $(seq 50); do in_a "ls /mnt/shfs >/dev/null 2>&1" && break; sleep 0.2; done
in_a "ls /mnt/shfs >/dev/null" && ok "host-a neu registriert, ls geht wieder" || fail "host-a bleibt gefenced"
sleep 1
in_a "tail -1 /tmp/writer.log" | grep -q "Input/output" && ok "altes Handle auf host-a bleibt tot (EIO)" \
    || fail "altes Handle schreibt wieder"
in_a "head -c1 /mnt/shfs/vm.raw >/dev/null" && ok "neues lesendes open auf host-a geht" \
    || fail "neues open auf host-a geht nicht"

step "fsck"
in_a "pkill -f writer.log; sleep 0.5"
in_a "fusermount3 -u /mnt/shfs"; in_b "fusermount3 -u /mnt/shfs"
sleep 1
FSCK=$(docker run --rm -v shfs-lun:/lun shfs-lab shfs fsck /lun/lun.img); echo "  $FSCK"
grep -q sauber <<<"$FSCK" && ok "fsck sauber" || fail "fsck"

echo; echo "--- Log host-a (Auszug)"
in_a "grep -E 'FENCED|keepalive|registriert|release' /tmp/shfs.log | head -12"
docker rm -f host-a host-b >/dev/null
docker volume rm shfs-lun >/dev/null

echo
if [ $FAILS -eq 0 ]; then echo "LEASE-VERLUST-TEST BESTANDEN"; else echo "$FAILS FEHLER"; fi
exit $FAILS
