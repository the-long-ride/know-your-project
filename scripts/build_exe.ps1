# Builds dist/kyp.exe, a single-file executable of the `kyp` CLI (which also
# serves the web UI). Run from the repository root:
#   pwsh scripts/build_exe.ps1
$ErrorActionPreference = "Stop"
uv sync --frozen
uv run pyinstaller packaging/kyp.spec --noconfirm --distpath dist --workpath build/pyinstaller
& dist/kyp.exe --help
Write-Host "Built dist/kyp.exe"
