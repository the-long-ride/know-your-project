# Know Your Project — Design & Implementation Review

**Date:** 2026-09-14
**Reviewed:** `main` @ `f609445`
**Scope:** `docs/superpowers/specs/2026-09-12-know-your-project-design.md`, the implementation plan, all of `src/` (2239 LOC) and `tests/` (1666 LOC)

## Verdict

The architecture is sound and the code is honest — nothing is stubbed or faked. Graphiti, Neo4j, the Azure DevOps HTTP client, the local LLM call, and the MCP protocol server are all real, and module boundaries hold better than most projects this age.

Three things block it from being trustworthy:

1. **Two unauthenticated security holes** in the webhook path that together allow cross-project reads.
2. **The default configuration produces zero queryable knowledge.** Branch-scoped facts are write-only.
3. **The test suite cannot detect its own worst bugs** — the in-memory fake is *more correct* than the production adapter, so the acceptance tests pass while the real code loses data.

Quality gates are green and were verified: 79 passed / 1 skipped, `ruff check` clean, `mypy --strict` clean on 49 files, 85% line coverage. They are enforced but shallow.

---

## What is genuinely solid

- **Module boundaries hold.** `domain/` imports only `datetime` and `pydantic`. `graphiti_core` appears only under `knowledge/graphiti/**` and `app.py` (the composition root), exactly as spec §10 requires.
- **Read-path tenant isolation is real.** `repository.search` passes `group_ids=[project_id]`; graphiti applies it twice, once as a parameterised Cypher predicate and once in the Lucene query. `KnowledgeQuery.project_id` is required, so no search path can omit it. Every SQLite query carries `project=?`. No read path drops the scope predicate.
- **Authorization runs before data access**, not as an after-the-fact projection. An empty `projects` claim fails closed.
- **No Cypher injection in first-party code.** The repo builds no Cypher itself; `trace_work_item` casts through `int()`.
- **`knowledge/dto.py` is a clean seam.** `SafeProvenance` carries no path or commit SHA, so the adapter cannot leak them by accident.
- **The extraction redaction boundary exceeds the plan** — `extraction/service.py` treats artifact text as untrusted and rejects verbatim-source echoes.
- **Real MCP protocol server**: mcp 2.2.0 SDK, streamable HTTP, protocol `2026-07-28` negotiated, RFC 9728 metadata, `401` + `WWW-Authenticate` on unauthenticated `/mcp`.

---

## P0 — Security, fix before any deployment

### S1. Unauthenticated cross-project read via the webhook

Two defects that compose into one exploit.

**Path injection.** `PushEvent.repository` is a bare `str` taken verbatim from `payload["resource"]["repository"]["id"]` (`ingestion/webhooks.py:31`) and interpolated unencoded into the REST URL (`ingestion/azure_devops/client.py:36,51,64,80`). httpx normalizes `..`. Nothing validates it against `settings.repositories` — `reconcile_refs` filters refs, but the webhook path (`sync_ref`) filters nothing.

A `repository` value of `../../../../OtherProject/_apis/git/repositories/victim-repo` redirects the call to a different Azure DevOps project. `webhooks.py:57` then pins the resulting facts to the *configured* project, so any user legitimately authorized for that project can read the other project's semantic facts through `search_project_knowledge`. Blast radius is everything the PAT can reach org-wide. Query/fragment injection also works.

**Empty secret opens the route.** The guard is `webhook_secret is not None` (`mcp/server.py:67`), and `azdo_webhook_secret: str` has no `min_length` (`settings.py:11`). An empty value registers the route and `hmac.compare_digest("", "")` returns `True` — verified 202 with an empty header. `azdo_token`, `neo4j_password`, and `local_llm_api_key` also all accept `""`.

**Fix:** validate `PushEvent.repository` against `settings.repositories` as an allowlist (not sanitization), and require `Field(min_length=32)` on every secret.

### S2. Unauthenticated 500 with stack trace

`mcp/server.py:73-78` catches only `PermissionError`. Starlette decodes headers latin-1, and `hmac.compare_digest` raises `TypeError` on a non-ASCII `str`. A raw byte in the secret header returns HTTP 500 plus a traceback to an unauthenticated caller.

### S3. Secrets baked into the container image

