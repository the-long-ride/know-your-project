import re
from dataclasses import dataclass
from typing import Any

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticUndefined

from know_your_project.domain.environments import Environment

AZURE = "Azure DevOps"
SYNC = "Sync"
INDEXING = "Indexing"
NEO4J = "Neo4j"
MODELS = "Local models"
MCP = "MCP server"
DOCUMENTS = "Documents"
PRIVACY = "Privacy"


def _meta(group: str, *, secret: bool = False) -> dict[str, Any]:
    return {"group": group, "secret": secret}


class Settings(BaseModel):
    """Runtime configuration, stored in the app's settings database and edited
    with `kyp settings` or the web UI; see GUIDELINE.md."""

    model_config = ConfigDict(extra="ignore")

    # Credentials and trust anchors stay required with no default: a shipped
    # default would be either a shared secret anyone can look up, or a trust
    # anchor the operator never chose. Topology and local model names below
    # do default, to the setup GUIDELINE.md documents.
    azdo_organization: AnyHttpUrl = Field(
        description="Organization URL, e.g. https://dev.azure.com/your-organization.",
        json_schema_extra=_meta(AZURE),
    )
    azdo_project: str = Field(
        description="Project name.", json_schema_extra=_meta(AZURE)
    )
    azdo_token: str = Field(
        min_length=8,
        description="Personal access token with Code (read) and Work Items (read).",
        json_schema_extra=_meta(AZURE, secret=True),
    )
    azdo_webhook_secret: str = Field(
        min_length=32,
        description="Shared secret the service hook sends as x-kyp-webhook-secret. "
        "Min 32 characters; generate it.",
        json_schema_extra=_meta(AZURE, secret=True),
    )
    azdo_repositories: str = Field(
        default="",
        description="Comma-separated repository IDs or names. Empty disables Git sync.",
        json_schema_extra=_meta(SYNC),
    )
    # Supersedes a flat tracked-refs list: every ref worth syncing belongs to
    # an environment, and the environment is what a query asks about.
    # Comma-separated "name:ref[:mode]", e.g.
    #   PROD:refs/heads/main:release,DEV:refs/heads/develop
    azdo_environments: str = Field(
        default="PROD:refs/heads/main:release",
        description="Comma-separated name:ref[:mode]; mode is release or head (default). "
        "The first entry is the default for queries.",
        json_schema_extra=_meta(SYNC),
    )
    # Which tags are releases, matched against the full ref name. The default
    # takes final versions (1.01, 3.244.0, v2.1.0) and skips pre-release
    # builds (-alpha/-beta/-rc/...) and sprint or feature tags.
    azdo_release_tag_pattern: str = Field(
        default=r"refs/tags/v?\d+(\.\d+){1,2}",
        description="Regex, matched against the full ref name, for release tags.",
        json_schema_extra=_meta(SYNC),
    )
    # How many of the newest releases, by commit date, to index. A first sync
    # indexes the newest in full and fills the older ones in behind it; older
    # releases than the window are ignored.
    azdo_release_limit: int = Field(
        default=5,
        ge=1,
        description="How many of the newest releases to index.",
        json_schema_extra=_meta(SYNC),
    )
    azdo_work_item_types: str = Field(
        default="Product Backlog Item,User Story,Bug",
        description="Comma-separated work-item types to reconcile.",
        json_schema_extra=_meta(SYNC),
    )
    reconciliation_interval_seconds: int = Field(
        default=300,
        ge=30,
        description="Seconds between background reconciliation passes while serving.",
        json_schema_extra=_meta(SYNC),
    )
    index_exclude_patterns: str = Field(
        default="",
        description="Extra comma-separated glob patterns of paths never to index, on top "
        "of the built-in vendored/generated list.",
        json_schema_extra=_meta(INDEXING),
    )
    index_resource_classes: str = Field(
        default="Common",
        description="Comma-separated .resx resource class names Razor views reference "
        "bare (@Common.Save), so their labels link to the translations.",
        json_schema_extra=_meta(INDEXING),
    )
    neo4j_uri: str = Field(
        default="bolt://localhost:7687", description="Bolt URI.", json_schema_extra=_meta(NEO4J)
    )
    neo4j_user: str = Field(default="neo4j", description="User.", json_schema_extra=_meta(NEO4J))
    neo4j_password: str = Field(
        min_length=8, description="Password.", json_schema_extra=_meta(NEO4J, secret=True)
    )
    local_llm_base_url: AnyHttpUrl = Field(
        default=AnyHttpUrl("http://localhost:11434/v1"),
        description="OpenAI-compatible endpoint; the default is Ollama's.",
        json_schema_extra=_meta(MODELS),
    )
    # Not a credential: self-hosted OpenAI-compatible servers require the
    # header to exist but ignore its value. A real provider fails closed.
    local_llm_api_key: str = Field(
        default="local",
        min_length=1,
        description="Ignored by self-hosted servers; a real key for a hosted provider.",
        json_schema_extra=_meta(MODELS, secret=True),
    )
    local_llm_model: str = Field(
        default="gemma4:e4b", description="Extraction model.", json_schema_extra=_meta(MODELS)
    )
    local_embedding_model: str = Field(
        default="embeddinggemma",
        description="Embedding model.",
        json_schema_extra=_meta(MODELS),
    )
    # Read pictures (screenshots, diagrams) as text, so a vision-capable
    # model is needed; it only loads when document conversion is enabled.
    local_vision_model: str = Field(
        default="gemma4:e4b",
        description=(
            "Vision model that describes images, in Git and in work items, "
            "when document conversion is on."
        ),
        json_schema_extra=_meta(MODELS),
    )
    # A local model on CPU can take minutes on a large file; too low a value
    # fails those artifacts with ReadTimeout.
    local_llm_timeout_seconds: float = Field(
        default=300,
        gt=0,
        description="Seconds to wait for one extraction response.",
        json_schema_extra=_meta(MODELS),
    )
    # On by default. Converted text is sent to the extraction model after redaction
    # (extraction/converters/redaction.py), whose rules must be agreed with the AI team.
    document_conversion_enabled: bool = Field(
        default=True,
        description=(
            "Convert Excel, PDF and image files, in Git and attached to work items, "
            "to text for indexing."
        ),
        json_schema_extra=_meta(DOCUMENTS),
    )
    document_convert_images: bool = Field(
        default=True,
        description=(
            "Describe image files with the vision model when document conversion is on. "
            "Turn off to skip images; repositories with many icons or screenshots are slow."
        ),
        json_schema_extra=_meta(DOCUMENTS),
    )
    document_max_bytes: int = Field(
        default=20 * 1024 * 1024,
        gt=0,
        description=(
            "Largest document or image, in bytes, that is downloaded for conversion "
            "(Git files and work item attachments)."
        ),
        json_schema_extra=_meta(DOCUMENTS),
    )
    spreadsheet_max_rows_per_sheet: int = Field(
        default=500,
        ge=1,
        description="Rows read from each worksheet; the rest of a large sheet is cut off.",
        json_schema_extra=_meta(DOCUMENTS),
    )
    # Both default to false: what they name is masked before it is cached, sent to a
    # model or embedded, so it never reaches the knowledge base.
    collect_secrets: bool = Field(
        default=False,
        description=(
            "Keep API keys, tokens, passwords, connection strings and private keys in indexed "
            "text. When false (the default) they are masked before storage, extraction and "
            "embedding."
        ),
        json_schema_extra=_meta(PRIVACY),
    )
    collect_user_info: bool = Field(
        default=False,
        description=(
            "Keep user information (e-mail addresses, phone numbers, national ids and "
            "@mentions in Azure DevOps work items) in indexed text. When false (the default) "
            "it is masked before storage, extraction and embedding."
        ),
        json_schema_extra=_meta(PRIVACY),
    )
    mcp_jwt_jwks_uri: AnyHttpUrl = Field(
        description="JWKS document that signs MCP bearer tokens.", json_schema_extra=_meta(MCP)
    )
    mcp_jwt_issuer: str = Field(description="Required token issuer.", json_schema_extra=_meta(MCP))
    mcp_jwt_audience: str = Field(
        description="Required token audience.", json_schema_extra=_meta(MCP)
    )
    mcp_resource_server_url: AnyHttpUrl = Field(
        default=AnyHttpUrl("http://127.0.0.1:8000/mcp"),
        description="Public URL of the MCP endpoint.",
        json_schema_extra=_meta(MCP),
    )
    mcp_required_scopes: str = Field(
        default="",
        description="Comma-separated scopes required on every token.",
        json_schema_extra=_meta(MCP),
    )

    @model_validator(mode="after")
    def _environments_are_valid(self) -> "Settings":
        # Parsing here rather than lazily so a malformed environment spec
        # fails at startup instead of on the first query that needs it.
        names = [environment.name for environment in self.environments]
        if not names:
            raise ValueError("at least one environment must be configured")
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate environment names: {names}")
        return self

    @field_validator("azdo_release_tag_pattern")
    @classmethod
    def _release_pattern_compiles(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"invalid release tag pattern {value!r}: {exc}") from exc
        return value

    @property
    def release_tag_pattern(self) -> re.Pattern[str]:
        return re.compile(self.azdo_release_tag_pattern)

    @staticmethod
    def _csv(value: str) -> tuple[str, ...]:
        return tuple(part.strip() for part in value.split(",") if part.strip())

    @property
    def repositories(self) -> tuple[str, ...]:
        return self._csv(self.azdo_repositories)

    @property
    def exclude_patterns(self) -> tuple[str, ...]:
        return self._csv(self.index_exclude_patterns)

    @property
    def resource_classes(self) -> tuple[str, ...]:
        return self._csv(self.index_resource_classes)

    @staticmethod
    def _parse_environment(spec: str) -> Environment:
        parts = [part.strip() for part in spec.split(":")]
        if len(parts) == 2:
            # Mode is optional and defaults to the simpler semantic: report
            # the branch as it is now. Release anchoring is the opt-in.
            parts.append("head")
        if len(parts) != 3:
            raise ValueError(
                f"environment must be 'name:ref[:mode]', got {spec!r}"
            )
        name, ref, mode = parts
        return Environment.model_validate({"name": name, "ref": ref, "mode": mode})

    @property
    def environments(self) -> tuple[Environment, ...]:
        return tuple(
            self._parse_environment(spec) for spec in self._csv(self.azdo_environments)
        )

    @property
    def tracked_refs(self) -> tuple[str, ...]:
        """Every ref any environment tracks; what reconciliation walks."""
        return tuple(dict.fromkeys(e.ref for e in self.environments))

    @property
    def default_environment(self) -> Environment:
        """Queries that name no environment answer about this one. The first
        configured environment rather than a separate setting, so the two can
        never disagree — list production first."""
        return self.environments[0]

    def environment(self, name: str) -> Environment:
        for environment in self.environments:
            if environment.name == name:
                return environment
        configured = ", ".join(e.name for e in self.environments)
        raise KeyError(f"unknown environment {name!r}; configured: {configured}")

    @property
    def work_item_types(self) -> tuple[str, ...]:
        return self._csv(self.azdo_work_item_types)

    @property
    def required_scopes(self) -> tuple[str, ...]:
        return self._csv(self.mcp_required_scopes)


@dataclass(frozen=True)
class SettingField:
    """What the CLI and web UI need to list, label and edit one setting."""

    name: str
    group: str
    description: str
    secret: bool
    required: bool
    default: str | None


def setting_fields() -> tuple[SettingField, ...]:
    fields: list[SettingField] = []
    for name, info in Settings.model_fields.items():
        extra = info.json_schema_extra if isinstance(info.json_schema_extra, dict) else {}
        default = None if info.default is PydanticUndefined else str(info.default)
        fields.append(SettingField(
            name=name,
            group=str(extra.get("group", "Other")),
            description=info.description or "",
            secret=bool(extra.get("secret", False)),
            required=info.is_required(),
            default=default,
        ))
    return tuple(fields)


def setting_field(name: str) -> SettingField:
    for field in setting_fields():
        if field.name == name:
            return field
    known = ", ".join(field.name for field in setting_fields())
    raise KeyError(f"unknown setting {name!r}; known: {known}")
