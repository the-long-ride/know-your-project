# PyInstaller spec for the `kyp` executable. Build with scripts/build_exe.ps1
# (or: uv run pyinstaller packaging/kyp.spec --noconfirm).
# -*- mode: python -*-
from PyInstaller.utils.hooks import collect_all, collect_submodules

datas, binaries, hiddenimports = [], [], []

# Packages that load data files, native grammars or plugins by name at
# runtime, which PyInstaller's import analysis can't see.
for package in (
    "know_your_project",
    "tree_sitter_language_pack",
    "graphiti_core",
    "mcp",
    "keyring",
    "tiktoken",
    "tiktoken_ext",
):
    try:
        package_datas, package_binaries, package_hidden = collect_all(package)
    except Exception:  # an optional package that isn't installed
        continue
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hidden

hiddenimports += collect_submodules("uvicorn")
hiddenimports += ["keyring.backends.Windows", "keyring.backends.SecretService",
                  "keyring.backends.macOS"]

a = Analysis(
    ["../src/know_your_project/__main__.py"],
    pathex=["../src"],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "pytest", "mypy", "ruff"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="kyp",
    console=True,
    upx=False,
)
