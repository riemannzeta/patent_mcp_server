# AGENTS.md

Guidance for AI agents (Claude, GPT-class, Cursor, Aider, etc.) contributing issues, PRs, or code review to `patent-mcp-server`.

This file complements [CONTRIBUTING.md](CONTRIBUTING.md), which applies to all contributors. Read both.

## Read CLAUDE.md first

[`CLAUDE.md`](CLAUDE.md) is the authoritative source for project conventions: release workflow, tool naming, error handling, the decommissioned-API pattern, and the rule that all unit tests must pass before any commit. **An agent that hasn't read CLAUDE.md will get patterns subtly wrong** — read it before making changes.

## When filing an issue

Use the bug-report or feature-request template (`.github/ISSUE_TEMPLATE/`). Both are YAML forms — fill in every required field.

The single highest-value thing you can include is the **constructed request** the client made, captured from `LOG_LEVEL=DEBUG`. Many "the tool returns wrong results" reports turn out to be either user-side query syntax or upstream USPTO API quirks; the logged URL and body settle it instantly.

If you don't have access to live logs (for example, the user reported the bug to you secondhand), say so explicitly in the report — write "constructed request not captured" rather than guessing or omitting. A report that admits a gap is more useful than one that papers over it.

Don't file an issue for a tool that returns `API_UNAVAILABLE` — those are intentional and documented. Check `check_api_status` first.

## When submitting a PR

In order:

1. **Confirm the bug exists.** Reproduce it locally — either via `uv run pytest -m integration` or by writing a one-off async script that hits the affected tool. A PR without reproduction is a guess.
2. **Identify the root cause.** Don't pattern-match a fix to surface symptoms. If a query parameter is being ignored, find *why* — wrong default, dropped param, upstream API requiring a different shape, etc.
3. **Write a unit test that fails before the fix and passes after.** This is the contract that prevents regression.
4. **Make the smallest fix that addresses the root cause.** Don't refactor adjacent code in the same PR unless it's necessary for the fix.
5. **Run the full test suite and lint.** `uv run pytest` must be 100% green, and `uv run ruff check src test` clean. CI runs both, plus `pip-audit`, on Python 3.11–3.14, and `main` requires those checks to pass before a PR can merge.
6. **Don't bump the version.** Leave `version` in `pyproject.toml`, the project's version in `uv.lock` and the `README.md` version history untouched (CI fails the PR otherwise), even for a user-visible change, and even where `CLAUDE.md` lists a bump as a step: that is the maintainer's release step, not a contributor's. Two PRs that each bump the version conflict with each other. Put a one-sentence release note in the PR description instead.
7. **Update docstrings.** The `Args:` and `USE THIS TOOL WHEN:` sections in tool definitions are surfaced to other LLMs as the tool's interface — they matter as much as the code.

Branch name convention for agent-authored PRs: `claude/<slug>`, `aider/<slug>`, etc. — any prefix that identifies the agent is fine.

## Project layout

The full module tree, with one line per client, is under **Project Structure** in [`CLAUDE.md`](CLAUDE.md); it is kept there only, so the two files can't drift apart. In short: `patents.py` holds every tool definition, `uspto/` holds one client per USPTO backend, `util/` holds shared helpers, `test/unit/` runs by default without network access, and `test/test_*.py` are live integration tests, opt-in via `-m integration`.

## Conventions in one screen

- **Tool naming**: `ppubs_*`, `odp_*`, `ptab_*`, `tsdr_*`, `tm_*`, `patentsview_*` (legacy).
- **Registration**: active tools use `@tool()` (adds read-only annotations); tools for shut-down APIs use `@legacy_tool()` (registered only under `ENABLE_LEGACY_TOOLS`). Never a bare `@mcp.tool()`.
- **Parameters**: `query` not `q`; `app_num`; `patent_number`; `serial_number` and `registration_number` for trademarks; `offset` + `limit`.
- **Error returns**: `{"error": True, "message": ..., "error_code": ...}` — build via `ApiError.create()`.
- **Decommissioned APIs** return `error_code="API_UNAVAILABLE"` with a `workaround` field pointing at the active replacement.
- **Everything is async.** Tool functions are `async def`; clients use `async with`.
- **No new dependencies** without a clear reason.
- **GitHub Actions** are named by commit SHA with the version in a trailing comment (`@<sha> # v7`), so Dependabot can update them. Pin any new step the same way.

## What not to do

- Don't restructure the package layout to "modernize" it. Single `patents.py` for tool definitions is intentional — MCP servers benefit from one obvious entry point.
- Don't add abstractions ("BaseClient", "ToolRegistry", dependency injection) without an explicit ask. The codebase deliberately prefers shallow, readable code.
- Don't delete or rename a tool that's been published, even if it returns `API_UNAVAILABLE`. MCP clients may be pinned to the name.
- Don't bump the version or edit the README version history in a PR; the release does that (see step 6 above).
- Don't skip tests to make a commit go through. If a test fails, fix the root cause.
- Don't commit the `.env` file or any secrets. Check `git status` before every commit.
