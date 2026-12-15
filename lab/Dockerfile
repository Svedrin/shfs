# Test environment for the FUSE integration tests. Two daemons in one container
# simulate two hosts.
FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends fuse3 qemu-utils procps curl bc \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY pyproject.toml ./
COPY shfs ./shfs
RUN pip install --no-cache-dir -e '.[test]'
COPY tests ./tests
COPY lab ./lab
