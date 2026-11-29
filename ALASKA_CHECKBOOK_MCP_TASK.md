# Work order: Alaska Checkbook MCP server

Repo: `alaska-checkbook-mcp` · Working dir: `C:\projects\alaska-checkbook` · Shell: Windows / PowerShell
Target: `https://alaska-checkbook.codeforanchorage.org/mcp`, its own Lambda in us-west-2, same fleet pattern as the other Code for Anchorage MCP servers.

Read this whole file before changing anything. Do Phase 0 and report back before writing plugin code.

---

## 1. What this is

A read-only MCP server over **Checkbook Alaska** (checkbook.alaska.gov), the State of Alaska Division of Finance's payment checkbook. It is the state-level sibling of the Anchorage Municipal Checkbook server and should feel the same to a model: same tool names, same output style, caveats delivered in the `instructions:` block.

It is NOT the same kind of backend. Anchorage's checkbook is an ArcGIS feature service with server-side statistics. Alaska's is a Socrata "Open Expenditures" site, and the usable public door is a small JSON endpoint with exact-match filters and paging only. So this server answers from a **snapshot** it builds itself, not by proxying each question upstream.

## 2. Verified facts about the source (checked 2026-11-29)

- `checkbook.alaska.gov` is a CNAME to `alaska-state.spending.socrata.com` (Socrata Open Expenditures).
- Public, keyless endpoint: `GET https://checkbook.alaska.gov/api/checkbook_data.json?year=2026&limit=2&page=1`
- Response shape: `{ "data": [...], "count": <int>, "total_amount": <float> }`
- `year=2026` returned `count: 85593`, `total_amount: 2535472148.45`. (On 2026-09-21 a third party measured 41,751 rows / $1.179B for the same year, so the year is still filling in monthly.)
- Row fields seen: `fund`, `expense_category`, `vendor`, `amount`, `payment_date`, `org1` (department), `payment_id`. First row: fund 1097, Retirement Benefits, vendor "Miscellaneous Benefits", $1,713,061.25, 2026-07-01, Department of Administration.
- Paging is 1-based `page` + `limit`. Known filter params (exact match): `year`, `vendor`, `org1`, `expense_category`. Sort: `sort_field` in {amount, payment_date, vendor, org1, expense_category}.
- Reported by a third party, not re-verified: only one fiscal year is published. Other years and an omitted year return `count: 0`.
- The underlying Socrata SODA dataset on sibling portals is login-gated (403). Do not depend on it.
- Division of Finance says: updated monthly; state fiscal year is July 1 to June 30 with year-end accruals recorded through August 31; most payments are aggregated per disbursement and some by expense type to protect confidential information; certain payment systems are excluded; Permanent Fund Dividend payments are not shown; payment purpose has three levels (Expense Category, subcategory, Expense Type).
- The site also advertises revenue, staffing, fund balance and quasi-corporation reports under AS 37.05.210. Not yet located as data.

## 3. Phase 0: probe and write `SOURCE_NOTES.md` (stop and report after this)

Use a polite client: one request at a time, a descriptive User-Agent with a contact address, back off on 429/5xx. Record every answer with the exact URL used.

1. Max `limit` the endpoint honors, and how long a full pull of `year=2026` takes.
2. Which `year` values return rows (try 2019 through 2027, and "All Years"). What does `year` mean here? A row dated 2026-07-01 sits in `year=2026`, which is either an accrual-period row or a sign the label is not the state fiscal year. Settle it from the min/max `payment_date` per year.
3. Full field list across a large sample, including sparse fields (subcategory, expense type, description, vendor location, any `custom_checkbook_field*`). Null rates per field.
4. Negative amounts: do they exist, and how large? (Decides whether totals are net.)
5. Is `payment_id` unique and stable between two pulls? Any exact duplicate rows?
6. Other endpoints the site's own pages call. Open the site in a browser, watch the network tab, and list every `/api/*.json` call (totals, rollups by department or category, vendor autocomplete, export/download). A server-side group-by endpoint would change the design in section 4.
7. Are state corporations (AIDEA, AGDC, AHFC, Alaska Railroad, Permanent Fund Corp., University) present as `org1` values?
8. Where the revenue, staffing, fund balance and corporation reports live, and whether any are machine-readable.
9. The Division of Finance "Payment Detail Reports" (Excel and CSV) linked from `https://doa.alaska.gov/dof/reports/ckbkonline.html`: which fiscal years, exact file URLs, columns, and how the columns map to the API fields.
10. Distinct counts: vendors, `org1`, `expense_category`, `fund`. Top 20 vendors by total, and what share of dollars sits under aggregate pseudo-vendors such as "Miscellaneous Benefits".

Stop here. Report findings and anything that contradicts section 2.

## 4. Architecture

Start from the Anchorage checkbook repo (the one holding `plugins/anchorage_checkbook/` and `config-anchorage-checkbook.yaml`). Clone it into this directory as a standalone fork with no upstream sync, the same way alaska-geoportal-mcp was forked from anchorage-gis-mcp. If the repo URL is unclear, ask.

