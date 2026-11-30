# Checkbook Alaska MCP

Read-only tools over the State of Alaska payment checkbook
([checkbook.alaska.gov](https://checkbook.alaska.gov)), published by the
Division of Finance under AS 37.05.210. What was measured about the source is
in [SOURCE_NOTES.md](../SOURCE_NOTES.md); this page describes the server.

## How it answers

From a SQLite snapshot (`data/alaska_checkbook.sqlite`), not from the portal.

| | |
|---|---|
| Source | Payments: "Expense Details Updated", `stateofalaska.data.socrata.com/d/qdjq-crxc`, the dataset behind the portal. Revenue: "Revenue Data Detail", `y7di-q72w`. Both open, no key. |
| Build | `scripts/build_snapshot.py` pulls both datasets whole as CSV (about eight requests) and loads them into one file. |
| Verification | The build fails, changing nothing, unless for each dataset the rows loaded equal the portal's count and net totals agree to the cent, measured before and after the pull. |
| Archive | A build replaces only the fiscal years present in the pull. A year the portal has stopped serving is kept. A year is never replaced by a pull with under half its rows unless `--allow-shrink` is passed. |
| Raw copy | Each pull is saved to `data/raw/` as gzipped CSV. Back it up: `data/` is not in git. |
| Delivery | The file is packaged inside the Lambda. Refresh = rebuild and redeploy. |
| Live requests | Only `data_status`: the metadata of both datasets, fetched in parallel (the portal answers each in about 0.2 s, but connecting from Lambda can stall for seconds), cached six hours per container (a failed check, one minute). The snapshot is behind when the portal's `rowsUpdatedAt` differs from the one recorded at build, or its row count differs. |

The file is about 40 MB for four months of data, so a full fiscal year is
about 120 MB (roughly 20 MB zipped). Lambda's limits are 50 MB for a directly
uploaded zip and 250 MB unzipped, which the second fiscal year will approach:
moving the snapshot to S3 (v2 in the work order) is needed before then.

## What the data is, and is not

- **Unaudited** payments by state departments, updated monthly.
- **One fiscal year upstream.** The portal holds the current state fiscal year
  only and empties the dataset each July.
- **Fiscal year N runs July 1 of N-1 through June 30 of N.** `fiscal_year` is
  derived from the payment date. The portal's own `FY` label is something else
  (it showed 2026 for FY2027 payments) and is kept as `portal_fy`.
- **Not total state spending.** No payroll, no Permanent Fund Dividend
  payments, and certain payment systems are excluded. State corporations
  (University of Alaska, Alaska Railroad, AIDEA, AHFC, AGDC, Permanent Fund
  Corporation) do not appear as spenders, only as payees.
- **Net amounts.** Negative rows are refunds and corrections.
- **Aggregates.** "Miscellaneous Benefits" pools confidential payments to
  individuals (about 18% of dollars, mostly retiree health benefits). It is
  listed in `aggregate_vendors` in the config and flagged wherever it appears.
- **Unnormalized vendor names.** One entity can have several spellings.
- **No contract, purchase-order or bid field.**
- **Individuals.** Some payees are private persons. Nothing beyond the payment
  row is loaded: no addresses, no phone numbers, no `alias_dba`.

## Tools

Names carry the plugin prefix on the wire: `alaska_checkbook__spending_stats`.
All are read-only and declare an `outputSchema`.

| Tool | Purpose |
|---|---|
| `data_status` | Fiscal years held with rows, net total and date range; snapshot date; live comparison with the portal and whether the snapshot is behind |
| `spending_stats` | Row count and net total, optionally grouped by up to three fields; `stat_type` adds avg, min, max or median |
| `search_by_vendor` | Case-insensitive substring search; each spelling listed separately with its own total |
| `top_vendors` | Ranking by net total with filters; aggregates flagged, or left out with `exclude_aggregates` |
| `get_line_items` | Payment rows with filters, sort, limit and offset |
| `list_field_values` | Distinct values of a field with rows and net total: how to find exact names |
| `query_checkbook` | Escape hatch: one SQL WHERE expression over the payment fields |
| `revenue_stats` | Monthly revenue by fund, department and revenue source: net total, optionally grouped (see [Revenue](#revenue)) |

### Filters

`fiscal_year`, `month` (calendar, 1-12), `date_from`, `date_to`, `department`,
`division`, `expense_category`, `expense_type`, `fund` (code), `fund_name`,
`payment_method`, `vendor` (exact spelling), `vendor_contains`, `vendor_state`,
`min_amount`, `max_amount`. The vendor tools take the subset that does not
name a vendor.

A text filter is matched exactly (ignoring case) when the value is a real
value, otherwise as a substring; when a substring matches several values the
response says which. A value that matches nothing is an error carrying the
closest real values, never an empty result.

### Fields

`fiscal_year`, `month`, `payment_date`, `department`, `division`,
`expense_category`, `expense_type`, `description`, `fund`, `fund_name`,
`vendor`, `vendor_state`, `payment_method`, `check_number`, `transaction_id`,
`invoice_number`, `invoice_date`, `amount`, `dept_code`, `division_code`,
`expense_code`, `expense_description`, `issue_date`, `payment_status`,
`portal_fy`, `portal_period`, `row_id`, `source`.

These are the State's names. The portal's app calls department `org1`,
division `org2`, expense category `org3` and expense type `expense_category`;
`query_checkbook` answers a portal-style name with the name to use instead.

### Output

- The first line is `TOTAL MATCHING`: the full count and net total, whatever
  the limit.
- Qualifications follow as `NOTE:` lines, then a compact pipe-delimited table.
- Every response ends with a provenance block: source, snapshot date, fiscal
  years held, filters applied, retrieval time.
- A clamped limit prints `LIMIT CLAMPED: requested N, used M`.
- Text is capped at 80,000 characters; rows are dropped from the end with a
  `TRUNCATED` note until it fits.

Each `NOTE:` is also a structured caveat with a stable code: `NET_OF_REFUNDS`,
`PARTIAL_YEAR`, `ALL_YEARS_COMBINED`, `YEAR_NOT_PUBLISHED`, `AGGREGATE_VENDOR`,
`VENDOR_SPELLING_VARIANTS`, `TRUNCATED`, `LIMIT_CLAMPED`, `NO_ROWS_MATCHED`,
`OFFSET_PAST_END`, `SUBSTRING_MATCH`, `NOT_TOTAL_STATE_SPENDING`,
`VENDOR_STATE_IS_NOT_GEOGRAPHY`, `SNAPSHOT_STALE`, `LIVE_CHECK_UNAVAILABLE`,
and for revenue `REVENUE_COUNTED_BY_FUND`, `REVENUE_SOURCE_NOT_NAMED`,
`REVENUE_NOT_LOADED`.

### A fiscal year that is not held

Asking for a year the snapshot lacks is answered, not refused: the text opens
`FY2025 IS NOT PUBLISHED HERE`, and the structured result has
`status: "year_not_published"` and no totals. A held year with no matching
rows is a different result (`status: "ok"`, caveat `NO_ROWS_MATCHED`).

### `query_checkbook`

One filter expression: comparison operators, `AND`/`OR`/`NOT`, `IN`,
`BETWEEN`, `LIKE` (case-insensitive), `IS NULL`, and the functions `upper`,
`lower`, `trim`, `length`, `substr`, `instr`, `replace`, `coalesce`, `ifnull`,
`nullif`, `abs`, `round`, `strftime`, `date`.

Three layers keep it to that:

1. A validator rejects statement shapes (`UNION ... SELECT`, any `SELECT`,
   `;`, comments, quoted identifiers) outside string literals. Words inside
   quotes are data: `vendor LIKE '%UNION%'` is a normal question.
2. Every bare word must be a field, a keyword or a listed function.
3. The query runs on a read-only connection under a SQLite authorizer that
   permits reading the `payments` columns and calling the listed functions,
   and nothing else. A query running past the tool's time budget is stopped.

## Revenue

`revenue_stats` answers from the `revenue` table, loaded from the portal's
Revenue Data Detail: one row per month, fund, department and revenue type,
about 300 to 350 rows a month (1,250 for July to October 2026). There are no
payers and no individual receipts.

- **Revenue as booked to each fund, not total state revenue.** Money moved
  between funds (General Fund to the Permanent Fund Dividend Fund or the
  Public Education Fund) can appear as revenue of both, and retirement and
  trust funds are included. Every answer carries `REVENUE_COUNTED_BY_FUND`.
- **"FUND ONLY".** The largest revenue source (64% of net revenue in FY2027 so
  far) is revenue booked to a fund with no source named: the data does not say
  whether it is a tax, a royalty, investment income or a transfer. Its share
  is stated (`REVENUE_SOURCE_NOT_NAMED`); `exclude_fund_only=true` leaves it
  out.
- **Net.** Pension and retiree health trust funds have months that are
  negative by tens of millions.
- **Fiscal year.** Upstream gives a `year` and a month name. `year` is read as
  the calendar year (July-October 2026 arrive as 2026, fiscal 2027). The FY
  label reading agrees until January; a revenue month that maps to a fiscal
  year the payments do not hold stops the build, so the first January load
  settles which reading is right.
- **Partial year.** A revenue year is complete when June is in.
- Filters: `fiscal_year`, `month`, `department`, `fund` (code), `fund_name`,
  `revenue_source`, `exclude_fund_only`. Group by up to three of
  `fiscal_year`, `month`, `year_month`, `department`, `fund`, `fund_name`,
  `revenue_source`.
- **Department names.** The revenue data names departments without "Department
  of" ("Revenue"; the payments say "Department of Revenue"). `revenue_stats`
  accepts either form.
- The `revenue` table is not reachable from `query_checkbook`: the authorizer
  permits the `payments` columns only.
- `data_status` lists the revenue held, and its live check covers both
  datasets.

## Configuration

```yaml
plugins:
  alaska_checkbook:
    enabled: true
    snapshot_path: "data/alaska_checkbook.sqlite"
    timeout: 10              # whole tool call, seconds
    live_check_timeout: 10    # data_status's check of the portal
    aggregate_vendors:
      - "Miscellaneous Benefits"
```

The `instructions:` block in `config-alaska-checkbook.yaml` states dated facts
(years held, pull date, last payment date). `tests/test_instructions.py`
compares them with the snapshot and fails after a rebuild until they are
brought up to date.

## Not built yet

- The snapshot in S3 with a scheduled rebuild (v2).
- Earlier fiscal years. The Division of Finance page that linked Payment
  Detail Reports is gone; there is no public source today.
- The other AS 37.05.210 reports, which are open datasets on the same domain:
  fund balance, employee counts, and the quasi-corporation files (see
  SOURCE_NOTES.md section 8).
