#!/usr/bin/env sh
# Builds dist/kyp, a single-file executable of the `kyp` CLI (which also
# serves the web UI), for the OS it runs on: PyInstaller can't cross-compile,
# so build on Linux for Linux (or use scripts/build_linux_in_docker.sh).
# Run from the repository root:
#   sh scripts/build_exe.sh
set -eu
uv sync --frozen
uv run pyinstaller packaging/kyp.spec --noconfirm --distpath dist --workpath build/pyinstaller
./dist/kyp --help
echo "Built dist/kyp"
