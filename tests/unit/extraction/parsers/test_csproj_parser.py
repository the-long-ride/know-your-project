from datetime import UTC, datetime

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.domain.ids import ArtifactId, ProjectId
from know_your_project.extraction.parsers.csproj import CsprojParser

SDK_PROJECT = r"""<Project Sdk="Microsoft.NET.Sdk.Web">
  <PropertyGroup>
    <TargetFrameworks>net8.0;net48</TargetFrameworks>
    <OutputType>Exe</OutputType>
  </PropertyGroup>
  <ItemGroup>
    <PackageReference Include="Newtonsoft.Json" Version="13.0.3" />
    <PackageReference Include="Serilog"><Version>3.1.1</Version></PackageReference>
    <PackageReference Include="Polly" />
    <ProjectReference Include="..\..\Core\Sample.Core\Sample.Core.csproj" />
  </ItemGroup>
</Project>
"""
LEGACY_PROJECT = r"""<?xml version="1.0" encoding="utf-8"?>
<Project ToolsVersion="15.0" xmlns="http://schemas.microsoft.com/developer/msbuild/2003">
  <PropertyGroup><TargetFrameworkVersion>v4.7.2</TargetFrameworkVersion></PropertyGroup>
  <ItemGroup>
    <Reference Include="Sample.Library, Version=2.1.0.0, Culture=neutral" />
    <Reference Include="System.Web" />
    <ProjectReference Include="..\Sample.Data\Sample.Data.csproj">
      <Name>Sample.Data</Name>
    </ProjectReference>
  </ItemGroup>
</Project>
"""


def _artifact(path: str, content: str) -> SourceArtifact:
    return SourceArtifact(
        project_id=ProjectId("p"), artifact_id=ArtifactId(f"git:r:{path}"), kind="source",
        revision="1", content=content, observed_at=datetime.now(UTC), path=path,
    )


def _facts(path: str, content: str) -> dict[tuple[str, str], tuple[str, str | None]]:
    parsed = CsprojParser().parse(_artifact(path, content))
    return {(f.subject, f.predicate): (f.value, f.object_ref) for f in parsed.facts}


def test_sdk_style_project() -> None:
    assert _facts("/Web/Sample.Web/Sample.Web.csproj", SDK_PROJECT) == {
        ("Sample.Web", "targets framework"): ("net8.0; net48", None),
        ("Sample.Web", "output type"): ("Exe", None),
        ("Sample.Web", "uses package [Newtonsoft.Json]"): ("13.0.3", "Newtonsoft.Json"),
        ("Sample.Web", "uses package [Serilog]"): ("3.1.1", "Serilog"),
        ("Sample.Web", "uses package [Polly]"): ("centrally managed", "Polly"),
        ("Sample.Web", "references project [Sample.Core]"): ("Sample.Core", "Sample.Core"),
    }


def test_legacy_project_with_msbuild_namespace() -> None:
    assert _facts("/Legacy/Sample.Legacy.csproj", LEGACY_PROJECT) == {
        ("Sample.Legacy", "targets framework"): ("v4.7.2", None),
        ("Sample.Legacy", "uses assembly [Sample.Library]"): ("2.1.0.0", None),
        ("Sample.Legacy", "references project [Sample.Data]"): ("Sample.Data", "Sample.Data"),
    }


def test_no_fact_leaks_a_path() -> None:
    parsed = CsprojParser().parse(_artifact("/Web/Sample.Web/Sample.Web.csproj", SDK_PROJECT))
    assert not any("\\" in f.value or "/" in f.value for f in parsed.facts)
