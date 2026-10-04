import tomllib
from pathlib import Path


def test_compose_keeps_neo4j_private() -> None:
    text = Path("docker-compose.yml").read_text()
    neo4j = text.split("  app:", 1)[0]
    assert "ports:" not in neo4j
    assert '      - "7687"' in neo4j


def test_compose_override_publishes_neo4j_only_to_loopback() -> None:
    """Widening this to every interface would put the graph database on the
    local network, so every mapping of the Bolt port must name 127.0.0.1."""
    text = Path("docker-compose.override.yml").read_text()
    # Comments are stripped so prose mentioning the port cannot fail the test,
    # and whole lines are checked (not just "- " items) so flow-style
    # `ports: ["7687:7687"]` is caught too.
    mappings = [
        line.split("#", 1)[0] for line in text.splitlines() if "7687" in line.split("#", 1)[0]
    ]
    assert mappings, "the override must still publish the Bolt port to the host"
    for mapping in mappings:
        assert "127.0.0.1:7687:7687" in mapping, mapping


def test_readme_states_security_boundary() -> None:
    text = Path("README.md").read_text()
    required_claims = (
        "## Security boundary",
        "MCP exposes semantic project knowledge only.",
        "It does not expose source files, source snippets,",
        "raw Graphiti episodes, arbitrary graph queries, Cypher, Azure DevOps credentials",
        "Graphiti and Neo4j are private infrastructure.",
        "MCP clients connect only to the Know Your Project",
        "Semantic extraction and embeddings can run entirely on self-hosted model services.",
    )
    for claim in required_claims:
        assert claim in text


def test_dockerfile_does_not_assume_uncommitted_lockfile() -> None:
    text = Path("Dockerfile").read_text()
    if not Path("uv.lock").exists():
        assert "--frozen" not in text


def test_graphiti_dependency_is_pinned_to_tested_minor() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text())
    dependencies = project["project"]["dependencies"]
    assert "graphiti-core>=0.30.2,<0.31" in dependencies
