# Security Model — Checkbook Alaska MCP

This document describes the threat model and the defenses currently
enforced for the public deployment at
`https://alaska-checkbook.codeforanchorage.org/mcp`. Future contributors should
read this before changing anything in `plugins/alaska_checkbook/`,
`server/`, or `terraform/aws/`.

> Provenance: this file began as the Anchorage GIS fork's security model
> and came here by way of the Anchorage Open Checkbook fork.
> The network, CORS, logging and configuration sections describe `server/`
> and `terraform/aws/`, which are shared across the fork family and still
> apply verbatim. The plugin-specific sections have been rewritten — this
> server has a different upstream and a different attack surface.

## Threat model

- **Endpoint:** publicly reachable, unauthenticated, read-only over
  HTTPS. Anyone can issue JSON-RPC calls. Browsers, native MCP clients,
  and arbitrary HTTP clients all reach the same Lambda.
- **Data:** all of it is already public. The server answers from a
  SQLite snapshot packaged with the function, built from the State of
  Alaska's open "Expense Details Updated" dataset
  (`stateofalaska.data.socrata.com`, the data behind
  checkbook.alaska.gov). No write paths exist; no secrets are stored.
- **Realistic risks:**
  1. Denial of wallet (Lambda invocations). There is no upstream to
     spam: tools read a local file, and the one outbound request
     (`data_status`) is cached for six hours per container (a failed check for one minute).
  2. Query abuse through the `query_checkbook` escape hatch, the one
     tool that accepts a caller-authored WHERE clause.
  3. **Misinformation.** The highest-impact failure of a read-only
     public-data server is a confidently wrong number: a fiscal year
     that is not held reported as $0, four months of payments presented
     as a year, pooled confidential payments named as the State's top
     vendor. The guardrails against these are treated as part of the
     security posture, not as polish. See [CHECKBOOK.md](CHECKBOOK.md).
  4. **Exposure of individuals.** The State's data names private
     persons as payees and publishes a separate vendor dataset with
     street addresses and phone numbers. Public does not mean worth
     amplifying: this server loads the payment rows only (see Privacy
     below).

## Defenses in place

### Network and request shape

- **WAF per-IP rate limit** at 2000 req / 5 min in prod (raised from
  300 on 2026-11-17, because Claude.ai users share Anthropic's egress
  IPs) and 300 in staging, blocking mode. As of
  2026-08-04 (prod) and 2026-08-24 (staging) this is the **shared
  fleet ACL** `mcp-fleet-waf`, owned by the `mcp-stats` repo and
  resolved from SSM `/mcp-fleet/waf/web_acl_arn`, not a dedicated ACL
  (`terraform/aws/waf.tf`, `use_shared_waf = true` in both tfvars).
  **Change the rate limit in mcp-stats, not in this repo's tfvars** —
  once `use_shared_waf` is true, `waf_rate_limit_per_5min` here is no
  longer read. Staging has no custom domain, so its raw execute-api
  host is a non-member of the fleet ACL's Host-scoped rules and lands
  on the `rate-limit-unmatched-host` catch-all at 300/5min.
- **API Gateway throttling** at 15 rps / 30 burst in prod, 5 / 10 in
  staging, stage-wide via `aws_api_gateway_method_settings` reading
  `api_rate_limit` / `api_burst_limit` from `<env>.tfvars`. The usage-plan
  quota (3000 req/day prod, 1000 staging) applies only to API-key
  requests (the disabled `/mcp-gcc` route), not to the unkeyed public
  `/mcp` route.
- **AWS managed rule sets** (`KnownBadInputsRuleSet`, `CommonRuleSet`)
  in block mode, carried by the fleet ACL.
- **Lambda reserved concurrency** capped at 30 (prod) / 5 (staging) to
  bound cost and blast radius if the WAF is bypassed (`main.tf`,
  `<env>.tfvars`). On an unauthenticated endpoint this cap, not the
  WAF, is the real denial-of-wallet control. Verify it with
  `aws lambda get-function-concurrency` — `get-function-configuration`
  omits the field and makes a set cap look absent.
- **Timeout ladder**, each layer strictly under the one above:
  API Gateway 29s (a hard, non-adjustable AWS limit) > Lambda 28s >
  plugin HTTP 20s. Before 2026-08-25 the Lambda ran at 60s, so a slow
  request returned 504 to the client while continuing to hold a
  reserved-concurrency slot for another 31 seconds — ten such calls
  could lock prod. Pinned by `tests/test_deployment_config.py`.
- **HTTP method allowlist:** only `POST` and `OPTIONS` on `/mcp` and
  `/mcp-gcc` reach plugin code; `GET`/`DELETE` return 405
  (`server/http_handler.py`).

### Cross-origin and session

