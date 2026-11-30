# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

This is the Checkbook Alaska MCP server: a standalone fork of the Anchorage Open Checkbook server, with no upstream sync. The shell here is Windows PowerShell; `scripts/deploy.sh` is the one bash script and runs under Git Bash.

## Build & Development Commands

```powershell
# Install dependencies (uv preferred, pip fallback)
uv sync --extra dev                  # or: pip install -r requirements-dev.txt
# (plain `uv sync` installs no pytest, ruff or aiohttp: they are the [dev] extra)

# Build the data snapshot (required before the server will start)
uv run python scripts/build_snapshot.py

# Run local MCP server (no Lambda needed)
Copy-Item config-alaska-checkbook.yaml config.yaml
uv run python scripts/local_server.py     # Serves on http://localhost:8000/mcp
uv run python scripts/smoke_prod.py http://localhost:8000/mcp   # end-to-end check

# Tests
uv run pytest tests/ -n auto                                        # All tests, parallel
uv run pytest tests/test_alaska_checkbook_plugin.py -v               # Single file
uv run pytest tests/test_alaska_checkbook_plugin.py::TestTotals -v   # Single class
uv run pytest tests/ --cov=plugins --cov-report=term-missing         # With coverage (80% minimum)

# Linting (ruff)
uv run ruff check plugins/ tests/
uv run ruff format plugins/ tests/

# Deploy to AWS (Git Bash)
bash scripts/deploy.sh --environment staging
```

## Architecture

**Core rule: One Fork = One MCP Server.** Each deployment runs exactly ONE plugin. This is enforced at config validation time and at runtime.