There is **no `.gitignore` and no `.dockerignore`** — neither tracked nor present on disk. `Dockerfile:4` is `COPY . .`. The README's documented flow is `cp .env.example .env` (line 109) then `docker compose up --build` (line 153), and compose requires `env_file: .env`. The real `.env` — ADO token, webhook secret, Neo4j password — plus the entire `.git` directory lands in an image layer readable by anyone who can pull it. The missing `.gitignore` also means `.env` and `data/state.db` can be committed by accident.

A Neo4j password is already hardcoded in `docker-compose.yml:5`, and it does not match what the app reads from `.env`, so the documented compose flow cannot authenticate. Rotate it and move to env injection.

### S4. Webhook has no replay protection

Identical events replay forever (verified: two 202s). `PushEvent.old_sha`/`new_sha` are not validated as 40-hex, unlike `Release.commit_sha`. A replayed stale `new_sha` re-indexes an old commit as current, and arbitrary strings flow into `ArtifactId` and checkpoints.

### S5. Ingestion runs synchronously inside the HTTP request

`mcp/server.py:69-99` → `handle_push` → `sync_ref` → N × `file_text` (60s timeout each) → N × LLM extraction (90s each) → Graphiti writes. No queue, no concurrency cap, no request timeout. A push with `oldObjectId = 0×40` triggers a whole-repo re-index in-request. A few POSTs saturate the event loop and hang MCP for authorized clients.

### S6. Pre-auth JWKS refetch amplification

On `InvalidSignatureError` the verifier pops the kid and re-decodes, forcing a refresh (`mcp/auth.py:81-83`); unknown kids also refresh (`:55-59`). No negative caching, no cooldown, no rate limit, 10s timeout per fetch. Measured: 5 bad-signature requests → 6 outbound JWKS fetches. `/mcp` runs this pre-auth, so any anonymous client drives it. Sustained garbage tokens get the server blocked by the IdP, failing all legitimate auth.

### S7. Plaintext transport by default

`app.py:159-165` binds `0.0.0.0:8000` plain HTTP. Because the host is not loopback, the SDK leaves `transport_security=None`, disabling DNS-rebinding and Host/Origin validation. Bearer tokens and the webhook secret travel in cleartext, and nothing in the repo requires TLS. `MCP_RESOURCE_SERVER_URL` also defaults to an `http://` resource identifier.

### S8. No security audit trail

`audit()` has exactly one call site, `app.py:150`. `mcp/tools.py` emits nothing on tool invocation, authorization denial, or result count — spec §8.3(6) requires all of these. Worse, the raised `PermissionError` is treated by the SDK as a crash, so every denied cross-project access is logged as a server stack trace rather than a security event.

---

## P0 — Correctness, the system does not work as configured

### C1. Branch-scoped facts are unreachable write-only data

`persist` writes `scope=f"branch:{ref}"` (`ingestion/pipeline.py:72`), but `search` only ever queries `scope="release"` and `scope="project"` (`revisions/queries.py:72-85`), and `snapshot_release` copies only `scope='release'` (`revisions/store.py:124`).

With the default `AZDO_TRACKED_REFS=refs/heads/main`, **every branch push produces knowledge no MCP tool can return.** Only tag pushes yield queryable facts. No test covers this.

### C2. An empty extraction result permanently deletes an artifact's knowledge

`RevisionEngine.plan` with `current=[]` gives `new={}`, so every previous fact receives an `InvalidateFact` and `active_versions` is empty (`revisions/engine.py:50-58`). `extract()` returns `[]` indistinguishably for "no facts", "no parser matched", "all facts filtered", and "LLM returned nothing" (`extraction/service.py:76`).

A local LLM under memory pressure returning a well-formed `{"facts":[]}` retires every fact for that file; the checkpoint then advances (`ingestion/pipeline.py:94`), and because the ref SHA now matches, reconciliation never re-reads it. Irrecoverable loss from a transient hiccup.

A success path must be distinguishable from an empty or failed one before it is allowed to retire facts.

### C3. Scope is a Python post-filter over a DB-truncated result set

`repository.search` requests `num_results=min(limit*5, 250)`, then filters scope in Python and breaks at `query.limit` (`knowledge/graphiti/repository.py:82,88,102`).

A project with a few hundred `branch:refs/heads/*` facts ranking above release facts: `search(scope="release")` receives 250 branch-scope edges, discards all of them, and returns `[]` while matching release facts exist. `SearchFilters.property_filters` is declared in graphiti 0.30.2 but consumed nowhere, so scope must be folded into `group_id` or the search must use a custom query.

