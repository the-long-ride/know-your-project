"""Repository paths that are never collected: vendored, generated or build output.

Excluded files are never downloaded and never reach a parser or the LLM.

Pattern syntax (matched case-insensitively against the repository path):

- ``name/``: a directory with this name (or path, e.g. ``wwwroot/lib/``) at
  any depth: ``node_modules/`` excludes ``/web/node_modules/x/y.js``
- a pattern without ``/``: a file name glob, e.g. ``*.min.js``
- any other pattern: a glob over the whole path; ``*`` matches across
  directories, and a leading ``**/`` or ``*/`` is optional

To extend the defaults, pass ``(*DEFAULT_EXCLUDED_PATTERNS, *extra)``.

On TypeScript declarations (.d.ts): kept. Third-party declarations live in
``node_modules/@types`` or NuGet's ``Scripts/typings/`` (both excluded), and
generated ones in build output (``dist/``, ``bin/``, ``obj/``, excluded), so
the .d.ts files left are the project's own contracts (global typings,
declared modules, API models), which are worth indexing.

``libs/`` is deliberately not excluded: in an Nx Angular workspace it holds
the project's own libraries. Only folders that are vendored by convention
are listed.
"""

import fnmatch
from collections.abc import Iterable
from functools import lru_cache

DEFAULT_EXCLUDED_PATTERNS: tuple[str, ...] = (
    # Package managers and vendored third-party code.
    "node_modules/",
    "bower_components/",
    "jspm_packages/",
    "wwwroot/lib/",
    # A bare "vendor/" is not listed: matching is case-insensitive, and a
    # business app can well have its own Vendor feature (Views/Vendor/).
    "wwwroot/vendor/",
    "assets/vendor/",
    "scripts/vendor/",
    "content/vendor/",
    "third_party/",
    "thirdparty/",
    "third-party/",
    # DefinitelyTyped declarations installed by NuGet.
    "scripts/typings/",
    # Build output and tool caches.
    "bin/",
    "obj/",
    "dist/",
    ".angular/",
    # Generated WCF / OpenAPI client proxies.
    "service references/",
    "connected services/",
    # Minified, bundled and source-map files.
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.bcmap",
    "*.bundle.js",
    "*.chunk.js",
    # Generated C#: resx/designer code (the .resx itself is indexed), source
    # generator and XAML output.
    "*.designer.cs",
    "*.g.cs",
    "*.g.i.cs",
    "*.generated.cs",
    # Lock files.
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "packages.lock.json",
)


def _normalized_path(path: str) -> str:
    return "/" + path.replace("\\", "/").strip("/").casefold()


@lru_cache(maxsize=64)
def _compile(patterns: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(file-name globs, whole-path globs), all casefolded."""
    names: list[str] = []
    paths: list[str] = []
    for raw in patterns:
        pattern = raw.strip().replace("\\", "/").casefold()
        while pattern.startswith(("**/", "*/")):
            pattern = pattern.split("/", 1)[1]
        pattern = pattern.replace("**", "*")
        if not pattern or pattern == "/":
            continue
        if pattern.endswith("/"):
            paths.append("*/" + pattern.strip("/") + "/*")
        elif "/" not in pattern:
            names.append(pattern)
        elif pattern.startswith("/"):
            paths.append(pattern)
        else:
            paths.append("*/" + pattern)
    return tuple(names), tuple(paths)


def is_excluded(path: str, patterns: Iterable[str] = DEFAULT_EXCLUDED_PATTERNS) -> bool:
    names, paths = _compile(tuple(patterns))
    normalized = _normalized_path(path)
    name = normalized.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(name, p) for p in names) or any(
        fnmatch.fnmatchcase(normalized, p) for p in paths
    )
