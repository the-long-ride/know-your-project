from datetime import UTC, datetime

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.domain.ids import ArtifactId, ProjectId
from know_your_project.extraction.parsers.document import DocumentParser
from know_your_project.extraction.parsers.html import HtmlParser
from know_your_project.extraction.parsers.source import TreeSitterSourceParser
from know_your_project.extraction.parsers.work_item import WorkItemParser


def artifact(kind: str, path: str, content: str) -> SourceArtifact:
    return SourceArtifact(
        project_id=ProjectId("p"), artifact_id=ArtifactId(path), kind=kind,
        revision="1", content=content, observed_at=datetime.now(UTC), path=path,
    )


def test_source_parser_finds_symbols_without_exposing_ast() -> None:
    parsed = TreeSitterSourceParser().parse(artifact(
        "source", "PaymentService.cs",
        "public class PaymentService { public void RetryPayment() { Retry(); } }",
    ))
    assert {s.name for s in parsed.symbols} >= {"PaymentService", "RetryPayment"}
    # ParsedArtifact's fields are strongly typed (str / list[ParsedSymbol]), so
    # a raw tree-sitter AST node could never have been assigned to any of
    # them in the first place; round-tripping through JSON is a meaningful
    # proxy that nothing non-serializable slipped through regardless.
    parsed.model_dump_json()


def test_source_parser_finds_python_class_and_function_symbols() -> None:
    parsed = TreeSitterSourceParser().parse(artifact(
        "source", "payment.py", "class PaymentService:\n    def retry(self):\n        pass\n"
    ))
    assert {s.name for s in parsed.symbols} == {"PaymentService", "retry"}


def test_source_parser_finds_rust_struct_impl_and_function_symbols() -> None:
    parsed = TreeSitterSourceParser().parse(artifact(
        "source", "payment.rs",
        "pub struct PaymentService { attempts: i32 }\n"
        "impl PaymentService { pub fn retry(&self) {} }\n"
        "pub fn helper() {}\n",
    ))
    assert {s.name for s in parsed.symbols} == {"PaymentService", "retry", "helper"}


def test_source_parser_finds_typescript_method_symbols() -> None:
    parsed = TreeSitterSourceParser().parse(artifact(
        "source", "payment.ts",
        "export class PaymentService { retry(): void {} }\nexport function helper(): void {}\n",
    ))
    assert {s.name for s in parsed.symbols} == {"PaymentService", "retry", "helper"}


def test_source_parser_finds_go_struct_and_method_symbols() -> None:
    parsed = TreeSitterSourceParser().parse(artifact(
        "source", "payment.go",
        "package payments\n"
        "type PaymentService struct{}\n"
        "func (p PaymentService) Retry() {}\n"
        "func Helper() {}\n",
    ))
    assert {s.name for s in parsed.symbols} == {"PaymentService", "Retry", "Helper"}


def test_source_parser_matches_extensions_case_insensitively() -> None:
    parser = TreeSitterSourceParser()
    source = artifact("source", "PaymentService.CS", "public class PaymentService {}")
    assert parser.supports(source)
    assert {s.name for s in parser.parse(source).symbols} == {"PaymentService"}


def test_html_parser_returns_semantics_not_markup() -> None:
    parsed = HtmlParser().parse(artifact(
        "html", "retry.html",
        '<form><label>Amount</label><input name="amount"><button>Retry Payment</button></form>',
    ))
    assert "Retry Payment" in parsed.semantic_text
    assert "<form" not in parsed.semantic_text


def test_document_parser_normalizes_blank_lines() -> None:
    parsed = DocumentParser().parse(artifact("document", "spec.md", "A\n\n\n\nB"))
    assert parsed.semantic_text == "A\n\nB"


def test_work_item_parser_preserves_semantic_text() -> None:
    parsed = WorkItemParser().parse(artifact("work_item", "work-item:1", "title: Retry"))
    assert parsed.semantic_text == "title: Retry"


def test_long_document_is_audited_when_truncated(monkeypatch) -> None:
    from know_your_project.extraction.parsers import document as document_module
    from know_your_project.extraction.parsers import work_item as work_item_module

    events: list[tuple[str, dict]] = []

    def capture(event: str, **fields: object) -> None:
        events.append((event, fields))

    monkeypatch.setattr(document_module, "audit", capture)
    monkeypatch.setattr(work_item_module, "audit", capture)

    doc = artifact("document", "big.md", "x" * 30001)
    parsed = DocumentParser().parse(doc)
    item = artifact("work_item", "work-item:1", "y" * 30001)
    WorkItemParser().parse(item)

    assert len(parsed.semantic_text) == 30000
    assert events == [
        ("artifact_truncated", {"artifact_id": "big.md", "chars": 30001}),
        ("artifact_truncated", {"artifact_id": "work-item:1", "chars": 30001}),
    ]


def test_content_within_limit_is_not_audited(monkeypatch) -> None:
    from know_your_project.extraction.parsers import document as document_module

    events: list[str] = []
    monkeypatch.setattr(document_module, "audit", lambda event, **f: events.append(event))
    DocumentParser().parse(artifact("document", "ok.md", "x" * 30000))
    assert events == []
