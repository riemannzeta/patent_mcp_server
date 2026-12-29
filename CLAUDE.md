# CLAUDE.md - Development Guidelines for USPTO Patent MCP Server

This file provides guidance for Claude Code and other AI assistants working on this project.

## Project Overview

This is a Model Context Protocol (MCP) server that provides access to USPTO patent and trademark data through multiple APIs. The server is built on the MCP Python SDK 2.x (`MCPServer`) and uses async/await patterns throughout. Published to PyPI as `patent-mcp-server`.

**Transports:** `stdio` by default (Claude Desktop/Code), or `--transport streamable-http` for remote hosting. HTTP mode is stateless by default so it scales across workers without session affinity. Two things to know before touching the server lifecycle:
- **Client shutdown lives in `serve()` in `patents.py`, not in a server `lifespan`.** Under mcp 1 this was a hard rule (stateless HTTP entered the lifespan once *per request*, which would have closed the HTTP clients after the first tool call). mcp 2 runs the lifespan once, but `serve()`'s `finally` already covers both transports on the event loop the clients were opened on, so leave it there.
- **mcp 2.x (`MCPServer`)** since v1.3.0: transport settings (`host`, `port`, `streamable_http_path`, `stateless_http`, `json_response`) go to `run_streamable_http_async()` via `http_settings(args)`, not to the constructor. Tools register through `tool()` / `legacy_tool()`, which set read-only annotations and `structured_output=False` (mcp 2 would otherwise send every dict result twice — measured 2.0x wire size). Protocol tests connect with `mcp.client.Client(patents.mcp)` in memory. Type fields are snake_case in Python (`read_only_hint`, `input_schema`, `is_error`) and camelCase on the wire.
- **`PpubsClient` holds an upstream USPTO session** (cookie jar, `case_id`, access token) shared by all concurrent calls. The clients use `httpx2` (v1.4.0); `httpx` and `httpcore` are out of the tree, so don't reintroduce `import httpx`. Session setup is serialized by `_session_lock`; the access token is passed per request rather than stored on the shared client's default headers. Keep it that way — see the concurrency tests in `test/unit/test_ppubs_client.py`.

