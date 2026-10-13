# Know Your Project

Self-hosted, release-aware project knowledge for Claude, Codex, and other MCP clients. The service synchronizes Azure DevOps code, work items, repository documents, and HTML mockups; derives semantic facts locally; stores temporal knowledge through Graphiti; and exposes only a restricted read-only MCP interface.

## Security boundary

MCP exposes semantic project knowledge only. It does not expose source files, source snippets,
raw Graphiti episodes, arbitrary graph queries, Cypher, Azure DevOps credentials, raw parser output,
or internal source paths/IDs. Public provenance uses opaque reference IDs plus safe release metadata.

Graphiti and Neo4j are private infrastructure. MCP clients connect only to the Know Your Project
HTTP MCP endpoint. Semantic extraction and embeddings can run entirely on self-hosted model services.

The extraction boundary treats source/PBI/document content as untrusted data, rejects instructions embedded in artifacts, and rejects verbatim source or internal-path echoes across all public fact fields. Treat the semantic projection as the external security boundary: anything returned through MCP may be visible to the connected model/client.

## Architecture

```text
Azure DevOps
  -> deterministic parsers
  -> self-hosted semantic extraction LLM
  -> deterministic revision engine
  -> private Graphiti + Neo4j
  -> project authorization + safe projection
  -> read-only MCP
  -> Claude / Codex
```

Graphiti is an internal module behind the project knowledge interface. The application owns release identity and exact fact invalidation; canonical facts do not use Graphiti's automatic `add_episode` or `add_triplet` contradiction path.

```mermaid
flowchart LR
    subgraph AZDO["Azure DevOps"]
        AGit["Git repos<br/>(source, docs, mockups)"]
        AWI["Work items<br/>(PBI / story / bug)"]
        ATags["Release tags"]
    end

    subgraph Ingestion["Ingestion"]
        Hook["Webhook<br/>POST /hooks/azure-devops"]
        Recon["Periodic reconciliation<br/>(RECONCILIATION_INTERVAL_SECONDS)"]
        Check["Revision checkpoints"]
    end

    subgraph Extraction["Extraction"]
        Parsers["Deterministic parsers<br/>(source / docs / HTML mockups)"]
        LLM["Self-hosted semantic<br/>extraction LLM<br/>(e.g. gemma4:e4b)"]
    end

    subgraph Knowledge["Knowledge & revisions"]
        RevEngine["Deterministic revision engine<br/>(release-time fact invalidation)"]
        Graphiti["Graphiti + Neo4j<br/>(private temporal graph)"]
    end

    subgraph MCP["Read-only MCP surface"]
        Authz["Project authorization<br/>+ safe projection"]
        Tools["7 read-only MCP tools<br/>search_project_knowledge, get_feature,<br/>get_component, get_release_changes,<br/>compare_releases, trace_work_item,<br/>get_screen_spec"]
    end

    Clients["MCP clients<br/>(Claude, Codex, ...)"]

    AGit --> Hook
    AWI --> Hook
    ATags --> Recon
    AGit --> Recon
    AWI --> Recon
    Hook --> Check
    Recon --> Check
    Check --> Parsers
    Parsers --> LLM
    LLM --> RevEngine
    RevEngine --> Graphiti
    Graphiti --> Authz
    Authz --> Tools
    Tools -- "Streamable HTTP /mcp<br/>bearer JWT" --> Clients
```

## Ingestion and knowledge-build flow

There is no separate "build" command: a webhook delivery or the periodic reconciliation loop both feed the same `IngestionPipeline`. The first reconciliation pass for a ref does a full backfill (no checkpoint yet); every pass after that only diffs changed files. Facts are written to Graphiti as content-addressed edges, so reprocessing the same fact version is idempotent and never resurrects a fact that history already invalidated.

