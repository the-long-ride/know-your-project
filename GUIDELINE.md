# Local setup guide

Step-by-step instructions for running Know Your Project on your own machine. See [README.md](README.md) for architecture and protocol details.

## Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) (package/env manager)
- Docker (for Neo4j, and optionally for the full app container) — Docker Desktop must be **running**, not just installed; `docker compose up` fails with a pipe/socket error otherwise
- Git
- An OpenAI-compatible local model server for semantic extraction, e.g. [Ollama](https://ollama.com/) or vLLM
- Access to an Azure DevOps organization/project (token, webhook secret) if you want live synchronization; the service otherwise starts and serves MCP with no data ingested

## 1. Clone and install dependencies

```bash
git clone <this-repo-url>
cd know-your-project
uv sync --all-groups
```

`uv sync --all-groups` installs runtime and dev dependencies (test, lint, type-check tools) from the committed `uv.lock`, so your environment matches CI exactly.

## 2. Configure the app

Everything is configured with the `kyp` command, or with the web UI at `http://127.0.0.1:8000/ui` once the app is running (step 6). Settings are stored in `data/state.db`. The secrets (`azdo_token`, `azdo_webhook_secret`, `neo4j_password`, `local_llm_api_key`) are encrypted there with a key kept in the OS keyring (Windows Credential Manager). A copy of the database is unreadable on another machine or user account, and no command or page ever shows the secrets.

The **only** environment variables are the web UI's admin login, `KYP_ADMIN_USERNAME` and `KYP_ADMIN_PASSWORD` (12+ characters). See [env.example](env.example).

From a checkout, `kyp` is `uv run kyp`. Once you've built it, it's `dist/kyp.exe` (see [Building the executable](#building-the-executable)). `--data-dir` (default `./data`) chooses where settings and state live, and goes before the command: `kyp --data-dir D:/kyp-data status`.

**Coming from the old `.env` setup?** Import it once, then check it:

```bash
uv run kyp settings import-env .env
```

```bash
uv run kyp settings test
```

Otherwise, set the eight required values. When you leave out the value of a secret, you're prompted for it without echo, which keeps it out of your shell history:

```bash
uv run kyp settings set azdo_organization https://dev.azure.com/acme
uv run kyp settings set azdo_project YourProject
uv run kyp settings set azdo_token
uv run kyp settings set azdo_webhook_secret
uv run kyp settings set neo4j_password
uv run kyp settings set mcp_jwt_jwks_uri http://127.0.0.1:8081/jwks.json
uv run kyp settings set mcp_jwt_issuer http://127.0.0.1:8081/
uv run kyp settings set mcp_jwt_audience know-your-project
```

| Setting | What to put there |
|---|---|
| `azdo_organization` | Your organization URL, e.g. `https://dev.azure.com/acme` |
| `azdo_project` | Project name |
| `azdo_token` | Personal access token, Code (read) + Work Items (read), min 8 chars |
| `azdo_webhook_secret` | A random secret you generate, min 32 chars |
| `neo4j_password` | A password you choose, min 8 chars. With Docker Compose it must match `NEO4J_PASSWORD` in `.env`, which the Neo4j container is created with (step 3). |
| `mcp_jwt_jwks_uri` | JWKS endpoint used to verify bearer tokens (locally, from the script below) |
| `mcp_jwt_issuer` | Expected `iss` claim |
| `mcp_jwt_audience` | Expected `aud` claim |

Credentials and trust settings have no defaults on purpose. A shipped default would either be a shared secret anyone could look up, or would make the service trust tokens you never configured.

Generate the two secrets with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Useful commands:

- `kyp settings show` lists every setting by group, with its default, secrets masked, and what's still missing.
- `kyp settings unset <name>` restores a default.
- `kyp settings test` checks Azure DevOps (including whether each environment's branch exists), Neo4j, the model server (including whether both models are pulled), and the JWKS.

### The three `mcp_jwt_*` values when running locally

MCP requires a bearer JWT verified against a JWKS endpoint, and locally you have no identity provider. Start the throwaway one this repo ships:

```bash
uv run python scripts/dev_token.py --projects YourProject
```

It generates a signing key, serves a JWKS document, and prints a ready-to-use bearer token and the three values used in the `kyp settings set` commands above.

Leave it running while you test. Two things to watch:

- **`--projects` must match your `azdo_project`.** Authorization is derived from that claim, so a token missing it authenticates fine and then returns nothing for every query. That looks like an empty knowledge base, not a permissions error.
- The signing key is regenerated on each run, but the verifier fetches the JWKS again when a signature stops matching, so re-running the script doesn't require restarting the app. Changing the `mcp_jwt_*` values themselves does (**Save and restart MCP** in the web UI).

The key never leaves your machine and is not a real trust anchor, so never point a deployed instance at it. For a real deployment, use your identity provider. With Entra ID that's `https://login.microsoftonline.com/<tenant>/discovery/v2.0/keys` for the JWKS, `https://login.microsoftonline.com/<tenant>/v2.0` for the issuer, and your app registration's application ID URI for the audience, with `projects` supplied as an app role or custom claim.

<details>
<summary>Settings that already have defaults (override only if you need to)</summary>

- `neo4j_uri`: `bolt://localhost:7687`. Inside the Compose app container, set it to `bolt://neo4j:7687`.
- `neo4j_user`: `neo4j`
- `local_llm_base_url`: `http://localhost:11434/v1`, Ollama's default.
- `local_llm_api_key`: `local`. Self-hosted servers require the header but ignore its value.
- `local_llm_model`: `gemma4:e4b`
- `local_embedding_model`: `embeddinggemma`
- `local_llm_timeout_seconds`: `300`, per extraction request. Raise it if files fail with `ReadTimeout`.
- `local_vision_model`: `gemma4:e4b`, the same model as extraction since it accepts images. Only used when `document_conversion_enabled` is on.
- `document_conversion_enabled`: `true`. Excel, PDF and image conversion; set it to `false` to turn it off (see "Optional: documents, spreadsheets and images").
- `document_convert_images`: `true`. Set it to `false` to skip image files and keep Excel and PDF conversion.
- `document_max_bytes`: `20971520` (20 MiB). Larger files are not downloaded.
- `spreadsheet_max_rows_per_sheet`: `500`.
- `collect_secrets`: `false`. Secrets (keys, tokens, passwords, connection strings) are masked before indexing. See "Optional: documents, spreadsheets and images".
- `collect_user_info`: `false`. E-mail addresses, phone numbers, national IDs and @mentions are masked before indexing.
- `azdo_repositories`: empty, which disables Git sync. Set it to comma-separated repo IDs or names to enable it.
- `azdo_environments`: `PROD:refs/heads/main:release`, a single production environment (see below). Use your real default branch, e.g. `refs/heads/master`.
- `azdo_release_tag_pattern`: `refs/tags/v?\d+(\.\d+){1,2}`. It matches final version tags only (`1.01`, `3.244.0`), not `-alpha`/`-beta`/`-rc` builds or sprint/feature tags.
- `azdo_release_limit`: `5`. Only the newest 5 releases by commit date are indexed. On a first sync the newest is indexed in full first, so the latest knowledge is queryable as soon as it finishes, then the older ones are filled in behind it, newest to oldest, from the files that differ. After that, each new release is diffed against its predecessor.
- `azdo_work_item_types`: `Product Backlog Item,User Story,Bug`
- `reconciliation_interval_seconds`: `300`. How often the background sync runs while `kyp serve` is running.
- `index_exclude_patterns`: empty. Extra comma-separated globs of paths never to index, on top of the built-in list of vendored and generated files.
- `index_resource_classes`: `Common`. `.resx` resource class names that Razor views reference bare (`@Common.Save`), so their labels link to the translations. List all of yours, e.g. `Common,Invoice,Customer`.
- `mcp_resource_server_url`: `http://127.0.0.1:8000/mcp`
- `mcp_required_scopes`: empty

</details>

The test suite needs no settings, because the tests don't call real services.

### Tracking more than one environment

By default only `refs/heads/main` is synced, as a `release`-mode environment named `PROD` — a single-environment setup needs no configuration here at all. To track several, list them as `name:ref[:mode]`:

```bash
uv run kyp settings set azdo_environments "PROD:refs/heads/main:release,STAGING:refs/heads/staging:release,DEV:refs/heads/develop"
```

`mode` is optional and defaults to `head`, so only release-tracking environments spell it out. It decides how that environment is anchored in time:

- **`release`** — answers as of the newest release tag contained in that branch. Production keeps reporting the shipped release even after main moves on.
- **`head`** — answers from the current branch tip, with no release anchoring. This is what a development environment tracking every commit wants.

This list is also the set of refs that get synchronized, so a ref is never tracked without being queryable. Every read-only MCP tool takes an optional `environment`; omitting it answers about the **first** entry, so list production first.

## 3. Start Neo4j

```bash
docker compose up -d neo4j
```

Neo4j starts with the `NEO4J_PASSWORD` from your `.env` (via `${NEO4J_PASSWORD:?...}` in `docker-compose.yml`, so the container refuses to start if it's unset). Set the app's `neo4j_password` setting to the same value.

`docker-compose.yml` only `expose`s the Bolt port, keeping the database private to the Compose network. `docker-compose.override.yml` — which `docker compose` loads automatically — publishes it to `127.0.0.1:7687` so you can also run the app directly on the host (step 6). That override is development-only; deployments should select the base file explicitly:

```bash
docker compose -f docker-compose.yml up -d
```

## 4. Start a local model server

Pull the two default models with Ollama:

```bash
ollama pull gemma4:e4b
ollama pull embeddinggemma
```

These are already the defaults, so no settings need changing. `gemma4:e4b` also reads images when document conversion is on. `gpt-oss:20b` and `nomic-embed-text` are valid heavier alternatives if you have the hardware; set `local_llm_model` and `local_embedding_model` to switch.

### Optional: documents, spreadsheets and images

Git sync can also read Excel (`.xlsx`), PDF and image (`.png`, `.jpg`, `.jpeg`) files, but only when you turn it on. Skip this unless you need it.

1. Install the extra libraries: `uv sync --extra documents`. For Docker, build with `docker build --build-arg KYP_EXTRAS=documents .`; Docling pulls torch, so the image grows by several GB. `pypdf` (text-layer PDFs) and Docling (OCR of scanned PDFs) are both installed only by this extra. Without it, `.pdf` and `.xlsx` files are skipped and a `document_converter_unavailable` audit event is logged; without Docling, only PDFs with a text layer yield text.
2. Images are read by `local_vision_model`, which defaults to `gemma4:e4b`, already pulled for extraction. To use a dedicated vision model instead, pull it and set `local_vision_model` to match. Every image goes to the vision model, so a repository with many icons or screenshots can stall the first sync: list those paths in `index_exclude_patterns`, or set `document_convert_images` to `false`. While images are on, the vision model must be available (the connection check reports it), otherwise the sync stops at the first image until it is. Docling downloads its model weights on first use; for an offline deployment run `docling-tools models download` once and mount the result.
3. Nothing to switch on: `document_conversion_enabled` is `true` by default (set it to `false` to turn conversion off).

Limits: two are settings in the Documents group, the spreadsheet row limit (`spreadsheet_max_rows_per_sheet`, 500 rows per sheet) and the download size limit (`document_max_bytes`, 20 MiB; larger files are not downloaded). The others are fixed in code: PDFs are cut at their first 200 pages, spreadsheets scan at most 10,000 rows and 100 columns per sheet, and at most 20 convertible attachments and embedded images are converted per work item (embedded images first; the rest are skipped and logged).

Agree the redaction rules with the AI team before using this on real data: spreadsheets and screenshots often contain personal or commercial information. Redaction is controlled by two settings in the Privacy group, both `false` by default, which means the information is masked and never reaches storage, the extraction model or the knowledge base:

- `collect_secrets`: masks private key blocks, JWTs, AWS, GitHub, Slack and `sk-` keys, Azure DevOps personal access tokens, `Bearer` tokens, and the value in `password=`, `apiKey:`, `AccountKey=`, `token=` and similar pairs.
- `collect_user_info`: masks e-mail addresses, `+`-prefixed phone numbers, Norwegian and Swedish national ID numbers, and @mentions in work items.

Set one to `true` only when that information is meant to be indexed. It applies to converted documents, work items and every text sent to the model, including Markdown and source files. Plain-formatted local phone numbers and personal names in free text are not masked. Azure DevOps identity fields (assigned to, created by, comment authors) are never collected.

Applying this to existing data: content that is already synced and unchanged is not reprocessed. Work items keep their previous text until their revision changes, enabling document conversion later does not collect binary files that have not changed, and changing `local_vision_model` or `spreadsheet_max_rows_per_sheet` does not re-convert files that were already converted. To apply new rendering or conversion settings to everything, run `kyp reset` (see "Resetting local state for a clean re-sync"): it deletes the sync state and the graph (use `--no-graph` to keep the graph), keeps your settings, and the next `kyp sync` re-reads everything.

## 5. Run the test suite

```bash
uv run pytest -q
uv run ruff check .
uv run mypy src
```

All three should pass before you start the app. To also exercise a real Neo4j/Graphiti round-trip (requires Neo4j running per step 3):

```bash
RUN_GRAPHITI_INTEGRATION=1 uv run pytest tests/integration/knowledge -v
```

## 6. Run the app

Keep `scripts/dev_token.py` from step 2 running in its own shell. Set the admin login in the shell that runs the app. PowerShell is shown here; in bash, use `export`:

```powershell
$env:KYP_ADMIN_USERNAME = "admin"; $env:KYP_ADMIN_PASSWORD = "<a password of 12+ characters>"
```

```bash
uv run kyp serve
```

One server on port 8000 hosts:

- **The web UI** at `http://127.0.0.1:8000/ui`. Log in with the admin login. Its pages:
  - Dashboard: MCP status, live sync progress with Start/Stop, releases, and synced refs.
  - Settings: edit settings, **Test connections**, and **Save and restart MCP**.
  - Failed files, with retry.
  - Reset.
  - A test query page.
- **MCP** at `http://127.0.0.1:8000/mcp`. MCP starts only once the settings are complete. Until then it answers `503`, and the dashboard says what's missing. After changing settings, use **Save and restart MCP**.
- **The webhook** at `POST /hooks/azure-devops`.
- **`GET /health`**, which needs no login and always answers with the MCP state.
- **A background sync** every `reconciliation_interval_seconds`. It shows on the dashboard like a manual sync.

`kyp serve` binds to `127.0.0.1` by default. `--host 0.0.0.0` exposes it to the network, so use it only behind a firewall or a TLS proxy. `--no-ui` serves MCP only and needs no admin login. `--no-background-sync` leaves syncing to you.

Every MCP call needs the bearer token printed by `scripts/dev_token.py`:

```bash
curl -H "Authorization: Bearer <token>" \
     -H "Content-Type: application/json" \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' \
     http://localhost:8000/mcp
```

A `401` means the token doesn't verify; check that the three `mcp_jwt_*` settings match what the script printed. Results that come back empty for everything usually mean the token's `projects` claim doesn't include your `azdo_project`. `kyp query "<question>"`, or the web UI's Query page, searches the same knowledge without a token, which helps you tell the two apart.

To point Azure DevOps service hooks at your local instance for push and work-item events, expose port 8000 (e.g. through a tunnel) and configure:

```text
POST /hooks/azure-devops
x-kyp-webhook-secret: <azdo_webhook_secret>
```

### Syncing

```bash
uv run kyp sync
```

This runs one pass with a progress bar, then exits: a full backfill on the first run, and only the changes afterwards. It doesn't start the MCP server.

- `--ref refs/tags/3.244.0` syncs just that branch or release tag.
- `--no-work-items` skips work items.

The web UI's **Start sync** button does the same inside `kyp serve`.

Only one sync or reset can run on a data directory at a time, whether it was started from the CLI, the web UI or the background loop. A second one is refused with "a sync or reset is already running".

`kyp status` shows each release's status, the synced refs, and how many files failed. A release is `ready`, `partial` (finished, but some files failed) or `failed`. `kyp failures` lists the failed files.

### Stopping and resuming a long sync

A first backfill of a large repository can take many hours with a local model. You can stop it at any time with Ctrl+C, or **Stop** in the web UI, and run `kyp sync` again later. Here's what happens to the files:

- **Finished files are skipped.** Every file fully written to the graph is recorded in `data/state.db` with its Git blob id, a hash of its content that Azure DevOps reports in the file listing. The next run skips it without downloading it again.
- **Contents are fetched lazily.** Each file is downloaded just before it's extracted, one at a time.
- **Unfinished files are processed again.** That includes files that were cut off by the stop.
- **Failed files are retried last**, after all unfinished work, up to 3 attempts. `kyp failures --retry` (or **Retry all failed files** in the web UI) makes all of them retryable again, for example after you fix the model server.

That record is kept per ref and per content. A file is processed again if its content changes, and each release tag gets its own pass.

With `--verbose`, progress is also logged as JSON lines, one per event:

- `sync_started`: the ref and how many files it contains.
- `sync_progress`: logged after each file extracted in this run. Fields:
  - `done` / `total` and `percent`.
  - `skipped`: files already finished in an earlier run.
  - `failed`.
  - `elapsed` and `eta`. The ETA is the average time per file extracted so far in this run, multiplied by the number of files left.
- `sync_finished`: the totals for the ref.

### Resetting local state for a clean re-sync

Reset when a run failed broadly, or when you change which releases or files are indexed. Typical broad failures are a model server that wasn't running, the wrong model name, or a bad `local_llm_base_url`. Fix the cause first.

A reset deletes the knowledge graph in Neo4j and the sync state (checkpoints, releases and failures). It **keeps your settings**.

```bash
uv run kyp reset
```

Then run the full backfill again:

```bash
uv run kyp sync
```

Options:

- `--no-graph` keeps the Neo4j graph.
- `--no-state` keeps the sync state.
- `--yes` skips the confirmation.

The web UI's Reset page does the same, and asks you to type the project name to confirm. A reset is refused while a sync is running.

## Building the executable

PyInstaller builds for the OS it runs on, so build each platform's binary on that platform, or in Docker for Linux.

On **Windows**:

```powershell
pwsh scripts/build_exe.ps1
```

On **Linux** (or macOS):

```bash
sh scripts/build_exe.sh
```

To build **the Linux binary from Windows** (or anywhere else with Docker), writing `dist/linux/kyp`:

```bash
sh scripts/build_linux_in_docker.sh
```

The result is `dist/kyp.exe` or `dist/kyp`, a single file with Python, the CLI, the web UI and the MCP server bundled. The target machine needs no Python or uv, only Neo4j and the model server. Copy the file anywhere and run `kyp settings show`, `kyp serve`, and so on. The Docker-built Linux binary runs on Debian 12+, Ubuntu 22.04+, RHEL 9+ and other distributions with glibc 2.36 or newer.

Settings and state go to `./data` in the directory you run it from, unless you pass `--data-dir`. Where the settings key is kept depends on the machine:

- **Windows:** Credential Manager.
- **macOS:** Keychain.
- **Linux desktop:** the Secret Service (GNOME Keyring, KWallet).
- **Headless Linux server or container, with no keyring:** a `settings-key-*.key` file in the data directory, readable only by its owner (mode 0600). Protect that directory like the secrets themselves.

If you copy settings to another machine or user, set the secrets again there.

## Alternative: run everything in Docker

```bash
docker compose up --build
```

This builds the app image and starts `neo4j` and `app`. The image installs from the committed `uv.lock` with `uv sync --frozen`, so builds are reproducible.

1. Put `KYP_ADMIN_USERNAME`, `KYP_ADMIN_PASSWORD` and `NEO4J_PASSWORD` in `.env`. Nothing else is needed there; see [env.example](env.example).
2. Open `http://localhost:8000/ui`, log in, and enter the settings.
3. Set `neo4j_uri` to `bolt://neo4j:7687`, the database's name inside the Compose network.
4. Set `local_llm_base_url` to an address the container can reach, e.g. `http://host.docker.internal:11434/v1`.

Settings and state persist in the `app-data` volume. A container has no OS keyring, so the settings key is stored as a file in that same volume. Protect the volume like the secrets themselves.

Re-run `uv lock` and commit the result whenever you change dependencies in `pyproject.toml`. To include document conversion, build with `--build-arg KYP_EXTRAS=documents` (several GB, because of Docling).

## Getting a bearer token for local testing

The MCP endpoint always verifies bearer tokens against a real JWKS (see [Security boundary](README.md#security-boundary)) — there is no way to disable this, even locally. For manual testing, run the throwaway JWKS server + matching token generator instead of standing up a real identity provider:

```bash
uv run python scripts/dev_token.py --projects payments,orders
```

It prints the three `mcp_jwt_*` settings and a signed bearer token to use as `Authorization: Bearer <token>`. Leave the script running while you test, and restart MCP after pointing the settings at the printed values. The signing key is regenerated every run and is not a trust anchor — never point this at anything but a local dev instance.

## Troubleshooting

- **`settings are incomplete or invalid: ...` from `kyp sync`, or MCP "stopped" on the dashboard**: `kyp settings show` marks what's missing or invalid. Fix it with `kyp settings set` or on the Settings page.
- **`kyp serve` exits with `set KYP_ADMIN_USERNAME and KYP_ADMIN_PASSWORD`**: set both in the shell that runs it (the password needs 12+ characters), or pass `--no-ui`.
- **`a stored secret can't be decrypted with this machine's key`**: the database was copied from another machine or user, or its Credential Manager entry was deleted. Set the secrets again with `kyp settings set <name>`.
- **`a sync or reset is already running`**: something else holds the lock on this data directory. That's another `kyp sync`, a background sync in `kyp serve`, or a reset. Stop it or let it finish.
- **Neo4j container exits immediately**: `NEO4J_PASSWORD` isn't set in `.env`, and Compose requires it.
- **Host-run app can't connect to Neo4j**: the Bolt port is only published by `docker-compose.override.yml`. Confirm you started the stack with plain `docker compose up -d neo4j`, not `-f docker-compose.yml`.
- **App container can't connect to Neo4j**: set `neo4j_uri` to `bolt://neo4j:7687` in the web UI.
- **Webhook returns 401**: the `x-kyp-webhook-secret` header doesn't match `azdo_webhook_secret`.
- **`Neo.ClientError.Security.Unauthorized` from Neo4j**: two causes.
  - `neo4j_user` must be `neo4j`, because `docker-compose.yml` only sets the password of the built-in `neo4j` user.
  - `neo4j_password` must match the password the container was created with.
- **`kyp settings test` reports `environment refs not found`**: an `azdo_environments` branch doesn't exist in that repository, e.g. `refs/heads/main` where the default branch is `master`.
- **Sync stops with `ModelServerUnavailableError`**: the model server at `local_llm_base_url` stopped answering. The sync retries 5 times over about 2.5 minutes (logged as `model_server_retry`), then stops without saving the ref's checkpoint, so nothing is lost. Start Ollama (`ollama serve`) and run the sync again; it resumes where it stopped.
- **`ModelServerUnavailableError` straight away, without retries**: the server answered `404`. Either `local_llm_model` isn't pulled (check with `ollama list`) or `local_llm_base_url` is malformed. `kyp settings test` checks both.
- **`artifact_extraction_failed` with `ReadTimeout`**: the model took longer than `local_llm_timeout_seconds` to answer. Raise the setting or use a smaller model, then run `kyp failures --retry` and `kyp sync`.
- **`Neo.ClientError.Schema.EquivalentSchemaRuleAlreadyExists` at startup**: harmless. Graphiti re-creates its indexes on every start and logs the ones that already exist.
- **MCP calls return 401**: the bearer token doesn't verify. Check both:
  - The three `mcp_jwt_*` settings match what `scripts/dev_token.py` printed.
  - The script is still running. The app fetches the JWKS over HTTP each time a new signing key appears.
- **MCP calls succeed but every query returns nothing**: the token verifies, but its `projects` claim doesn't include your `azdo_project`. Re-run the script with `--projects <your project>`. This is the most common local mix-up, because it fails as emptiness rather than as an error. If `kyp query` does return results, this is the cause.
