from typing import Literal

from tree_sitter_language_pack import get_parser

from know_your_project.domain.artifacts import Provenance, SourceArtifact
from know_your_project.extraction.models import ParsedArtifact, ParsedSymbol

SourceLanguage = Literal[
    "csharp", "python", "typescript", "tsx", "javascript", "java", "go", "rust"
]
_LANGUAGE: dict[str, SourceLanguage] = {
    ".cs": "csharp", ".py": "python", ".ts": "typescript", ".tsx": "tsx",
    ".js": "javascript", ".java": "java", ".go": "go", ".rs": "rust",
}
# The extensions this parser claims to support (extraction/service.py raises
# UnsupportedArtifactError for anything outside this set, rather than
# silently reporting zero facts) must stay in lockstep with `_LANGUAGE`. This
# is the single canonical source-extension list; other modules that need it
# (e.g. ingestion/reconciliation.py) import SOURCE_SUFFIXES from here instead
# of maintaining their own copy.
SOURCE_SUFFIXES: tuple[str, ...] = tuple(_LANGUAGE)
# Each node type name is specific to one tree-sitter grammar, so entries for
# different languages never collide despite sharing this one dict. Verified
# against the installed tree-sitter-language-pack grammars for every
# extension in _LANGUAGE — a fixture per language exists in test_parsers.py.
_SYMBOL_TYPES = {
    "class_declaration": "class",  # csharp, java, typescript, tsx, javascript
    "interface_declaration": "interface",  # csharp, java, typescript, tsx
    "method_declaration": "method",  # csharp, java, go
    "function_definition": "function",  # python (both module functions and methods)
    "function_declaration": "function",  # typescript, tsx, javascript, go
    "class_definition": "class",  # python
    "method_definition": "method",  # typescript, tsx, javascript
    "struct_item": "struct",  # rust
    "trait_item": "trait",  # rust
    "function_item": "function",  # rust
    "type_spec": "type",  # go (covers both struct and interface declarations)
}


def _suffix(path: str) -> str | None:
    lower = path.casefold()
    return next((suffix for suffix in _LANGUAGE if lower.endswith(suffix)), None)


class TreeSitterSourceParser:
    def supports(self, artifact: SourceArtifact) -> bool:
        return bool(artifact.path and _suffix(artifact.path))

    def parse(self, artifact: SourceArtifact) -> ParsedArtifact:
        if artifact.path is None:
            raise ValueError("source path required")
        suffix = _suffix(artifact.path)
        if suffix is None:
            raise ValueError(f"unsupported source extension: {artifact.path}")
        raw = artifact.content.encode("utf-8")
        tree = get_parser(_LANGUAGE[suffix]).parse(raw)
        symbols: list[ParsedSymbol] = []
        stack = [tree.root_node]
        while stack:
            node = stack.pop()
            kind = _SYMBOL_TYPES.get(node.type)
            if kind:
                name = node.child_by_field_name("name")
                if name:
                    symbols.append(ParsedSymbol(
                        kind=kind, name=raw[name.start_byte:name.end_byte].decode("utf-8")
                    ))
            stack.extend(node.children)
        inventory = "\n".join(f"{s.kind}: {s.name}" for s in symbols)
        semantic_text = f"{inventory}\n\nSOURCE_WINDOW:\n{artifact.content[:20000]}"
        return ParsedArtifact(
            title=artifact.path, semantic_text=semantic_text, symbols=symbols,
            provenance=Provenance(
                source_kind="git", source_id=str(artifact.artifact_id),
                repository=artifact.repository, path=artifact.path, commit_sha=artifact.commit_sha,
            ),
        )