- **Disallowed browser Origins are REFUSED with 403**, on both the
  request path and the OPTIONS preflight
  (`server/http_handler.py::_origin_rejected`). This is the Streamable
  HTTP transport's DNS-rebinding defense and a spec MUST. Until
  2026-08-25 this server merely withheld CORS headers from unknown
  origins, which is **not** the same thing: the request was still
  served and its side effects still happened, and only the browser's
  reading of the reply was blocked.
- **Only a present Origin can be invalid.** Native MCP clients (Claude
  Desktop/Code, the claude.ai backend connector, curl, Lambda console
  tests) send no Origin and are unaffected by design.
- **CORS allowlist** is enforced in Lambda (not API Gateway) so the
  preflight honors the same list as the actual request
  (`_get_cors_headers`; `terraform/aws/api_gateway.tf` — OPTIONS uses
  AWS_PROXY, not MOCK).
- **`MCP-Protocol-Version` is validated.** The server is dual-era: it
  serves the legacy revisions (through 2025-11-25) and the stateless
  2026-07-28 revision. A header naming a version served in neither
  era returns 400 with `-32022` and the supported list; an absent
  header means 2025-03-26 and is not an error. On a 2026-07-28
  request the `Mcp-Method`, `MCP-Protocol-Version` and `Mcp-Name`
  headers must mirror the body, or the request is 400 with `-32020`.
- **`mcp-session-id` is a logging/tracing identifier**, not an auth
  token. Do not extend authorization decisions to depend on it without
  adding a real signing/verification step.

### Upstream calls

- **Query time: one fixed request.** `data_status` sends one aggregate
  query to a URL built from constants in
  `plugins/alaska_checkbook/snapshot.py`. No caller input reaches the
  host, the path or the query, so there is no open-proxy surface.
- **Build time** (`scripts/build_snapshot.py`, run by a maintainer, not
  by the Lambda): about four sequential requests to the same dataset,
  identified by User-Agent, backing off on 429 and 5xx.

### Privacy

- **Not requested from upstream, so never stored:** the `alias_dba`
  column (sometimes an address line) and the whole Vendor Dataset
  (`46bc-ekd3`: street address, city, ZIP, phone for about 97,000
  vendors, individuals included). `tests/test_snapshot.py::TestPrivacy`
  and `tests/test_real_snapshot.py::test_no_private_vendor_fields` pin
  this. Adding either is a security-review-required change.
- **Payee names are served**, because they are the data: some are
  private individuals. The server instructions tell the model to
  report what a question needs and not to compile profiles.

### Input validation

- **WHERE clauses** (the `query_checkbook` escape hatch only) pass
  three layers.
  1. `plugins/alaska_checkbook/where_validator.py` masks string-literal
     contents, then scans the remainder for statement **shapes** with
     word-boundary regexes (`UNION ... SELECT`, any `SELECT`, `INSERT
     INTO`, `ATTACH`, `PRAGMA`, …), forbidden sequences (`;`, `--`,
     `/*`, and SQLite's identifier quoting: double quotes, backticks,
     brackets) and a 2000-char cap. Parentheses must balance and never
     close below depth zero, because the clause is wrapped as
     `(<clause>)`. It deliberately does **not** use a keyword denylist:
     `UNION` is real vendor data (labor unions, credit unions), so
     `vendor LIKE '%UNION%'` must stay legal, and a test pins it. A
     regression here fails in the wrong direction: it would call real
     vendors SQL injection.
  2. Every bare word must be a field, a keyword or a listed function
     (`validate_against_schema`), with a did-you-mean on a miss.
  3. **The enforcement:** the query runs on a connection opened
     read-only and immutable, under a SQLite authorizer
     (`AlaskaCheckbookPlugin._run_guarded`) that allows reading the
     columns of `payments` and calling the functions in
     `ALLOWED_FUNCTIONS`, and denies everything else, including other
     tables, `sqlite_master`, `load_extension` and memory-hungry
     functions such as `randomblob`. A clause that slipped past layers
     1 and 2 still could not compile. A SQLite progress handler stops
     any query that runs past the tool's time budget.
- **`fields` and `order_by`** must name real fields
  (`FieldListValidator`, `OrderByValidator`); `group_by` and
  `list_field_values.field` are checked against fixed lists. No
  caller text is interpolated as an identifier.
