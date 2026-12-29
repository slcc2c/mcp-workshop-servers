# mcp-server — Dark Factory Scale Queue

Status: Active

Offline Python FastMCP gateway and security tests on `main`. Verify with `/Users/spencer/repos/mcp-server/.venv/bin/pytest tests/unit -q`.

## Wave 1 — Active Queue

- [ ] [factory:ready] Fix the two E501 line-length lint errors in `tests/unit/test_skill_registry.py` and add unit tests verifying zero-307 trailing-slash normalization across `/mcp` and `/profiles/*/mcp`.
- [ ] [factory:ready] Add fail-open MLflow `SpanType.TOOL` middleware tests confirming sensitive keys are redacted and tracking failures open the 60-second circuit breaker without failing MCP calls.
- [ ] [factory:ready] Add unit tests for the SQLite + FTS5 `memory` server covering `memory_export` and `memory_import` round-trip idempotency, malformed JSON rejection, and tag-filter queries.
- [ ] [factory:ready] Add symlink-escape and `..` traversal regression tests for the `filesystem` MCP server verifying strict `Path.resolve().is_relative_to()` containment on temp directories.
- [ ] [factory:ready] Expand unit tests for `mcp-stack config audit` detecting duplicate direct client entries, invalid profile URLs, and plaintext token literals in generated configs.
- [ ] [factory:ready] Add unit tests for upstream federated MCP proxy probing confirming unreachable upstreams time out cleanly and emit structured offline status records.
- [ ] [factory:ready] Add unit tests for single-use 60-second `/api/v1/` login token exchange verifying expired tokens, reused tokens, and missing cookies fail closed with 401.

## Wave 2 — Staged Milestones

<!--
- [ ] Add automated `ruff check src tests` gate once baseline formatting stays clean.
- [ ] Expand React `/ui` Vitest component coverage for Span Drilldown filters and server health badges.
-->