- New plugin `plugins/alaska_checkbook/`, new `config-alaska-checkbook.yaml`. Set `anchorage_checkbook.enabled: false`. **Do not touch `core/`.**
- **Snapshot, not proxy.** `scripts/build_snapshot.py` pages the whole published year into a SQLite file (`data/alaska_checkbook.sqlite`) with indexes on vendor, org1, expense_category, fund, payment_date, plus a `snapshot_meta` table (pull timestamp, upstream `count` and `total_amount` at pull time, row count loaded). The build must fail loudly if loaded rows != upstream count or the sums differ by more than a cent.
- **v1 (ship this first):** the SQLite file is bundled in the Lambda package. Refresh = rerun the snapshot script and redeploy. The source updates monthly, so this is enough to go live.
- **v2 (after v1 is in prod):** snapshot lives in S3; a small EventBridge-scheduled ingest Lambda rebuilds it weekly; the query Lambda downloads to `/tmp` on cold start and checks the ETag. Nothing else changes.
- **Keep every year.** The portal appears to publish only the current fiscal year, so the snapshot is also the archive. The build appends new years and replaces only the year it just pulled. Never drop a year because upstream stopped serving it. Commit or back up each closed year.
- One cheap live call is allowed at query time: `data_status` fetches upstream `count` / `total_amount` for the current year and reports whether the snapshot is behind.

## 5. Tool surface (mirror the Anchorage checkbook server)

Prefix `alaska_checkbook__`. All read-only.

| Tool | Purpose |
|---|---|
| `data_status` | Years held, rows and net total per year, snapshot date, live upstream count/total and whether the snapshot is stale |
| `spending_stats` | Sum/count/avg/min/max/median grouped by any of `org1`, `expense_category`, `fund`, `vendor`, `fiscal_year`, `month`; filters on the same fields |
| `search_by_vendor` | Case-insensitive substring search; lists each distinct spelling separately with its own total |
| `top_vendors` | Ranking with optional department / category / year filters; flags aggregate pseudo-vendors |
| `get_line_items` | Raw rows with filters, sort, limit; explicit `LIMIT CLAMPED` line when clamped |
| `list_field_values` | Distinct values and counts for a field (how the model finds exact department and category names) |
| `query_checkbook` | Escape hatch: a WHERE clause against the table, behind the fleet's sanitizer |

Carry over from the fleet, do not reinvent: compact pipe-delimited output at volume, TOTAL MATCHING first, visible clamps, a provenance line on every response (source, snapshot date, filters applied), friendly did-you-mean on bad field values. Confirm the WHERE sanitizer in the copied plugin no longer rejects substrings like `UNION` inside a LIKE pattern (that false positive was fixed in parcels/GIS in August; verify it here). Open the SQLite file read-only.

## 6. `instructions:` block (write this before the tools)

It reaches the model in `initialize`, before any tool call. Fill the bracketed parts from Phase 0. It must say:

- Unaudited State of Alaska payment data from Checkbook Alaska, republished monthly; this server answers from a snapshot dated [date].
- Years held: [list]. A year not listed is **not published here**, which is different from zero spending.
- [What `year` means, and that accrual-period rows through August 31 belong to the prior fiscal year, if Phase 0 confirms it.] Fiscal year N runs July 1 of N-1 through June 30 of N.
- Not everything is here: Permanent Fund Dividend payments and certain payment systems are excluded. [State corporations: present / absent.] Totals from this server are not total state spending.
- Some rows are aggregates, not payees. Vendors such as "Miscellaneous Benefits" pool confidential payments; never present them as a company and say so when they appear in a ranking.
- Vendor names are unnormalized; one entity can appear under several spellings.
- [Net vs. gross, if negatives exist.]
- There is no contract, purchase-order or bid-type field. This data says who was paid, by which department, for what category. It does not say why or under which contract.
- One worked example each for `spending_stats` and `search_by_vendor`.
- Routing: municipal spending goes to the Anchorage Municipal Checkbook server; statutes (AS 37.05.210 and 37.05.215 govern this site) and bills go to the Alaska legislature server.

## 7. Deploy (existing fleet pattern)

- `terraform/aws/backend.tf`: new state bucket name for this server; leave key, region, lock table, encrypt as they are.
- `terraform/aws/prod.tfvars`: `lambda_name = "alaska-checkbook-mcp-prod"`, `aws_region = "us-west-2"`, `config_file = "config-alaska-checkbook.yaml"`, `custom_domain = "alaska-checkbook.codeforanchorage.org"`. Keep memory, WAF and concurrency values unless the SQLite file needs more memory.
- `scripts/deploy.sh`: rename default Terraform workspaces to `alaska-checkbook-staging` / `alaska-checkbook-prod`, and make sure the packaging step includes `data/alaska_checkbook.sqlite`.
- Apply `COST_CONTROLS.md` as on the rest of the fleet: reserved concurrency, stage throttles, log retention, request-spike alarm, fleet tags.
- Update `README.md` and `CLAUDE.md` for Alaska; keep the MIT license and the OpenContext attribution.
- Write all docs and commands for PowerShell.

Build, test locally with `scripts/local_server.py`, and **stop**. I will run the state-bucket bootstrap, `terraform apply`, DNS, and add the server to the `mcp-stats` fleet table myself.

## 8. Tests and acceptance

Fixtures come from Phase 0, not from this file (the numbers in section 2 will have moved).

- Snapshot row count and net total equal upstream `count` / `total_amount` at build time.
- `spending_stats` grouped by `org1` sums to the year total.
- `search_by_vendor("anchorage")` returns the Municipality of Anchorage spellings separately.
- A year the snapshot does not hold returns the "not published here" message, never a bare zero.
- `top_vendors` flags aggregate pseudo-vendors.
- A LIKE pattern containing `UNION` works; `;` and stacked statements are refused.
- `data_status` reports stale when the upstream count differs from the snapshot.
- Largest single response stays under the fleet's payload cap.

## 9. Later, not now

- Earlier fiscal years from the Division of Finance Payment Detail CSVs, loaded into the same table with a `source` column, once Phase 0 shows how the columns map.
- Revenue, staffing, fund balance and corporation reports, if Phase 0 finds them as data.
- v2 S3 + scheduled refresh.
- A short courtesy note to the Division of Finance (907-465-2240) that this exists and how often it pulls.