**Current state (v1.11.0):** 42 tools registered by default; 23 legacy tools registered only with `ENABLE_LEGACY_TOOLS=true`:
- **Active:** PPUBS (6), ODP (17), PTAB (7), TSDR (4), Trademark search/assignments (3), Utility (5)
- **Legacy (API_UNAVAILABLE):** PatentsView (14, shut down March 2026), Office Action text and search (2, decommissioned early 2026), Enriched Citations (3, decommissioned early 2026), Litigation (4, not offered on ODP — issue #16). Their functions stay in `patents.py` under `@legacy_tool()`, which registers them only when the flag is set; every active tool uses `@tool()`, which adds read-only annotations. Don't use a bare `@mcp.tool()`.
- **HTTP security & logging:** `LoggingTransport` in `util/logging.py` redacts sensitive headers (`X-API-KEY`, `USPTO-API-KEY`, `X-Access-Token`, `Authorization`, `Cookie`, `Set-Cookie`) at `DEBUG` so logs are safe to paste in bug reports. Download redirects strip custom API-key headers on cross-host hops and allow only `https://*.uspto.gov`. For remote `--transport streamable-http`, set `MCP_AUTH_TOKEN` (env var, not CLI flag) to require `Authorization: Bearer <token>`.

**PPUBS contracts (verified live 2026-09-26):** field qualifiers are dotted suffixes — `.pn.` (works with D/RE/PP prefixes), `.urpn.` (references cited; the basis of `ppubs_get_citing_patents`, granted patents only), `.ti.`, `.ab.`, `.in.`, `.as.`, `.cpc.`, `@pd`/`@ad`. The slash forms (`TTL/`, `AN/`, `CPC/`) and `patentNumber:"…"` return 0 results. `validate_patent_number` keeps the series prefix and strips separators, "US" and the kind code; don't reduce it to digits again. Full documents and search hits are slimmed in `util/response.py` (`slim_document`, `slim_search_hit`) — a raw document is ~24k tokens, a raw hit ~14 KB because of the `urpn`/`urpnCode` lists.

**CPC scheme pages (verified live 2026-09-26):** `get_cpc_info` answers sections and classes from the static table in `resources.py` and everything deeper from USPTO's static page per subclass, `{CPC_SCHEME_BASE_URL}/cpc-{subclass}.html` (no key, no JSON API; the full scheme is ~260k symbols, too many to bundle). `cpc_scheme_client.py` parses `<table class="classItem" id="G06N3/08">` entries: title in `div.class-title` (`ipc-text`, or brace-wrapped `cpc-text` for CPC-only titles), `title="Indent level is N"` on subgroups, none on main groups and the subclass header. Pages are cached in process for `CpcDefaults.CACHE_SECONDS`. If the layout changes the client returns `PARSE_ERROR` and the tool falls back to the static titles with a `scheme_error`.

**Prompts** take optional string arguments (`Annotated[str, Field(description=...)]`, which is how mcp 2 exposes descriptions); `render_prompt()` in `prompts.py` prepends a Subject section with whatever was given. Keep every argument optional so `/prompt` with no arguments still works.

**ODP file-wrapper documents (verified live 2026-09-26):** `GET /api/v1/patent/applications/{app}/documents` returns `documentBag` with `documentIdentifier`, `documentCode` and `downloadOptionBag`. The PDF lives at `/api/v1/download/applications/{app}/{documentIdentifier}.pdf`, which answers 302 to a signed `data-documents.uspto.gov` URL valid for 30 s; `ApiUsptoClient.download_file` follows it without forwarding `X-API-KEY` and caps the body at `Defaults.MAX_BINARY_BYTES`.

**ODP office actions and petitions (verified live 2026-10-14):** `odp_search_office_actions` POSTs to `/api/v1/patent/office-action/search` (bag `officeActionDataBag`, 19.9M records from 2007-07); `odp_search_petition_decisions` POSTs to `/api/v1/petition/decisions/search` (bag `petitionDecisionDataBag`, 1.1M from 1991). Both take the file-wrapper search body (`q`, `facets`, `sort`, `pagination`), refuse `limit` over 100 with a 400 (the tools clamp), and answer "no match" with a 404 (the tools return an empty page). `officeActionText` is indexed in full but returned cut at 500 characters; `obsoleteDocumentIdentifier` is the file-wrapper `documentIdentifier` (12 of 12 sampled hits matched), so `odp_download_document` reads a hit. In petitions, filter outcome on the one-letter `decidedPetitionTypeCode` (A granted, B granted-in-part, C denied, D dismissed): the description field is analyzed, so "GRANTED" also matches GRANTED-IN-PART. `ocrSearchText` is a 500-character excerpt that becomes a highlighted snippet when `q` names it; `allSearchableFields` holds the record plus the decision's full OCR text. The office action index stopped at `submissionDate` 2026-10-09 (still there 2026-12-21); `_office_action_data_through` reads the newest date (`q=*:*`, sort desc, limit 1, cached per `OfficeActionSearchDefaults`) into `metadata.data_through` and adds `stale_data_warning` past 21 days. Field names live in `OfficeActionFields` and `PetitionDecisionFields` in `constants.py`; plan in `docs/plans/2026-10-14-odp-office-actions-and-petitions-plan.md`.

**ODP office action rejections and citations (verified live 2026-10-15):** `get_office_action_rejections` and `get_office_action_citations` (names kept from the legacy tools) go through `OfficeActionClient` to `POST /api/v1/patent/oa/oa_{rejections,citations}/v2/records`, form-encoded `criteria` (Solr), `start`, `rows`; the answer is `{"response": {"numFound", "docs"}}`. No match is 200 with `numFound` 0; an unparseable query is 200 with `{}` (the client maps it to `QUERY_ERROR`); `rows` has no server cap, so the tools clamp at `OfficeActionDatasetDefaults.LIMIT_MAX`. Rejections (93M rows from 2012, ~a week behind mailing) are several rows per action: the `hasRej101/102/103/112/DP` and `alice/mayo/myriad/bilskiIndicator` flags describe the whole action and repeat on every row, while `legalSectionCode` (often blank), `actionTypeCategory` and `claimNumberArrayDocument` (`["1,10,2"]`) describe one row; `group_rejection_rows` in `util/response.py` folds them into one entry per action. Citation rows have no mail date (the tool finds the day's `obsoleteDocumentIdentifier`s in the rejection dataset first), and `parsedReferenceIdentifier` is blank on many rows, so `_oa_reference_clause` also matches `referenceIdentifier` written with and without separators. `obsoleteDocumentIdentifier` is the file-wrapper `documentIdentifier` in both. The `/fields` endpoint's `lastDataUpdatedDate` (2019/2021) is stale; ignore it.

**File-wrapper text (verified live 2026-10-14):** `odp_download_document(format="text")` fetches `/api/v1/download/applications/{app}/{documentIdentifier}/xmlarchive` (302 to `data-documents.uspto.gov` like the PDF; 404 "No files were found" when the document has no XML, which the tool maps to `NO_TEXT_AVAILABLE`). The archive is a tar with one XML file and, for applicant papers, an `_svg.zip`. `util/document_text.py` extracts the text from four schemas by local tag name (blocks: `P`, `Heading`, `Claim`, `ClaimText`, `TableRow`; skipped: metadata, `BoundaryDataBag` page headers, form-paragraph codes). `OCRConfidenceData` wraps real characters inline, so keep its text. `Ins`/`Del` render as `++…++`/`~~…~~`. Red-book claims carry an external `<!DOCTYPE … SYSTEM>`, which expat does not fetch; entity declarations are refused.

**Trademark backend contracts (verified live 2026-06-10; assignments re-verified 2026-09-26):**
- **tmsearch** (`tmsearch_client.py`): `POST tmsearch.uspto.gov/prod-stage-v1-0-0/tmsearch`, Elasticsearch-style body, non-standard response envelope (`hits.totalValue`, hit `source`/`id`). No key; behind AWS WAF (currently permissive — `TMSEARCH_WAF_TOKEN` supported as escape hatch). Class filters need zero-padded 3-digit terms ("025").
- **Assignments** (`tm_assignment_client.py`): `POST assignmentcenter.uspto.gov/ipas/search/api/v3/public/trademark/exportTradeMarkData` with `searchCriteria` list; no key. The v2 path is refused by CloudFront since 2026-09 ("supports only cachable requests"); v3 takes the same body and returns the same envelope (verified live 2026-09-26). To find the current path when it moves again: the web app is a module-federation shell — `/assets/federation.manifest.prod.json` → `/ipasSearch/browser/remoteEntry.json` → grep the exposed `searchModule-*.js` for `exportTradeMarkData`. The legacy assignment-api.uspto.gov died with the Developer Hub on June 5, 2026.
- **TSDR** (`tsdr_client.py`): requires a TSDR-specific key from account.uspto.gov/profile/api-manager — the ODP key passes the gateway but 404s on the backend (`BACKEND RESPONSE STATUS: 404`); the client detects this and explains. Status uses `/info` + `Accept: application/json`; the document list at `/casedocs/{caseid}/info` is XML-ONLY (406 on JSON Accept) and is parsed via `_parse_document_list_xml`. Binary bundles are capped at `TrademarkDefaults.MAX_BINARY_BYTES` (full wrappers can exceed 10 MB) — filter by `document_type`/date. All endpoints verified live 2026-06-10 with a real TSDR key.

## Rules

### Before Committing Changes

Run the full test suite and get it green before every commit and push; CI runs the same suite on every push to `main`.

```bash
uv run pytest
# Expected: every collected test passes; integration tests are deselected by default
```

If tests fail, fix them before committing. Do not skip or delete failing tests unless the functionality has been intentionally removed.

`.github/workflows/tests.yml` runs the same suite on every push to `main` and every pull request, across Python 3.11–3.14, plus `ruff` lint, `ty` type check (`uv run ty check`, against Python 3.11 from `requires-python`) and `pip-audit`. Fix new ty findings rather than silencing them; an ignore needs a rule name and a reason (`# ty: ignore[rule]  # why`). Integration tests stay deselected there, so CI needs no API keys and no network access to USPTO. Workflow steps name each action by commit SHA with the version in a trailing comment (`@<sha> # v7`); keep new steps that way so Dependabot can update them.

### Release Workflow

When publishing a new version (maintainer only: contributor PRs, including agent-authored ones, leave the version, `uv.lock` and the README version history alone, and `.github/scripts/check_release_files.py` fails them in CI otherwise, so open PRs don't conflict over the same lines):

1. Run full test suite: `uv run pytest`
2. Bump `version` in `pyproject.toml` (its only source: `config.py` reads it from the installed package for `USER_AGENT`), run `uv lock`, and add the version history entry to README.md. Write it from the merged PRs, which `gh api repos/riemannzeta/patent_mcp_server/releases/generate-notes -f tag_name=vX.Y.Z -f target_commitish=main --jq .body` lists without creating a release
3. Merge to `main` through a PR
4. Run the **Publish to PyPI** workflow (`.github/workflows/publish.yml`) on `main`: from the Actions tab, or with the GitHub MCP `actions_run_trigger` tool from a Claude Code session. It checks that PyPI doesn't already have the version, runs the tests, builds, uploads through PyPI trusted publishing (OIDC; no token anywhere), then tags `vX.Y.Z` and creates the GitHub release with the built files. If the `pypi` environment has a required reviewer, the upload waits for their approval.

Local `twine upload` still works as a fallback for whoever holds a PyPI token; never put a token in the repo or a session.

### Handling Decommissioned APIs

When a USPTO API is shut down, follow the established pattern (see PR #14 and the PatentsView shutdown commit):

1. **Keep all tool functions** — don't remove them. Change the decorator from `@tool()` to `@legacy_tool()` so the tool is registered only under `ENABLE_LEGACY_TOOLS`, and return `API_UNAVAILABLE` with workaround guidance:
   ```python
   return {
       "error": True,
       "message": "Description of what happened and what to use instead...",
       "error_code": "API_UNAVAILABLE",
       "workaround": "Use alternative_tool(args) for this functionality.",
   }
   ```
2. **Update `check_api_status`** in `patents.py` — set `status: "UNAVAILABLE"` with a note
3. **Update `resources.py`** — update `DATA_SOURCES` entry and fix any cross-references pointing to the now-unavailable API
4. **Annotate client code** — add decommission notices to docstrings, keep code intact
5. **Annotate config** — add `# Legacy` comments, remove/downgrade API key warnings in `validate()`
6. **Add unavailability tests** in `test/unit/test_unavailable_tools.py` — both individual tests and entries in the parametrized `TestUnavailableToolErrorStructure`
7. **Skip integration tests** — add `@pytest.mark.skip(reason="...")` to affected integration tests
8. **Bump version** — minor version bump in `pyproject.toml`, in the release PR (see Release Workflow), not in the PR that makes the change

### Test Organization

- **Unit tests** (`test/unit/`): Run by default, mock external APIs
- **Integration tests** (`test/test_tools.py`, `test/test_ptab_integration.py`, `test/test_trademark_integration.py`, `test/test_odp_oa_petitions_integration.py`): Require network access and the API keys in `.env`, skipped by default; `uv run pytest -m ""` runs everything. Anything that touches the network must carry the `integration` marker, and every test must be able to fail — a script that logs errors instead of asserting is not a test.
- **Unavailability tests** (`test/unit/test_unavailable_tools.py`): Verify decommissioned tools return correct error structure

```bash
# Unit tests only (default)
uv run pytest

# Integration tests (requires network + API keys)
uv run pytest -m integration
```

## Project Structure

```
src/patent_mcp_server/
├── patents.py              # Main server file with MCP tools, resources, and prompts
├── config.py               # Configuration management (environment variables)
├── constants.py            # Constants and enumerations
├── prompts.py              # Workflow prompt templates
├── resources.py            # Static resource data (CPC codes, status codes, data sources)
├── util/
│   ├── response.py         # Response normalization utilities
│   ├── document_text.py    # Plain text from file-wrapper XML archives
│   ├── errors.py           # Error handling utilities
│   ├── validation.py       # Input validation with Pydantic
│   └── logging.py          # Logging configuration
├── uspto/
│   ├── ppubs_uspto_gov.py  # Patent Public Search client
│   ├── api_uspto_gov.py    # Open Data Portal client
│   ├── ptab_client.py      # PTAB proceedings client
│   ├── tsdr_client.py      # TSDR trademark status/documents client (TSDR-specific key)
│   ├── tmsearch_client.py  # Trademark search client (internal API, like PPUBS)
│   ├── tm_assignment_client.py  # Trademark assignments (Assignment Center, no key)
│   ├── cpc_scheme_client.py     # CPC group titles from USPTO scheme pages (no key)
│   ├── office_action_client.py   # ODP office action rejection and citation datasets (form-encoded Solr)
│   ├── enriched_citation_client.py  # Legacy - decommissioned early 2026
│   └── litigation_client.py     # Legacy - not offered on ODP (issue #16)
└── patentsview/
    └── patentsview_client.py  # Legacy - shut down March 2026
```

## Code Conventions

### Function Naming

- **PPUBS tools**: `ppubs_*` (e.g., `ppubs_search_patents`)
- **ODP tools**: `odp_*` (e.g., `odp_get_application`)
- **PTAB tools**: `ptab_*` (e.g., `ptab_search_proceedings`)
- **TSDR tools**: `tsdr_*` (e.g., `tsdr_get_trademark_status`)
- **Trademark search/assignment tools**: `tm_*` (e.g., `tm_search_trademarks`)
- **PatentsView tools**: `patentsview_*` (legacy, all return API_UNAVAILABLE)

### Parameter Naming

- Use `query` not `q` for search queries
- Use `app_num` for application numbers
- Use `patent_number` for patent numbers
- Use `serial_number` and `registration_number` for trademarks (never `sn`/`rn`)
- Use `offset` and `limit` for pagination

### Error Handling

All tools should return a dictionary with consistent structure:
```python
# Success
{"success": True, "results": [...], "total": N, ...}

# Error
{"error": True, "message": "Error description", "error_code": "CODE"}

# Decommissioned API
{"error": True, "message": "...", "error_code": "API_UNAVAILABLE", "workaround": "..."}
```

Use `ApiError.create()` for error responses.

### Async Patterns

All API clients use async/await:
```python
async def tool_name(...) -> Dict[str, Any]:
    async with SomeClient() as client:
        return await client.method(...)
```

## Dependencies

Managed via `pyproject.toml`. Key dependencies:
- `mcp` (2.x) - MCP server framework (`MCPServer`); the `[cli]` extra is empty in 2.x
- `httpx2` - Async HTTP client for the USPTO clients (successor to `httpx` from the same author; `httpx` 0.28 stopped in Dec 2024). Same API: `httpx2.AsyncClient`, `AsyncHTTPTransport`, `Cookies`, the exception classes
- `pydantic` - Data validation
- `tenacity` - Retry logic

Dev dependencies include `build` and `twine` for PyPI publishing.

```bash
uv add package-name        # Add dependency
uv sync --dev              # Install dev dependencies
```

## Configuration

Environment variables are loaded from `.env` file:
- `USPTO_API_KEY` - Required for ODP and PTAB tools
- `TSDR_API_KEY` - Required for TSDR trademark tools (separate key from ODP — see account.uspto.gov/profile/api-manager)
- `TMSEARCH_WAF_TOKEN` - Optional escape hatch if tmsearch.uspto.gov tightens its AWS WAF
- `ENABLE_LEGACY_TOOLS` - Register the 23 tools for shut-down APIs (default: false)
- `LOG_LEVEL` - Logging verbosity (default: INFO)

See `config.py` for all options.

## Reminders

1. **Always run tests before committing**
2. Keep docstrings up to date — especially "USE THIS TOOL WHEN" guidance
3. Use consistent error handling patterns
4. Follow async patterns
5. Don't introduce new dependencies without good reason
6. When updating README.md, keep version history and tool counts current
7. Leave the version alone outside a release PR; `pyproject.toml` is the only place it is written
