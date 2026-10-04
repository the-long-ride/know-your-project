""".NET project files (.csproj) -> project structure facts, no LLM.

Handles both SDK-style and legacy (MSBuild 2003 namespace) project files.
Facts, with the project name (the file name) as subject:

- ``targets framework`` -> "net8.0" (or "net8.0; net48", or legacy "v4.7.2")
- ``output type`` -> "Exe"
- ``uses package [Newtonsoft.Json]`` -> "13.0.3", object_ref the package
- ``uses assembly [Some.Library]`` -> "2.1.0.0" (legacy <Reference> with a version)
- ``references project [Bravo.Core]`` -> "Bravo.Core", object_ref the project
"""

import xml.etree.ElementTree as ET

from know_your_project.domain.artifacts import FactCandidate, SourceArtifact
from know_your_project.extraction.models import DeterministicFacts

from ._common import file_name, git_provenance, local_name, make_fact, parse_xml

PROJECT_SUFFIX = ".csproj"


def is_project_path(path: str) -> bool:
    return path.casefold().endswith(PROJECT_SUFFIX)


def _children(root: ET.Element, name: str) -> list[ET.Element]:
    return [e for e in root.iter() if local_name(e.tag) == name]


def _text(root: ET.Element, name: str) -> list[str]:
    return [e.text.strip() for e in _children(root, name) if e.text and e.text.strip()]


def _version(element: ET.Element) -> str:
    version = element.get("Version") or element.get("VersionOverride")
    if not version:
        child = next((c for c in element if local_name(c.tag) == "Version"), None)
        version = child.text if child is not None else None
    # Central package management keeps the version in Directory.Packages.props.
    return (version or "").strip() or "centrally managed"


def _project_name(include: str) -> str:
    name = file_name(include)
    return name.rsplit(".", 1)[0] if "." in name else name


class CsprojParser:
    def supports(self, artifact: SourceArtifact) -> bool:
        return bool(artifact.path and is_project_path(artifact.path))

    def parse(self, artifact: SourceArtifact) -> DeterministicFacts:
        if artifact.path is None:
            raise ValueError("project path required")
        root = parse_xml(artifact.content)
        if root is None:
            return DeterministicFacts()
        project = file_name(artifact.path)[: -len(PROJECT_SUFFIX)]
        provenance = git_provenance(artifact)
        frameworks: list[str] = []
        for value in [
            *_text(root, "TargetFramework"),
            *_text(root, "TargetFrameworks"),
            *_text(root, "TargetFrameworkVersion"),
        ]:
            frameworks.extend(f.strip() for f in value.split(";") if f.strip())
        facts: list[FactCandidate | None] = [
            make_fact(project, "targets framework", "; ".join(dict.fromkeys(frameworks)), provenance),
            make_fact(project, "output type", next(iter(_text(root, "OutputType")), ""), provenance),
        ]
        for package in _children(root, "PackageReference"):
            name = (package.get("Include") or package.get("Update") or "").strip()
            if name:
                facts.append(make_fact(
                    project, f"uses package [{name}]", _version(package), provenance,
                    object_ref=name,
                ))
        for reference in _children(root, "Reference"):
            # Legacy: Include="Name, Version=1.2.3.4, Culture=neutral, ..."
            name, *details = [p.strip() for p in (reference.get("Include") or "").split(",")]
            version = next(
                (d.split("=", 1)[1] for d in details if d.casefold().startswith("version=")), None
            )
            if name and version:
                facts.append(make_fact(project, f"uses assembly [{name}]", version, provenance))
        for reference in _children(root, "ProjectReference"):
            include = (reference.get("Include") or "").strip()
            if include:
                target = _project_name(include)
                facts.append(make_fact(
                    project, f"references project [{target}]", target, provenance,
                    object_ref=target,
                ))
        return DeterministicFacts(facts=[f for f in facts if f is not None])