- **Structured-parameter tools never see caller SQL.** The other six
  tools take typed filters and the server composes the WHERE clause
  itself with bound parameters. `_like` escapes `%`, `_` and `\` and
  the clause carries an `ESCAPE`, so a filter value cannot widen its
  own match with LIKE wildcards.
- **`PubDate` filters are rejected** wherever they appear — it is the
  ETL snapshot stamp, identical on every row, so a date filter on it
  matches everything or nothing.
- **Caller mistakes are classified, not conflated with faults.**
  `ToolInputError` / `UnknownToolError` / `InvalidToolParamsError` map
  to `-32602`/`-32601` and log at WARNING without a traceback, so a
  `-32603` with a stack trace again means the server actually broke.
  This is a security property in practice: before 2026-08-25 routine
  client probes filled the error logs with tracebacks, which is what
  makes a real fault unfindable.

### Logs

- **Sensitive headers and request-body keys redacted** by name match
  in `core/logging_utils.py` (`api_key`, `authorization`, `cookie`,
  `password`, `secret`, `token`, etc.).
- **CloudWatch retention** is 14 days (Lambda logs) and 30 days (API
  Gateway access logs) — `terraform/aws/main.tf`,
  `terraform/aws/access_logs.tf`.

### Configuration and secrets

- **No secrets in `config.yaml`.** The config is shipped **inside the
  deployment package** and read at runtime by
  `server/http_handler.py::_packaged_config_path` — not via the
  `OPENCONTEXT_CONFIG` environment variable, which AWS caps at 4KB and
  which this server's `instructions` block now exceeds. Either way it
  is plaintext. This is an **invariant**: any future plugin secret must
  go via AWS Secrets Manager or SSM Parameter Store with KMS, never the
  package or the env var.

## Architectural invariants

These are enforced by code today; do not relax them without explicit
discussion.

1. **One fork = one MCP server.** The single-plugin rule is enforced at
   config validation (`core/validators.py`) and at runtime
   (`PluginManager.load_plugins()`). Multiple enabled plugins is a hard
   error.
2. **No write paths.** The snapshot is opened read-only and immutable;
   the Lambda never builds or modifies it. If a plugin ever needs
   writes, treat it as a security-review-required change.
3. **Outbound scope = one fixed query to one dataset.** No caller input
   selects a host, a dataset or a query.
4. **No vendor private data.** `alias_dba` and the Vendor Dataset are
   not loaded.
5. **The data guardrails are load-bearing.** A fiscal year that is not
   held answers "not published here", a partial year is labelled,
   amounts are reported as net, and aggregate vendors are flagged. A
   change that makes any of these silent is a correctness regression
   with the same standing as a security one.

## Deferred / known gaps

| # | Issue | Status |
|---|---|---|
| 1 | `/mcp` is fully unauthenticated; rate-limit bypass via rotating IPs is feasible | accepted given public-data scope; reserved concurrency bounds the cost |
| 2 | CORS allowlist includes `localhost:6274` (MCP Inspector) in prod | accepted; revisit when non-public tools land |
| 3 | Config shipped in the package in plaintext | accepted as invariant; see above |
| 4 | No request-body size cap at API Gateway (Lambda's 6 MB ceiling applies) | open |
| 5 | Access-log `sourceIp` is raw; not hashed | open |

## Verifying a change

Before merging anything that touches `plugins/alaska_checkbook/`,
`server/`, `terraform/aws/`, or `core/`:

1. `pytest tests/ -q` — all must pass, including
   `tests/test_alaska_checkbook_plugin.py::TestRawWhere` (the WHERE
   validator, the authorizer and the `UNION`-in-a-LIKE regression),
   `TestEveryResponse` (structured output against the declared
   schemas), `tests/test_snapshot.py::TestPrivacy`, and
   `tests/test_deployment_config.py` (the timeout ladder).
2. Smoke-test locally, which now exercises the same
   `UniversalHTTPHandler` production runs:
   ```bash
   PYTHONIOENCODING=utf-8 python scripts/local_server.py
   python scripts/smoke_prod.py http://localhost:8000/mcp
   ```
3. For transport changes, confirm all six cases: no-Origin 200,
   `https://claude.ai` 200, `https://evil.example` **403**,
   `MCP-Protocol-Version: 1999-01-01` **400**, `2025-11-25` 200,
   `GET /mcp` 405. `scripts/smoke_prod.py` checks all of them.
4. Deploy with `bash scripts/deploy.sh --environment <env>`; it plans
   first and requires explicit `yes` before applying. Verify the
   Terraform workspace — this repo owns `alaska-checkbook-staging`
   and `alaska-checkbook-prod` in a state bucket shared with other
   MCPs.
5. After any apply, re-confirm the WAF is still attached:
   ```bash
   aws wafv2 get-web-acl-for-resource \
     --resource-arn "arn:aws:apigateway:us-west-2::/restapis/<api-id>/stages/<stage>" \
     --region us-west-2 --query "WebACL.Name" --output text
   ```
   It must print `mcp-fleet-waf`.

## Reporting issues

Email `brendanbabb@gmail.com` for sensitive reports. Public issues can go
to <https://github.com/codeforanchorage/alaska-checkbook-mcp/issues>.
