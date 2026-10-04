from datetime import UTC, datetime

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.domain.ids import ArtifactId, ProjectId
from know_your_project.extraction.parsers.resx import ResxParser, resource_set_and_culture

RESX = """﻿<?xml version="1.0" encoding="utf-8"?>
<root>
  <xsd:schema id="root" xmlns="" xmlns:xsd="http://www.w3.org/2001/XMLSchema" />
  <resheader name="resmimetype"><value>text/microsoft-resx</value></resheader>
  <data name="Save" xml:space="preserve">
    <value>Lagre</value><comment>Primary button</comment>
  </data>
  <data name="Invoice_Send" xml:space="preserve"><value>Send faktura</value></data>
  <data name="Empty" xml:space="preserve"><value></value></data>
  <data name="Logo" type="System.Resources.ResXFileRef, System.Windows.Forms">
    <value>logo.png;System.Drawing.Bitmap, System.Drawing</value>
  </data>
  <data name="Icon" mimetype="application/x-microsoft.net.object.bytearray.base64">
    <value>AAABAAEAEBAAAAEAIABoBAAAFgAAACgAAAAQAAAAIAAAAAEAIAAAAAAAAAQAAA==</value>
  </data>
</root>
"""


def _artifact(path: str, content: str) -> SourceArtifact:
    return SourceArtifact(
        project_id=ProjectId("p"), artifact_id=ArtifactId(f"git:r:{path}"), kind="source",
        revision="1", content=content, observed_at=datetime.now(UTC), path=path,
        repository="r", commit_sha="c" * 40,
    )


def test_culture_and_resource_set_come_from_the_file_name() -> None:
    assert resource_set_and_culture("/Core/Resources/Common.nb-NO.resx") == ("Common", "nb-NO")
    assert resource_set_and_culture("/Core/Resources/Common.resx") == ("Common", "default")
    assert resource_set_and_culture("/Views.Invoice.Send.en.resx") == ("Views.Invoice.Send", "en")
    # A dotted name whose last part is not a culture is all resource set.
    assert resource_set_and_culture("/Strings.Errors.resx") == ("Strings.Errors", "default")


def test_one_translation_fact_per_string_key_with_comments() -> None:
    parsed = ResxParser().parse(_artifact("/Core/Resources/Common.nb-NO.resx", RESX))
    facts = {(f.subject, f.predicate): f for f in parsed.facts}
    # Empty values and non-string resources (file refs, binary) are skipped.
    assert set(facts) == {
        ("Common.Save", "translation [nb-NO]"),
        ("Common.Save", "translator comment [nb-NO]"),
        ("Common.Invoice_Send", "translation [nb-NO]"),
    }
    save = facts["Common.Save", "translation [nb-NO]"]
    assert save.value == "Lagre"
    assert save.confidence == 1.0
    assert save.provenance.source_kind == "git"
    assert save.provenance.path == "/Core/Resources/Common.nb-NO.resx"
    assert facts["Common.Save", "translator comment [nb-NO]"].value == "Primary button"


def test_neutral_file_uses_the_default_culture() -> None:
    parsed = ResxParser().parse(_artifact("/Core/Resources/Common.resx", RESX))
    assert "translation [default]" in {f.predicate for f in parsed.facts}


def test_entity_declarations_are_refused_not_expanded() -> None:
    hostile = (
        '<?xml version="1.0"?><!DOCTYPE root [<!ENTITY a "boom">]>'
        '<root><data name="X"><value>&a;</value></data></root>'
    )
    assert ResxParser().parse(_artifact("/Evil.resx", hostile)).facts == []


def test_malformed_xml_yields_no_facts() -> None:
    assert ResxParser().parse(_artifact("/Broken.resx", "<root><data")).facts == []


def test_supports_only_resx() -> None:
    parser = ResxParser()
    assert parser.supports(_artifact("/A/Common.RESX", ""))
    assert not parser.supports(_artifact("/A/Common.cs", ""))
