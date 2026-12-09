#!/bin/bash
# Baut die Testumgebung und führt lab/integration.sh (oder den übergebenen Befehl) in einem
# Container aus. Die etcd-URL steht dort in $SHFS_TEST_ETCD, z. B.:
#
#   lab/run-integration.sh                 # FUSE-Integrationstest, zwei Daemons
#   lab/run-integration.sh pytest -q       # alle Unit-Tests inkl. etcd
# etcd läuft in einem eigenen Container im Docker-Netz shfs-net.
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

# FUSE im Container: /dev/fuse durchreichen, SYS_ADMIN für mount(2).
exec docker run --rm --network shfs-net \
    --device /dev/fuse --cap-add SYS_ADMIN --security-opt apparmor:unconfined \
    -e SHFS_TEST_ETCD=http://shfs-etcd:2379 \
    shfs-lab "${@:-lab/integration.sh}"