```mermaid
flowchart TB
    subgraph Trigger
        WH["Webhook event<br/>(git push / workitem.*)"]
        RC["Reconciliation loop<br/>(every N sec, or first run)"]
    end

    WH --> Sync
    RC --> Sync

    Sync["ReconciliationService<br/>sync_ref / sync_work_item<br/>diff vs. checkpoint, or full backfill"]
    Sync -->|"SourceArtifact[]"| Persist

    Persist["IngestionPipeline._persist_one<br/>(plan → apply → record, per artifact)"]
    Persist --> Extract
    Persist -.->|advance sha/revision<br/>regardless of failures| Checkpoint[("SqliteCheckpointStore")]

    Extract["ExtractionService<br/>parser (source/html/doc/work-item)<br/>+ LocalKnowledgeExtractor (OpenAI-compatible LLM)"]
    Extract -->|"FactCandidate[]"| Plan

    Plan["RevisionEngine.plan<br/>diff candidates vs. active facts"]
    Plan -->|"RevisionPlan.mutations"| Apply
    Plan -.->|replace_active_facts| RevStore[("SqliteRevisionStore")]

    Apply["GraphitiKnowledgeRepository.apply<br/>UpsertFact -> EntityNode(s) + EntityEdge (+embeddings)<br/>InvalidateFact -> set invalid_at/expired_at"]
    Apply --> Neo4j[("Neo4j")]

    subgraph ReadPath["Read path"]
        Client["MCP client<br/>(Claude / Codex, bearer JWT)"]
        Tools["KnowledgeTools<br/>(7 read-only MCP tools)"]
        Query["ReleaseQueryService<br/>authorize + scope query"]
        Client --> Tools --> Query
        Query -->|"search (scoped, as-of release)"| Neo4j
    end
```

## MCP protocol and tools

The service uses the official Model Context Protocol Python SDK v2 (`mcp>=2.2,<3`) and negotiates the current `2026-07-28` protocol. Streamable HTTP is served at `/mcp` in stateless JSON-response mode.

The public MCP surface is intentionally limited to exactly seven read-only tools:

- `search_project_knowledge`
- `get_feature`
- `get_component`
- `get_release_changes`
- `compare_releases`
- `trace_work_item`
- `get_screen_spec`

Project-wide work-item knowledge and release-scoped software facts are searched together at the selected release timestamp.

## Environments

Queries are answered about a deployment environment. An environment names a ref and how that ref is anchored in time:

- `release` mode answers as of the newest release tag whose commit is contained in the environment's branch, so production keeps reporting the shipped release after the branch moves on.
- `head` mode answers from the current tip of the branch, which is what a development environment tracking every commit needs.

```env
AZDO_ENVIRONMENTS=PROD:refs/heads/main:release,STAGING:refs/heads/staging:release,DEV:refs/heads/develop
```

Each entry is `name:ref[:mode]`. Mode is optional and defaults to `head`, so only release-tracking environments spell it out. A single production environment on `refs/heads/main` is the default and needs no configuration at all.

Every read-only tool accepts an optional `environment`; omitting it answers about the first configured environment, so list production first. Release-mode environments also accept `release` to pin a specific release instead of the current one.

Release membership is derived, not configured: after a tag is synchronized, its commit is tested for containment in each release-mode environment's branch head via the Azure DevOps merge-base API. A commit can be contained in several branches, so one release can legitimately belong to more than one environment. Environments share the single temporal release timeline rather than duplicating facts per environment — each simply reads it at its own release timestamp.

## Authentication

HTTP MCP requests use bearer JWTs verified against the configured JWKS endpoint. The verifier checks:

- RS256 signature and signing-key ID
- issuer
- audience
- expiration
- subject
- optional required scopes configured by `mcp_required_scopes`

Project authorization is then derived from the token's `projects` claim. The MCP resource-server URL is published as resource metadata, while JWT audience validation remains explicit in the verifier.

## Supported project inputs

Repository synchronization currently recognizes:

- **Source** (`.cs`, `.py`, `.ts`, `.tsx`, `.js`, `.java`, `.go`, `.rs`): LLM extraction.
- **Documents** (`.md`, `.txt`, `.rst`): LLM extraction.
- **HTML mockups** (`.html`, `.htm`): LLM extraction.
- **Translations** (`.resx` per culture, and i18n `.json` in `i18n`/`locale`/`translations` folders or named like a culture, e.g. `nb.json`): deterministic, no LLM. One fact per key per culture, e.g. `Common.Save | translation [nb-NO] | Lagre`. Other `.json` files aren't indexed.
- **UI templates** (Angular `.component.html` and Razor `.cshtml`): deterministic, no LLM. Each label or translation key a screen shows becomes a fact with its position: element kind, enclosing form/dialog/card/table, and nearest heading. A link fact from the key back to the screen joins the two, so "where is the *Send faktura* button?" connects the translated text to its screen.
- **Project files** (`.csproj`): deterministic, no LLM. Target frameworks, package references with versions, project references.
- **Azure DevOps work items**: PBIs, user stories, bugs, and configured work-item types, routed through the same semantic extraction pipeline.
- **Excel, PDF and images** (`.xlsx`, `.pdf`, `.png`, `.jpg`, `.jpeg`): converted to text first, only when enabled. See [Documents, spreadsheets and images](#documents-spreadsheets-and-images).

Vendored and generated files are never downloaded or indexed: `node_modules/`, `wwwroot/lib/`, `bin/`, `obj/`, `dist/`, `*.min.js`, `*.map`, `*.designer.cs`, lock files and similar (full list in [exclusions.py](src/know_your_project/ingestion/exclusions.py)). Add your own with the `index_exclude_patterns` setting. `.scss`, `.css` and `.al` are not indexed.

Source is deterministically parsed before the local LLM receives bounded internal context. Source-extension matching is case-insensitive. HTML is converted to screen/action/field semantics rather than exposed as markup through MCP.

## Documents, spreadsheets and images

On by default (`document_conversion_enabled`, group Documents in the settings UI; turn it off with `kyp settings set document_conversion_enabled false`). Git sync and work item sync then also read these binary files, convert each to text, and send the text through the same extraction pipeline as Markdown:

- **Excel** (`.xlsx`): every visible worksheet as a Markdown table; hidden sheets are left out. Large sheets are cut at 500 rows each by default (`spreadsheet_max_rows_per_sheet`). A formula that was never calculated (a workbook written by a library, not saved by Excel) shows the formula text instead of a blank cell.
- **PDF** (`.pdf`): the text layer, page by page. Only the first 200 pages are read. Text-layer PDFs are read with `pypdf` and scanned PDFs are OCRed with Docling, both installed only by the `documents` extra. Without Docling a scanned PDF yields a note that it has no extractable text.
- **Images** (`.png`, `.jpg`, `.jpeg`): described by a local vision model (`local_vision_model`, default `gemma4:e4b`, the same model as extraction).

Files larger than `document_max_bytes` (20 MiB by default) are not downloaded in full and fail with a clear error instead. Suffixes match case-insensitively, so `Diagram.PNG` counts. Work items are converted too: at most 20 convertible attachments and embedded images per work item (embedded images first), the rest are skipped and logged.

Every image goes to the vision model, which is slow on a CPU. A repository with many icons or screenshots can stall the first sync, so either list those paths in `index_exclude_patterns` or switch images off with `document_convert_images` (Excel and PDF keep working). While images are on, `kyp settings test` reports a vision model that has not been pulled, and the sync stops at the first image until it is. A brief model server outage is retried, as it is for extraction.

A work item attachment that cannot be fetched because of a network error, a timeout or a 5xx answer leaves its work item unsynced, and the next reconciliation pass tries again; after 3 failed attempts in total it is listed with a placeholder instead (`kyp failures --retry` makes it eligible again). A missing, forbidden, oversized or unreadable file gets the placeholder at once.

Setup:

1. Install the libraries: `uv sync --extra documents` locally, or build the image with `docker build --build-arg KYP_EXTRAS=documents .`. The extra includes Docling, which brings torch and makes the image several GB, and which downloads its layout and OCR model weights from the internet on first use. For an offline deployment, fetch them once with `docling-tools models download` and mount the result. Without the extra, `.pdf` and `.xlsx` files are skipped with a `document_converter_unavailable` audit event, and stay ignored.
2. Images use `local_vision_model`, default `gemma4:e4b`, which you already pulled for extraction. To use a dedicated vision model, pull it and set `local_vision_model`.
3. Nothing to switch on: `document_conversion_enabled` is `true` by default.

All text is passed through redaction before it is cached, sent to the extraction model or embedded (see [redaction.py](src/know_your_project/extraction/converters/redaction.py)), but the rules must be agreed with the AI team before using this on real data. Spreadsheets and screenshots routinely hold personal and commercial data. Two settings in the Privacy group control it, and both default to `false`, which means masked:

- `collect_secrets`: private keys, JWTs, provider tokens (AWS, GitHub, Slack, `sk-`), Azure DevOps personal access tokens, `Bearer` tokens, and the value of `password=`, `apiKey:`, `AccountKey=`, `token=` and similar pairs.
- `collect_user_info`: e-mail addresses, `+`-prefixed phone numbers, Norwegian and Swedish national ID numbers, and @mentions in work items.

Set one to `true` only when that information is meant to be indexed. Plain-formatted local phone numbers and personal names in free text are not masked, and Azure DevOps identity fields (assigned to, created by, comment authors) are never collected. A setting change applies to content processed from then on; see "Applying this to existing data" for re-reading what is already indexed.

### Applying this to existing data

Content that is already synced and unchanged is not reprocessed. Work items keep their previous text until their revision changes, enabling document conversion later does not collect binary files that have not changed, and changing `local_vision_model` or `spreadsheet_max_rows_per_sheet` does not re-convert files that were already converted. To apply new rendering or conversion settings to everything, run `kyp reset` (the state option is on by default): it deletes the sync state (checkpoints, releases and failures) and, unless you pass `--no-graph`, the Neo4j graph, and keeps your settings. The next `kyp sync` then re-reads everything.

## Release and reconciliation semantics

A release is an explicit project object with a tag, exact commit SHA, and effective timestamp. Historical facts are invalidated rather than overwritten, allowing release-time queries to apply:

```text
valid_at <= release_time
AND (invalid_at > release_time OR invalid_at IS NULL)
```

Live branch state and release identity are separate concepts. Azure DevOps remains the source of truth. New tracked refs are fully backfilled; later updates process changed files only. Release tags are synchronized separately and create immutable release identities while semantic fact history remains temporal.

Work-item reconciliation stores revision checkpoints independently from Git refs. It also retires locally known work items that disappear from Azure DevOps, so missed deletion service-hook events are recovered during periodic reconciliation.

## Graphiti and local models

The project pins `graphiti-core>=0.30.2,<0.31`, the Graphiti minor line exercised by CI, and commits a generated `uv.lock` for reproducible builds. Graphiti and Neo4j remain private services.

Semantic extraction uses an OpenAI-compatible self-hosted endpoint such as Ollama or vLLM. For a lightweight local setup, the recommended models are:

```bash
ollama pull gemma4:e4b
ollama pull embeddinggemma
```

These are the defaults of the `local_llm_model` and `local_embedding_model` settings.

`gemma4:e4b` is the default for semantic extraction and, because it accepts images, for image reading too. `embeddinggemma` is the default embedding model. The previous examples, `gpt-oss:20b` and `nomic-embed-text`, remain valid alternatives.

No external model provider is required for proprietary source processing. Azure DevOps and local LLM clients reuse long-lived HTTP transports rather than creating a new connection pool per request.

## Configuration

Settings are stored in the app's settings database (`data/state.db`) and edited with the `kyp` CLI or the admin web UI; secrets (`azdo_token`, `azdo_webhook_secret`, `neo4j_password`, `local_llm_api_key`) are encrypted there with a key held in the OS keyring. The only environment variables are the web UI's admin login, `KYP_ADMIN_USERNAME` and `KYP_ADMIN_PASSWORD`. An existing `.env` can be imported once with `kyp settings import-env .env`.

```bash
uv run kyp settings show
uv run kyp settings set azdo_project YourProject
uv run kyp settings set azdo_token        # secrets are prompted for, without echo
uv run kyp settings test                  # checks Azure DevOps, Neo4j, models, JWKS
```

Only credentials and trust settings must be supplied: `azdo_organization`, `azdo_project`, `azdo_token`, `azdo_webhook_secret`, `neo4j_password`, `mcp_jwt_jwks_uri`, `mcp_jwt_issuer`, and `mcp_jwt_audience`. These deliberately have no defaults, since a shipped default would be either a lookup-able shared secret or an unintended trust anchor.

Service topology and local model names default to the documented local-development setup (`bolt://localhost:7687`, `http://localhost:11434/v1`, `gemma4:e4b`, `embeddinggemma`). See [GUIDELINE.md](GUIDELINE.md) for a step-by-step local setup; [settings.py](src/know_your_project/settings.py) is the authoritative list.

Synchronization settings:

- `azdo_repositories`: comma-separated Azure DevOps repository IDs or names to reconcile.
- `azdo_environments`: comma-separated `name:ref[:mode]` deployment environments. They define both which refs are synced and what a query can ask about.
  - `mode` is `release` (answers as of the newest release tag contained in `ref`) or `head` (answers from the current tip of `ref`), and defaults to `head`.
  - The setting defaults to `PROD:refs/heads/main:release`.
  - The first entry is the default environment for queries that name none.
- `azdo_release_tag_pattern`: regex, matched against the full ref name, for tags treated as software releases. Defaults to `refs/tags/v?\d+(\.\d+){1,2}`: final versions only, no pre-release builds.
- `azdo_release_limit`: how many of the newest releases, by commit date, to index. Defaults to `5`. On a first sync the newest is indexed in full first, so the latest knowledge is queryable as soon as it finishes, then the older ones are filled in behind it, newest to oldest, from the files that differ. After that, each new release is diffed against its predecessor.
- `azdo_work_item_types`: comma-separated work-item types to reconcile. Defaults to Product Backlog Item, User Story, and Bug.
- `reconciliation_interval_seconds`: periodic reconciliation interval while serving. Defaults to 300 seconds.
- `index_exclude_patterns`: extra comma-separated path globs never to index, on top of the built-in list of vendored and generated files.
- `index_resource_classes`: `.resx` resource class names that Razor views reference bare (`@Common.Save`), so those labels link to their translations. Defaults to `Common`.

MCP authentication settings:

- `mcp_jwt_jwks_uri`: JWKS URL used to verify bearer-token signatures.
- `mcp_jwt_issuer`: exact expected issuer.
- `mcp_jwt_audience`: exact expected audience.
- `mcp_resource_server_url`: public MCP resource URL, for example `https://knowledge.example/mcp`.
- `mcp_required_scopes`: optional comma-separated scopes enforced by the MCP server.

Azure DevOps service hooks call:

```text
POST /hooks/azure-devops
x-kyp-webhook-secret: <azdo_webhook_secret>
```

The webhook is an HTTP route, not an MCP tool. It accepts Git push events and Azure DevOps `workitem.*` events. Invalid webhook secrets return `401`; malformed or unsupported payloads return `400`. Periodic reconciliation remains required so missed service-hook events are recovered.

## Run locally

```bash
uv sync --all-groups
docker compose up -d neo4j
uv run pytest
uv run kyp serve
```

`kyp serve` hosts MCP at `/mcp`, the webhook, `/health`, and the admin web UI at `/ui`, on port `8000` (bound to `127.0.0.1` unless `--host` says otherwise). The web UI requires `KYP_ADMIN_USERNAME` / `KYP_ADMIN_PASSWORD`. Its pages cover settings and connection tests, live sync progress with start and stop, release status, failed files, reset, and test queries. The CLI covers the same ground with `kyp sync`, `kyp status`, `kyp failures`, `kyp reset`, and `kyp query`. `scripts/build_exe.ps1` (Windows) and `scripts/build_exe.sh` (Linux/macOS, or `scripts/build_linux_in_docker.sh` from any Docker host) package all of it as a single executable.

`docker-compose.yml` keeps the Neo4j Bolt port inside the Compose network. The auto-loaded `docker-compose.override.yml` publishes it to `127.0.0.1`, so the host-run app above can reach it. Deployments should bypass that override with `docker compose -f docker-compose.yml up`.

## Containers

```bash
docker compose up --build
```

The application image installs from the committed `uv.lock` with `uv sync --frozen`, so builds are reproducible. Run `uv lock` and commit the result after changing `pyproject.toml` dependencies. Add `--build-arg KYP_EXTRAS=documents` to include the Excel, PDF and image converters (several GB because of Docling).

## Verification

Unit and contract suite:

```bash
uv run pytest -q
uv run ruff check .
uv run mypy src
docker compose config
```

Graphiti/Neo4j integration:

```bash
RUN_GRAPHITI_INTEGRATION=1 uv run pytest tests/integration/knowledge -v
```

CI runs the Graphiti/Neo4j integration against a real Neo4j service container in addition to the unit/contract suite, Ruff, mypy, and Compose validation.