### C4. Re-upserting a fact resurrects a superseded edge

`edge_uuid` is a deterministic `uuid5` over `(project, scope, artifact, subject, predicate, value, object_ref, effective_at)` (`revisions/engine.py:21-31`), and Neo4j's save is `SET e = $edge_data` — a full property overwrite. `UpsertFact` always writes `invalid_at=fact.valid_to`, which the engine never populates, and never sets `expired_at` (`knowledge/graphiti/repository.py:62`).

Re-saving an already-invalidated uuid therefore clears **both** invalidation axes back to NULL. If tag `v3.8.0` is force-moved or re-synced after `v4.2.0` shipped, `effective_at` is the unchanged committer date, so `_version_uuid` reproduces the old edge uuid and the upsert wipes its `invalid_at`. An as-of `v4.2.0` query then returns both `max_attempts=3` and `max_attempts=5` as valid.

### C5. `file_text` is doubly broken and no test touches it

`ingestion/azure_devops/client.py:49-60` sends `versionDescriptor.version=<40-hex sha>` with **no `versionType=commit`**, so ADO interprets the SHA as a branch name — compare `list_files` at line 70, which does pass it. It also returns `response.text` with `includeContent=true` and no `$format=text`, so artifact content becomes the GitItem **JSON envelope** rather than the file. `test_client.py` exercises only `list_refs`.

### C6. Deterministic parsing is broken for 5 of 8 advertised languages

`_SYMBOL_TYPES` (`extraction/parsers/source.py:15`) hardcodes five C#/Java-style tree-sitter node names. Verified empirically against the installed grammars:

| Extension | Found | Missing |
|---|---|---|
| `.rs` | **nothing at all** | `struct_item`, `impl_item`, `function_item` |
| `.py` | functions only | `class_definition`; methods mislabelled `function` |
| `.ts` / `.tsx` / `.js` | class + function | `method_definition` |
| `.go` | func + method | `type_declaration` / struct |
| `.cs`, `.java` | correct | — |

`README.md:64` advertises all eight. The only parser test uses a C# fixture, so the gate stays green.

### C7. The two-phase ordering comment is false

`ingestion/pipeline.py:84-85` claims no state advances until every graph mutation succeeds. In fact `apply` runs in one loop and `replace_active_facts` in a second, with no transaction spanning them. If artifact #5 fails, artifacts #1–4 are already in Neo4j while `replace_active_facts` never ran — their `edge_uuid`s exist only in the discarded plan, so nothing can ever invalidate them. Every retry re-applies duplicates.

`tests/unit/ingestion/test_pipeline.py:13` hides this: `apply.side_effect` raises on the *first* call, the one case where the bug cannot appear, and the test never asserts `replace_active_facts.assert_not_awaited()`.

### C8. No failure isolation, retry, or dead-letter

Spec §13.3-13.4 require that one bad artifact not block a repository, that failures be recorded and retryable, and that poison artifacts reach a dead-letter state.

`persist` loops artifacts with no `try/except` (`ingestion/pipeline.py:74-82`), so a single 404, a binary file, or one non-conforming LLM reply raises, the checkpoint never advances, and the exception propagates out of `reconcile_refs`' ref loop (`ingestion/reconciliation.py:227-232`) — skipping every remaining ref in that pass. The only handler is a blanket log at the scheduler boundary. The store has three tables and no error, retry-count, or dead-letter table. One malformed file wedges a repository indefinitely.

### C9. Internal errors are reported to Azure DevOps as HTTP 400

`mcp/server.py:94`'s `except (KeyError, TypeError, ValueError)` wraps `await webhook_handler.handle_push(...)` on line 86 — the whole ingestion, not just parsing. Pydantic `ValidationError` subclasses `ValueError`. ADO reads 400 as permanent and drops the delivery; the checkpoint never advanced, and recovery exists only for refs in `tracked_refs`.

Triggers include a `semantic_text` overflow past its 30000 cap (`parsers/source.py:53`, `parsers/html.py:20-24` — both concatenate unbounded text), an ADO date with 7 fractional digits (`reconciliation.py:159`), and a malformed LLM reply (`extraction/llm.py:53`).

Catch parse errors around parsing only.

---

## P1 — Temporal model defects

### T1. The model is uni-temporal despite being described as bi-temporal

