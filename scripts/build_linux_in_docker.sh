#!/usr/bin/env sh
# Builds a Linux dist/linux/kyp from any machine with Docker (e.g. Windows),
# by running scripts/build_exe.sh inside a Debian-based Python container.
# The binary links against that image's glibc, so it runs on distributions
# with the same or a newer glibc (Debian 12+, Ubuntu 22.04+, RHEL 9+).
# Run from the repository root:
#   sh scripts/build_linux_in_docker.sh
set -eu
docker run --rm \
  -v "$(pwd)":/src:ro \
  -v "$(pwd)/dist/linux":/out \
  python:3.12-slim-bookworm \
  sh -c '
    set -eu
    apt-get update -qq && apt-get install -y -qq binutils >/dev/null
    pip install -q uv
    cp -r /src /build && cd /build && rm -rf .venv dist build
    sh scripts/build_exe.sh
    cp dist/kyp /out/kyp
  '
echo "Built dist/linux/kyp"