**The MCP server core is a dependency, not code in this repo.** `core/` and `server/` come from the [`opencontext-core`](https://github.com/codeforanchorage/opencontext-core) package, pinned to a tag in `requirements.txt` and `pyproject.toml` (keep the two in step; `tests/test_core_dependency.py` checks). Do not re-create `core/` or `server/` here: a local copy shadows the package. `scripts/deploy.sh` installs the package next to `plugins/` in the Lambda zip. Run commands from the repo root, which is where the installed core looks for `plugins/`.

**Request flow:**
```
Claude → HTTP POST /mcp
  → Lambda (server/adapters/aws_lambda.py) or scripts/local_server.py
  → server/http_handler.py → core/mcp_server.py (JSON-RPC 2.0)
  → core/plugin_manager.py → plugins/alaska_checkbook → SQLite snapshot
```

**This server answers from a snapshot, not from the portal.** That is the main difference from the Anchorage checkbook server it was forked from, which proxies an ArcGIS feature service. Checkbook Alaska publishes only the current state fiscal year and empties its dataset every July, so the snapshot is also the archive.

**Plugin files** (`plugins/alaska_checkbook/`):

- `snapshot.py`: schema, the upstream pull, the loader and the read-only connection. Standard library only, so `scripts/check_snapshot.py` can import it by path with any Python. The tests build their fixture database with the same `load_rows` that builds the shipped one.
- `plugin.py`: the eight tools, the `FIELDS` registry, caveats, rendering.
- `where_validator.py`: the readable first check on a raw WHERE clause.
- `config_schema.py`: pydantic config; unknown keys are refused.

`SOURCE_NOTES.md` records what was measured about the source (endpoints, fields, the fiscal-year label, row identity). Read it before changing the snapshot or the field names. `docs/CHECKBOOK.md` is the server's reference.

## The snapshot

`data/alaska_checkbook.sqlite`, built by `scripts/build_snapshot.py` from the open SODA dataset `stateofalaska.data.socrata.com/resource/qdjq-crxc`. `data/` is gitignored.

Rules that must hold, each pinned in `tests/test_snapshot.py`:

- **The build fails loudly and changes nothing** unless rows loaded equal the upstream count and net totals agree to the cent. It works on a copy and swaps the file in only on success.
- **Keep every year.** A build replaces only the fiscal years present in the pull. Never drop a year because upstream stopped serving it. A year is not replaced by a pull holding under half its rows without `--allow-shrink`.
- **`fiscal_year` is derived from the payment date** (July onward is the next year). The portal's `fy` column is NOT the state fiscal year: it labelled FY2027 payments 2026. It is stored as `portal_fy` and never used for logic.
- **Money is summed in integer cents** (`amount_cents`). `amount` is the same value as a float for display and filters.
- **Row ids are not keys.** The portal reissues every `:id` on each monthly load.
- **Vendor private data is not loaded.** `alias_dba` is not requested from upstream and the separate Vendor Dataset (addresses, phones) is never touched. Do not add either.

**Revenue** (`revenue` and `revenue_meta`, from the Revenue Data Detail dataset `y7di-q72w`) is loaded by `load_revenue` in the same build, by the same rules (exact count and cents, keep every year, no shrink). Pinned in `tests/test_snapshot.py::TestRevenue`:

- Upstream's `year` is read as the **calendar** year of the month. Every revenue fiscal year must be one the payments hold; otherwise the build stops. That check is what catches it if `year` turns out to be an FY label when January data arrive: fix `clean_revenue_row` and `SOURCE_NOTES.md` then, do not loosen the check.
- `revenue_stats` always says it is revenue booked per fund, not total state revenue (`REVENUE_COUNTED_BY_FUND`), and states the "FUND ONLY" share. The `revenue` table is outside `query_checkbook`'s authorizer; keep it so.
- A snapshot built before revenue has no revenue tables: `read_meta` returns no revenue years and `revenue_stats` answers `REVENUE_NOT_LOADED`.

`data/raw/` holds each pull as gzipped CSV. It is the only way to reload a fiscal year after July; it is not in git and must be backed up elsewhere: build with `--upload`, which copies the raw pull and the snapshot to the private, versioned bucket `alaska-checkbook-opencontext-data` (`raw/`, `snapshot/`) after a successful build.

Indexes are deliberately few (fiscal year, vendor, payment date). Department, category and fund have at most a few hundred values; indexing them added a third to the file and a full scan of a fiscal year takes under a tenth of a second.

**Size.** About 40 MB per four months, so about 120 MB per fiscal year. Lambda allows 250 MB unzipped. Before the snapshot holds two full years it must move to S3 (v2: scheduled ingest Lambda, query Lambda downloads to `/tmp` on cold start and checks the ETag).

## Tool behaviour that is contract

Each is enforced by a test in `tests/test_alaska_checkbook_plugin.py`; change the test deliberately rather than deleting it.

- **A fiscal year not held is an answer, not an error and not a zero.** `_parse_year` raises `_YearNotHeld`; `execute_tool` turns it into the "NOT PUBLISHED HERE" result with `status: "year_not_published"` and no totals.
- **Caveats come from ONE list.** `_caveat()` builds them; the text prints each `message` as a `NOTE:` line and the structured half emits the objects. A test asserts every structured caveat appears in the text.
- **Every tool declares an `outputSchema`**, which is binding. All share one envelope (`status`, `filters`, `caveats`, `snapshot`); tool-specific properties are optional because the year-not-published result carries only the envelope. A new caveat code must be added to `CAVEAT_CODES` or schema validation fails.
- **`filters` echoes only what was applied.** `_filters` reads only the names in `allow`.
- **A filter value that matches nothing is refused** with the closest real values. A substring matching several values is applied and reported (`SUBSTRING_MATCH`).
- **Aggregates are flagged** wherever a vendor is shown. The list is `aggregate_vendors` in the config.
- **Caller errors raise `ToolInputError`** and log at WARNING without a traceback.
- **`query_checkbook` is guarded three ways**: the validator, the identifier check, and `_run_guarded`'s SQLite authorizer (only `payments` columns and `ALLOWED_FUNCTIONS`). The authorizer is the enforcement; do not weaken it because the validator "already checks". Adding a function means adding it to both `ALLOWED_FUNCTIONS` and `SQL_RESERVED`.
- **`UNION` inside a quoted LIKE pattern must work.** The validator masks string literals before scanning for statement shapes.
- **Both halves are capped** at `MAX_RESPONSE_CHARS` (the text, and the structured content as JSON); `_fit` drops rows from the end until each fits and says so.

## Configuration

`config-alaska-checkbook.yaml` is the tracked source of truth; `config.yaml` is the gitignored copy that ships, and the two must be byte-identical (`tests/test_deployment_config.py`, and `deploy.sh` refuses otherwise). Config does NOT support `${ENV_VAR}` substitution. For Lambda, `config.yaml` is shipped inside the package.

**The `instructions:` block states dated facts**: fiscal years held, pull date, last payment date, the aggregate's share, the revenue months held. `tests/test_instructions.py::TestInstructionsMatchTheSnapshot` compares them with the built snapshot. After a rebuild that changes them the test fails: update the text, copy the config, then deploy.

`lambda_memory` and `lambda_timeout` are read from `config.yaml` in preference to the tfvars (see the `locals` block in `terraform/aws/main.tf`); `lambda_name` is the opposite. `terraform/aws/config.yaml` is a build artifact written by `deploy.sh`.

**Timeout ladder**, each layer under the one above:

| Layer | Value | Why |
|---|---|---|
| API Gateway integration | 29s | hard REST limit |
| Lambda (`lambda_timeout`) | 28s | self-terminates before the gateway gives up |
| Plugin (`timeout` + `live_check_timeout`) | 10s + 10s | local queries share one budget, enforced by a SQLite progress handler; `data_status` adds two parallel metadata requests to the portal |

**How long the plugin object lives.** The Lambda adapter keeps the plugin and its SQLite connection for the life of a warm container. The snapshot file cannot change under a running container (it is part of the package), so nothing needs refreshing. The one cache with a lifetime is the live comparison in `data_status` (`_LIVE_CHECK`, module level: six hours, or one minute after a failed check).

## Deploying

`bash scripts/deploy.sh -e staging|prod` is the only supported path (`--yes` skips the confirmation prompt). It enforces:

- **`config.yaml` must equal `config-alaska-checkbook.yaml`.**
- **`data/alaska_checkbook.sqlite` must exist and pass `scripts/check_snapshot.py`**, which prints the fiscal years about to go live. The file is copied into the package at `data/`.
- **The working tree must be a commit** (`--allow-dirty` is for emergencies). The snapshot is gitignored, so `BUILD_INFO.json` also records `snapshot_pulled_at`.
- **Dependencies come from `uv.lock`.**

Deploy to staging first, run `python scripts/smoke_prod.py <staging-url>`, then prod and `python scripts/smoke_prod.py` (no argument targets prod). The smoke test pins no figures: it reads the year held from `data_status` and checks the other tools against it.

The Terraform workspaces are `alaska-checkbook-staging` and `alaska-checkbook-prod`, in this server's own state bucket `alaska-checkbook-opencontext-tfstate`. The bucket must exist before the first deploy (`terraform/bootstrap`), and the first deploy of each environment needs `--create-workspace`. Never point this repo at another server's workspace. Custom domain: `alaska-checkbook.codeforanchorage.org`.

Cost controls are the fleet's, in `terraform/aws/`: reserved concurrency (30 prod, 5 staging), stage throttles from the tfvars, 14-day Lambda and 30-day access log retention, alarms when `alarm_sns_topic_name` is set, and the shared fleet WAF.

## MCP conformance invariants

These are contracts, not preferences — each is enforced by a test. If you change
the behaviour, change the test deliberately rather than deleting it.

- **Protocol negotiation is dual-era.** `MCPServer.SUPPORTED_PROTOCOL_VERSIONS` is
  `MODERN_PROTOCOL_VERSIONS` (2026-07-28) + `LEGACY_PROTOCOL_VERSIONS`, newest
  first. The era is picked per request (`MCPServer.request_era`): `initialize` is
  legacy; a body whose `params._meta` carries
  `io.modelcontextprotocol/protocolVersion` is modern; a modern
  `MCP-Protocol-Version` header with no `_meta` is a malformed modern request, not
  a legacy one to serve quietly. `initialize` negotiates ONLY legacy versions:
  it echoes the client's `protocolVersion` when that is a legacy revision we
  serve, answers the spec-defined default 2025-03-26 when the client names
  none, and answers the newest legacy revision (2025-11-25) for anything else
  -- so a client asking for 2026-07-28 on the handshake gets 2025-11-25. An
  absent `MCP-Protocol-Version` header means 2025-03-26 and is NOT an error; a
  header naming a version served in neither era is HTTP 400 with `-32022` and
  the supported list. That header check applies to `initialize` too: the
  version to negotiate goes in the body, and a client that also sends an
  unsupported header on the handshake is refused before it.
- **Modern-era rules** (spec 2026-07-28, tested in `tests/test_modern_protocol.py`):
  `_meta.protocolVersion` and `_meta.clientCapabilities` are required (`-32602`,
  HTTP 400 when missing); a version not in `MODERN_PROTOCOL_VERSIONS` — including
  our own legacy ones — is `-32022`/400; `server/discover`, `tools/list` and
  `tools/call` are served, everything else (`ping`, `initialize`, `resources/*`)
  is `-32601` on HTTP **404** (legacy keeps `-32601` inside a 200); every modern
  result carries `resultType: "complete"` and `_meta` serverInfo, and
  `server/discover` / `tools/list` carry `ttlMs` + `cacheScope`. `Mcp-Method`,
  `MCP-Protocol-Version` and (for `tools/call`) `Mcp-Name` must be present and
  mirror the body, `=?base64?…?=` sentinel included, else `-32020`/400. No
  session is minted or echoed on a modern request. Legacy clients must see no
  change at all.
- **Error codes** — `ping` returns `{}` (legacy). Unknown method is `-32601`. Unknown
  tool and malformed `tools/call` (non-object `params`, missing `name`, non-object
  `arguments`) are `-32602` on HTTP 200 in both eras — a bad tool argument is not a
  malformed envelope. Accepted notifications are HTTP 202 with an empty body.
- **Caller errors never log a traceback.** Raise `ToolInputError` (a `ValueError`
  subclass) for anything the caller got wrong; it logs at WARNING. Genuine server or
  upstream faults keep `ERROR` plus `exc_info` — that is what those logs are for.
  `tests/test_caller_error_logging.py` pins this for every caller-error class.
- **The Origin allowlist is enforced** with HTTP 403 before any routing or plugin
  code, not merely reflected in CORS headers. Requests with NO Origin are allowed —
  DNS rebinding is browser-only and every native client sends none.

## CI

GitHub Actions (`.github/workflows/ci.yml`) runs on push to `main`/`develop` and on PRs:

| job | what it runs |
|---|---|
| `lint` | `ruff check` **and** `ruff format --check` over `plugins/ tests/` |
| `test` | `pytest -n auto` with coverage, gated at `--cov-fail-under=80` |
| `security` | `pip-audit -r requirements.txt` (the runtime surface that ships in the Lambda) |
| `go-client` | `go vet` + `go test` in `client/` |
| `terraform` | `terraform fmt -check -recursive terraform/` |

`terraform validate` is not run: it requires `terraform init` against the S3 backend, and CI holds no AWS credentials by design.

The ruff version is pinned to 0.15.11 in both `pyproject.toml` `[dev]` and the pre-commit rev; keep them equal. Line length is ruff's default 88.

CI has neither `config.yaml` nor `data/`, both gitignored, so the suite must never depend on them. The tests that read the real snapshot (`tests/test_real_snapshot.py`, `TestInstructionsMatchTheSnapshot`) and `TestConfigCopiesInSync` skip there by design; everything else runs against a synthetic snapshot built in `tests/conftest.py`. No test calls the portal.