`created_at` is set to `fact.valid_from` rather than ingestion time (`repository.py:39,46,60`), `expired_at` is written only on invalidation and cleared on every upsert, and `temporal.py` never filters on either axis. There is no way to ask "what did we believe at time T", and late-arriving data rewrites already-published answers.

A hotfix tag `v3.8.1` cut from an old commit takes that old committer date as `effective_at`, so the engine stamps `valid_from` in the past and invalidates `v4.2.0`'s facts with `invalid_at` *before* `v4.2.0` shipped. An as-of `v4.2.0` query silently loses `v4.2.0`'s facts and gains the hotfix's.

### T2. The as-of predicate is evaluated after the fulltext index limit

`graphiti.search` → `edge_fulltext_search` → `CALL db.index.fulltext.queryRelationships(..., {limit: $limit})`, and the `valid_at`/`invalid_at` WHERE clause is appended *after* that call. The index spends its budget on all historical versions of a fact before the as-of filter runs.

After 30 releases, `search("PaymentRetry max attempts", release="v1.0")` sees top BM25 hits dominated by newer versions of the same edge, all of which fail `invalid_at > as_of`, so the old release's fact is never returned. **Recall degrades monotonically with release count, silently** — which is precisely the product's core promise.

### T3. `compare_releases` never consults the temporal graph

`compare` and `release_changes` read only `release_snapshots` (`revisions/queries.py:110-116`, `revisions/store.py:117-132`). Graphiti is effectively a search index; SQLite is the temporal store of record. Two consequences:

- The graph and SQLite can drift with no reconciliation.
- `snapshot_release` copies every active release-scope fact per release — spec §3 lists "create independent full graph copies for every software release" as an explicit **non-goal**. Storage is O(releases × facts).

### T4. Work-item facts can never appear in a release diff

`persist_project_artifact` writes `scope="project"` (`pipeline.py:99`); `snapshot_release` selects `WHERE scope='release'` (`store.py:124`). `compare_releases` and `get_release_changes` structurally cannot surface PBI changes — exactly spec §18 AC7.

### T5. Project-scope facts are invisible to most as-of queries

`persist_project_artifact` stamps `effective_at = artifact.observed_at`, which for work items is `System.ChangedDate`. The release search then applies `as_of = release.effective_at` (a commit date) to the project scope too.

PBI 42 describes a feature shipped in `v3.8.0`; someone edits the PBI today. Its facts get `valid_from = today`, so `trace_work_item(42, release="v3.8.0")` fails `valid_at <= as_of` and returns nothing — the capability `tests/unit/revisions/test_queries.py:42` claims to cover.

### T6. Snapshots are only correct if tags are processed chronologically

`snapshot_release` captures `active_facts` at wall-clock ingest time with no `as_of` filter, and `reconcile_refs` iterates `list_refs` in server order with no sort. Initial sync of a repo whose tags return as `v2, v1, v3` snapshots `v2`'s values into `v1`'s snapshot and diffs backwards. `compare_releases("v1","v2")` reports an empty or reversed diff.

Related: on cold start no tag has a checkpoint, so every historical tag is processed — in ADO's alphabetical order, where `refs/tags/v1.10.0` sorts before `v1.9.0`. 200 tags means 200 full LLM passes with a lexicographic predecessor chain.

### T7. Release ordering sorts ISO-8601 text with no tie-breaker

`get_latest_release` does `ORDER BY effective_at DESC LIMIT 1` on a TEXT column (`store.py:67`), and `effective_at: datetime` has no tz-awareness constraint.

- Two tags on the same commit share an identical `effective_at` → "latest release" is nondeterministic, so predecessor chains and the default `as_of` vary run to run.
- Mixed offsets: `"2026-09-01T23:00:00+02:00"` (21:00Z) sorts *after* `"2026-09-01T22:00:00+00:00"` (22:00Z). The older release wins. `mapper.py:15` accepts any offset ADO sends.
- A naive `effective_at` isoformats without an offset, and `datetime.fromisoformat` then yields a naive value that raises `TypeError` on comparison with the aware datetimes used everywhere else.

### T8. Explicit `release=` bypasses the `status='ready'` guard

`get_release` omits the status predicate that `get_latest_release` enforces (`store.py:45` vs `:63`). A client naming a `pending`, `indexing`, or `failed` release gets a torn mixture of facts presented as authoritative — breaking spec §13.3.

