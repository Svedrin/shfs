#!/bin/bash
# Builds the test image and runs lab/integration.sh, or the given command, in a
# container. The container finds the etcd URL in $SHFS_TEST_ETCD. Examples:
#
#   lab/run-integration.sh                 # FUSE integration test with two daemons
#   lab/run-integration.sh pytest -q       # all unit tests, including the etcd tests
#
# etcd runs in a container of its own, on the Docker network shfs-net.
set -eu
cd "$(dirname "$0")/.."
ETCD_IMAGE=${ETCD_IMAGE:-gcr.io/etcd-development/etcd:v3.5.17}

docker network inspect shfs-net >/dev/null 2>&1 || docker network create shfs-net >/dev/null
if ! docker ps --format '{{.Names}}' | grep -qx shfs-etcd; then
    docker rm -f shfs-etcd >/dev/null 2>&1 || true
    docker run -d --name shfs-etcd --network shfs-net "$ETCD_IMAGE" /usr/local/bin/etcd \
        --listen-client-urls http://0.0.0.0:2379 \
        --advertise-client-urls http://shfs-etcd:2379 >/dev/null
fi
docker build -q -t shfs-lab -f lab/Dockerfile . >/dev/null

# FUSE inside a container needs the /dev/fuse device, and the SYS_ADMIN capability
# for the mount system call. AppArmor's default Docker profile blocks mount as well.
exec docker run --rm --network shfs-net \
    --device /dev/fuse --cap-add SYS_ADMIN --security-opt apparmor:unconfined \
    -e SHFS_TEST_ETCD=http://shfs-etcd:2379 \
    shfs-lab "${@:-lab/integration.sh}"