### T9. A release can become its own predecessor

`_release_for_tag` recomputes `predecessor = get_latest_release(project)`, which returns the latest **ready** release — including the tag being re-synced (`reconciliation.py:155,170`). On a re-pushed tag, `predecessor` for `v4.2.0` is set to `v4.2.0`, `base_sha` becomes `new_sha`, and `get_release_changes("v4.2.0")` is permanently empty. Line 173 also flips that row ready→indexing, so a concurrent `get_latest_release` briefly finds no ready release at all.

### T10. A release sticks in `indexing` forever

Status is set at `reconciliation.py:173`, but the `try` that recovers to `failed` begins at line 200 — after the collection calls on lines 193-198. A network error inside `collect_full_artifacts` propagates past the handler, leaving the release permanently `indexing` and invisible to `get_latest_release`.

### T11. No tombstone on the full-sync path

`RevisionEngine.plan` is per-artifact, so a vanished artifact cannot be detected; deletion works only via `changed_files` diffs. Reset the checkpoint DB (or sync a repo for the first time) after a file was deleted upstream, and `collect_full_artifacts` lists only extant files — the deleted file's facts stay valid indefinitely and are copied into every subsequent snapshot.

### T12. `compare_releases` silently returns "no changes" for unknown releases

`release_changes` raises `KeyError` on an unknown release, but `compare` validates neither endpoint (`revisions/queries.py:110`). Both snapshots come back empty, the diff is empty, and the agent reports "nothing changed between A and B".

---

## P1 — Ingestion defects

| # | Issue | Location |
|---|---|---|
| I1 | `changed_files` ignores `$top` paging and `allChangesIncluded`; a 250-file commit ingests 100 and the watermark advances over the gap | `azure_devops/client.py:39-47` |
| I2 | `list_refs` drops the continuation token; WIQL has no paging and errors above 20k results | `azure_devops/client.py:35,93` |
| I3 | Narrowing `AZDO_WORK_ITEM_TYPES` mass-retires every previously synced item on the next tick — no type filter on the checkpoint side, no sanity threshold | `reconciliation.py:134-147` |
| I4 | Deleted branches and tags are never retired (unlike work items); a branch-delete push diffs against the zero SHA and fetches content at `0000…` | `reconciliation.py:193,220-232` |
| I5 | `parse_push_event` silently discards every `refUpdate` after `[0]`; `git push --tags` loses all but one ref | `webhooks.py:29` |
| I6 | Exact-match `== "delete"` misses ADO's composite change types (`"delete, sourceRename"`, `"edit, rename"`); a deleted-and-renamed path 404s and aborts the whole ref. Renames never retire the old path | `reconciliation.py:87` |
| I7 | A swallowed `ValueError` in date parsing falls through to `datetime.now(UTC)`, so the graph asserts a fact became true when the crawler ran. `reconciliation.py:159` parses the same input with no guard, so the two paths disagree | `azure_devops/mapper.py:10-18` |
| I8 | One SQLite file, a fresh connection per operation, no WAL and no `busy_timeout`; the reconciliation loop and concurrent webhooks contend → `database is locked` | `checkpoints.py`, `revisions/store.py:16` |
| I9 | `build_runtime` leaks httpx clients on partial failure — `azure` and `extractor` are created before the verifier, and nothing closes them if a later step raises | `app.py:85-107` |
| I10 | Blocking CPU work (tree-sitter, BeautifulSoup/lxml, and an O(lines × fields × facts) echo check) runs on the same event loop that serves MCP traffic | `extraction/service.py:75` |
| I11 | The parser registry dispatches on two incompatible taxonomies — `TreeSitterSourceParser.supports` matches path suffix, the other three match `artifact.kind`. `reconciliation.py:15` duplicates the suffix list from `parsers/source.py:11`. Add `.kt` to one only and C2 fires | `extraction/service.py:72` |
| I12 | `_is_sensitive_excerpt` rejects any 32+ char value appearing in the artifact regardless of `kind`, so near-verbatim requirement sentences from a markdown spec are dropped — then C2 retires the previous ones | `extraction/service.py:18-25` |

---

## P2 — Spec capabilities not built

| Spec § | Capability | Status |
|---|---|---|
| §5.1 | 17-concept domain ontology (`Component`, `Feature`, `Requirement`, `Behavior`, `BusinessRule`, `Screen`, `ApiCapability`, …) | **Missing** — knowledge is untyped `subject`/`predicate`/`value` strings |
| §5.5 | 7-method `KnowledgeRepository` | **2 of 7** (`apply`, `search`); the rest live in a query service over SQLite |
| §11 | `get_feature` / `get_component` / `get_screen_spec` returning typed knowledge | **Degenerate** — one-line aliases for `search(f"feature {name}")` |
| §11 | `trace_work_item` | **Degenerate** — text search for `f"work-item:{id} PBI-{id}"`, no traversal, though `get_active_facts` already supports exact lookup by `artifact_id` |
| §6.3 | Work-item parent/child, related items, linked commits/PRs, tags, area/iteration | **Fetched then discarded** — `$expand=relations` is requested at `client.py:84`, the mapper ignores it |
| §7.1 | Imports, calls, API routes, config keys, DB models; Roslyn for C# | **Missing** — symbol names only |
| §7.3 | Documents normalized into sections with stable references | **Partial** — newline collapse + 30k truncate |
| §7.4 | Screen identity, nav targets, forms, feature/work-item relations | **Partial** — labels/fields/actions only |
| §13.3-4 | Retry, failure records, dead-letter | **Missing** (see C8) |
| §14 | Ten telemetry signals | **Missing** — one `audit()` call in the service |
| §16 | Document/HTML path allowlists, release-tag *patterns*, separate embedding endpoint, concurrency/rate limits | **Missing** — prefix matching only; any `.md`/`.html` in the repo is ingested; embeddings reuse the LLM `base_url` |
| §17 | "multiple configured projects" | **Partial** — `azdo_project` is singular |

---

## The test suite is the deepest problem

Coverage is 85% and all gates pass, yet the suite cannot detect any P0 above. Worth fixing before the bugs, because otherwise the fixes are unverifiable.

### The fake is more correct than the adapter

`tests/integration/support.py:45-54,76` filters scope and valid-time **before** applying `query.limit`. Production filters **after** the DB limit (`repository.py:82,88,102`). So `test_release_history.py` passes while the real adapter silently loses results (C3). The fake also keys facts by `self._facts[str(query.project_id)]`, making tenant isolation structurally impossible to violate — `test_project_isolation.py` therefore only exercises `AuthorizationService`, never repository-level `group_id` filtering.

### Nothing has ever written an edge to Neo4j

`GraphitiKnowledgeRepository.apply`'s `UpsertFact` branch (`repository.py:31-76`) is covered only by `AsyncMock`. The one real-Neo4j test calls `build_indices_and_constraints()` and stops. CI runs it with `LOCAL_LLM_BASE_URL: http://127.0.0.1:9/v1` — the discard port — so nothing needing the LLM is exercised. Net Neo4j coverage of `apply`/`search`: **zero**. Nothing verifies that `scope` is persisted as a queryable property, that tz-aware datetimes round-trip, or that `SET e = $edge_data` behaves as C4 assumes.

### The acceptance suite runs on machinery that cannot fail it

Spec §18 AC1, AC2, AC8, AC10, and AC11 are asserted against `MemoryKnowledgeRepository`, a `CheckpointPipeline` that ignores its `artifacts` argument entirely (`support.py:93-107`), a `FakeAzureClient` whose `changed_files`/`list_files` return `[]`, and harness methods that fabricate facts without touching parsers, the LLM, or the pipeline.

`test_no_source_leak.py` — the test standing in for AC8, the product's core security promise — is tautological: `index_source` discards `raw_source` and fabricates a constant summary, so raw source never enters the store and `assert raw not in str(response)` cannot fail. A regression echoing source into `summary` would pass.

### Tests that pass regardless of the logic they name

| Test | Why it cannot fail |
|---|---|
| `test_ref_reconciliation.py:7` | Every ref's known SHA differs from its `object_id`, so the "unchanged" branch is never entered. Delete the guard and it still passes |
| `test_pipeline.py:41` | "snapshot_is_created_before_checkpoint" asserts both calls happened, not their order. Reverse them and it passes |
| `test_parsers.py:24` | `assert "syntax_tree" not in model_dump()` — no such field exists or could |
| `test_temporal.py:8` | Asserts the operators it just passed in; would pass if they were semantically inverted |
| `test_scope_filter.py:12` | Two edges never exceed `num_results`, so the DB-limit / post-filter interaction (C3) is untested |
| `test_queries.py:11,27` | `AsyncMock` returns truthy for any `get_release` argument, so the missing status check (T8) is undetectable. No test anywhere writes a `scope="project"` fact, which is why T5 is uncovered |
| `test_repository.py:18` | Mocks out `repo._get_edge`, so `EntityEdge.get_by_uuid` never runs and the missing `group_id` predicate is invisible |
| `test_client.py:21`, `test_llm.py:51` | Both fakes accept `**kwargs` and discard them; `assert len(created) == 1` is the only check. Drop `api-version` and the suite stays green |
| `tests/contract/mcp/test_tools.py` | Python introspection plus a `"cypher" not in " ".join(dir(...))` keyword check. Not a contract test |

`test_engine.py` omits every hard case: back-dated `effective_at` (T1), repeated `effective_at` and uuid5 reuse (C4), multiple facts per artifact, mutation ordering, case-variant slot collapse, and reverting a value. `test_store.py` never exercises `get_latest_release` ordering or the `COALESCE` status-preservation logic.

---

## Architecture notes

### The Graphiti port is a thin leaky wrapper

- `repository.py:16` types the dependency as `graphiti: Any`, then reaches into three internals — `._graphiti.driver`, `._graphiti.embedder`, `._graphiti.search`. Because it is `Any`, mypy cannot catch a graphiti API change. This is also why the unused-`project_id` bug below type-checks cleanly.
- The port is not graph-agnostic: `interfaces.py:10` accepts `list[GraphMutation]`, whose `UpsertFact`/`InvalidateFact` shape directly encodes graphiti's `valid_at`/`invalid_at` edge semantics.
- `interfaces.py:10` declares `project_id: str`, discarding the `ProjectId` NewType used everywhere else.
- Circular package dependency: `knowledge/interfaces.py` imports `revisions.models` while `revisions/queries.py` imports `knowledge.dto` and `knowledge.interfaces`. It resolves only because the imports land on different submodules.
- The Protocol has two implementations — production and the test fake — and is not `@runtime_checkable`. It is a seam for testing, not an abstraction over graph backends, and per the section above the seam actively hides bugs.

### The invalidate path discards its own `project_id`

`repository.py:22-28` ignores the `project_id` argument. `EntityEdge.get_by_uuid` carries no `group_id` predicate, and the adapter adds none, so `apply("project-a", [InvalidateFact(edge_uuid=X)])` will mutate project B's edge if X belongs to B. Not currently attacker-reachable — uuids are project-scoped `uuid5` values read from project-scoped SQLite rows — but it is an unenforced boundary, and C7's orphan scenario is enough to trip it.

### Performance

- **N+1 with no batching**: every `UpsertFact` issues 3 embedding calls plus 3 writes, fully serialised; every `InvalidateFact` issues its own `MATCH` by uuid. Entity embeddings are recomputed per fact rather than per entity, so 50 facts about `PaymentRetry` trigger 50 identical `generate_name_embedding` calls. `EntityEdge.get_by_uuids`, `add_triplet`, and the bulk save query all exist and are unused. A few thousand facts becomes tens of thousands of sequential round trips.
- **`graphiti.search` mutates a module-level singleton**: `search_config = EDGE_HYBRID_SEARCH_RRF; search_config.limit = num_results`. Because the adapter passes a caller-derived `num_results`, two concurrent MCP searches with different limits race and one adopts the other's. `graphiti.search_` takes the config as a parameter and avoids this.
- **Missing index**: `releases` has only `PRIMARY KEY(project, release_id)`, which cannot serve `WHERE project=? AND status='ready' ORDER BY effective_at DESC`. That runs on every default search. An index on `(project, status, effective_at DESC)` is implied and absent.

### Ranking and filtering

- `_merge_results` starves the project scope: both scopes are queried at the full `limit`, release results are consumed first, and truncation happens at `limit`. With `limit=10` and 10 matching release facts, zero work-item facts are ever returned. `trace_work_item` uses `limit=50`, so 50 release matches drop the work-item trace entirely — the whole point of that call. Relevance ordering is also lost: every release result outranks every project result regardless of score.
- `_matches_component` is a substring match over `subject+predicate+value+object_ref` concatenated, so `component="auth"` matches `"author"` and the filter matches on fact *values*.
- Supersession compares only `value` and `object_ref`, and `_version_uuid` excludes `confidence`. A fact whose confidence collapses from 0.95 to 0.1 is treated as unchanged and never re-scored.
- All 7 MCP tools ship with `description: ""` — there are no docstrings in `tools.py` — and the two diff tools have `output_schema: {additionalProperties: true}`. A model has only the tool name to work from.

---

## Process and CI

- **CI does not run on `main`.** `on.push` is pinned to `feat/initial-implementation` (`.github/workflows/ci.yml:5`). Pushes to the current branch run nothing.
- **Coverage is neither measured nor enforced** — no `pytest-cov` dependency, no `--cov`.
- **Ruff runs its default `E4,E7,E9,F` set only.** `[tool.ruff]` sets just `line-length`, no `lint.select` — so no `B` (bugbear), `S` (bandit), `ASYNC`, `UP`, or `RUF100`, which is why the dead `# noqa: BLE001` at `app.py:149` goes unnoticed. For an async service handling untrusted webhooks, `ASYNC` and `S` are the two that matter most.
- **`mypy` skips `tests/`** (`mypy src`, and `[tool.mypy] packages = ["know_your_project"]`).
- **No `uv.lock`, ranged deps, image resolves at build time.** `mcp>=2.2,<3` can pick up a breaking 2.x. `tests/integration/test_runtime_config.py:27-30` codifies the missing lockfile rather than flagging it. The README frames this as intentional; it means builds are not reproducible.
- **Container runs as root**, no `HEALTHCHECK` despite `/health` existing.
- **The plan document is stale.** 76 unchecked boxes, 0 checked, despite all 16 tasks being implemented. It pins FastMCP 2.x and `graphiti-core>=0.28.2`; the code uses the mcp 2.2.0 SDK and `graphiti-core>=0.30.2,<0.31`. Doc drift, not breakage — but the plan should not be read as a description of the build.

---

## Suggested fix order

Fix the harness before the bugs, or the fixes are unverifiable.

**Stage 0 — stop the bleeding (half a day)**
1. Add `.gitignore` and `.dockerignore`; rotate the committed Neo4j password (S3).
2. `Field(min_length=32)` on every secret (S1b).
3. Allowlist `PushEvent.repository` against `settings.repositories` (S1a).
4. Narrow the two over-broad `except` blocks in `mcp/server.py` (S2, C9).
5. Point CI at `main` (process).

**Stage 1 — make the tests able to fail (2–3 days)**
6. Make the Neo4j integration test actually write and read an edge, with a working LLM/embedding endpoint. This alone surfaces C3, C4, T1, T2.
7. Delete `MemoryKnowledgeRepository`'s correctness advantage — filter after the limit, exactly as production does — or drop the fake and run acceptance tests against Neo4j.
8. Replace the tautological `test_no_source_leak.py` with one that drives `ExtractionService` end to end.
9. Add `pytest-cov` with a floor, `lint.select = ["E","F","B","S","ASYNC","UP","RUF"]`, and `mypy` over `tests/`.

**Stage 2 — correctness (1–2 weeks)**
10. C1: make branch scope queryable, or stop writing it.
11. C2: distinguish "extracted nothing" from "extraction failed" before retiring facts.
12. C3 + T2: fold scope into `group_id` so filtering and the as-of predicate happen server-side, inside the index budget.
13. C4: include a transaction-time component in `edge_uuid`, or refuse to overwrite an edge whose `invalid_at` is set.
14. C5, C6, I1, I2, I5, I6: the Azure DevOps and parser fixes — each is small and each is currently untested.
15. C7 + C8: one transaction per artifact, plus a failures table with retry counts and a dead-letter state.
16. T7: store `effective_at` as a UTC-normalized sortable value with a deterministic tie-breaker.
17. T8, T9, T10, T12: release-status and predecessor guards.

**Stage 3 — close the spec gap (ongoing)**
18. Decide explicitly whether the typed ontology (§5.1) and the 7-method repository (§5.5) are still the target, or whether untyped triples plus semantic search is the real design. If the latter, amend the spec — `get_feature`, `get_component`, and `trace_work_item` are currently promises the implementation does not keep.
19. Decide whether Graphiti or SQLite owns temporal truth (T3). Today it is SQLite, which contradicts the spec and a stated non-goal.
20. S5: move ingestion off the request path onto a queue.
21. S8 + §14: audit and telemetry.
