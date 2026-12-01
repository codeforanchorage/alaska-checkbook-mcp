# Checkbook Alaska: source notes (Phase 0)

Probed 2026-11-29, one request at a time, User-Agent
`alaska-checkbook-mcp-probe/0.1 (Code for Anchorage civic data project; +https://codeforanchorage.org)`.
No 429 or 5xx seen. Raw pull saved at `data/raw/expense_details_2026-11-29.csv` (SODA export with `:id`).

## What contradicts the work order (section 2)

| Work order said | Found |
|---|---|
| SODA dataset is login-gated (403); do not depend on it | **Open, no key.** `https://stateofalaska.data.socrata.com/resource/qdjq-crxc.json` answers full SoQL: `group by`, `sum`, `like`, `order`, `$limit=200000`. View metadata lists a public viewer grant. |
| Usable door is `checkbook_data.json`, exact-match filters, paging only | Three doors. SODA (above), a full CSV export (`/api/checkbook_data.csv?year=2026`), and server-side group-by (`/api/chart_data.json`). The JSON paging door is the worst of them and is unreliable (see 1). |
| Row has 7 fields | The dataset has **26 columns**: division, a three-level purpose (category, type, description), fund name, alias/DBA, vendor state, check number, payment method, transaction (document) number, invoice number and date. The JSON endpoint shows only 7 of them. |
| `year` may be the state fiscal year | It is not. `fy=2026` holds payments dated 2026-07-01 to 2026-10-28, which is state **FY2027**. See 2. |
| Payment Detail Reports (Excel/CSV) at `doa.alaska.gov/dof/reports/ckbkonline.html` | That page is a **404**. No historical payment files are linked from the Division of Finance any more. See 9. |
| Revenue, staffing, fund balance, corporation reports not located as data | All are open SODA datasets on the same domain. See 8. |

Confirmed as stated: CNAME to Socrata Open Expenditures, response shape, count 85,593 / $2,535,472,148.45, one published year, omitted year returns 0 rows.

## 1. Page size and pull time

- `GET https://checkbook.alaska.gov/api/checkbook_data.json?year=2026&limit=N&page=1`
  - `limit=1000` 1.3 s; `limit=10000` 1.9 s (2.3 MB).
  - `limit=50000` returned **35,593 rows** (13 s), not 50,000. `limit=100000` returned 0 rows with `count: 85593`.
  - Row order is not stable without `sort_field`: `page=1` returned a different first row on different calls, and `page=0` and `page=1` both return rows. `sort_order` / `sort_dir` / `order` are ignored (always descending).
  - Verdict: do not build the snapshot from this endpoint.
- `GET https://checkbook.alaska.gov/api/checkbook_data.csv?year=2026`: whole year, 34.3 MB, **30 s**, 85,593 rows, 26 columns, display headers (first header is `"   FY"` with leading spaces). No row id.
- `GET https://stateofalaska.data.socrata.com/resource/qdjq-crxc.csv?$select=*,:id&$order=:id&$limit=200000`: whole dataset, 40.3 MB, **5.5 s**, 85,593 rows, 85,593 distinct `:id`, sum 2,535,472,148.45. Sends `ETag` and `Last-Modified: Mon, 09 Nov 2026 19:35:29 GMT`. **Best snapshot source.**

## 2. Years, and what `year` means

- `GET /api/all_years.json` returns `["2026"]`. `year=2025`, `year=2027` and no `year` return `count: 0`. `year=All Years` returns the same 85,593 rows.
- SODA `select fy, period, count(*), sum(amount) group by fy, period`:

  | fy | period | rows | net |
  |---|---|---|---|
  | 2026 | 7 | 22,001 | 546,281,645.52 |
  | 2026 | 8 | 24,147 | 679,913,339.76 |
  | 2026 | 9 | 21,099 | 771,121,900.18 |
  | 2026 | 10 | 18,346 | 538,155,262.99 |

- `period` equals the calendar month of `transaction_date` on every row. Dates run 2026-07-01 to 2026-10-28.
- Every transaction number that carries a document year has `27` (83,737 rows, e.g. `AD-01-AD270000073-1`): these are FY2027 documents. No prior-year (FY2026) accrual rows are mixed in.
- So the published "year" is state **FY2027** (July 1, 2026 to June 30, 2027) under the label `2026`. Whether the label is the calendar year of the payment or the fiscal year's starting year cannot be told until January 2027 rows load (label stays `2026` = start year; label becomes `2027` = calendar year). The quasi-corporation datasets on the same domain use both conventions, so no help there.
- **Design consequence:** the snapshot must derive `fiscal_year` from `transaction_date` (month >= 7 gives year + 1) and keep the portal's `fy` / `period` as separate columns. `data_status` must not hard-code `year=2026`; read `all_years.json`.
- Data through June 30, 2026 (state FY2026) is already gone. The dataset's `publicationDate` is 2026-07-07: it is emptied at fiscal-year rollover. All rows share one `:created_at` (2026-11-09T19:35:29Z): each monthly load is a full replace.

## 3. Fields and empty rates (85,593 rows)

SODA field (CSV header): empty rate, distinct values.

| Field | Empty | Distinct | Note |
|---|---|---|---|
| fy (FY) | 0% | 1 | portal label, see 2 |
| period (Period) | 0% | 4 | calendar month |
| transaction_date (Date) | 0% | 83 | JSON `payment_date` |
| dept / department_name | 0% | 18 | JSON `org1`; 1:1 code to name |
| division / division_name | 0% | 144 / 145 | JSON `org2`; 150 distinct pairs, so not 1:1 |
| expense_category | 0% | 22 | JSON `org3`. **Not** the JSON `expense_category` |
| expense_type | 0% | 233 | JSON `expense_category`; equals `expense_name` on every row |
| description | 62.8% | 16,228 | free text |
| fund / fund_name | 0% | 94 | 1:1 |
| vendor_name | 0% | 6,085 | JSON `vendor` |
| alias_dba | 60.4% | 2,130 | sometimes an address line (e.g. `PMB #550`) |
| state | 2.2% | 58 | vendor state, not where money was spent |
| issue_date | 2.2% | 84 | equals transaction_date except on 5 rows (Department of Law, $50 to $498), issued 1 to 11 days earlier (snapshot of 2026-11-30) |
| check_number | 0% | 52,513 | one disbursement, several rows |
| payment_method | 0.01% | 3 | Electronic 65,177; Check 20,408; empty 8 |
| payment_status | 0% | 1 | always `Paid` |
| transaction | 2.2% | 51,513 | document number |
| invoice_number | 5.3% | 65,298 | |
| invoice_date | 7.5% | 563 | ranges 2002 to 2029: unreliable |
| amount | 0% | | |
| expense | 0% | 235 | account code |
| expense_name | 0% | 233 | duplicate of expense_type |
| expense_description | 7.6% | 205 | |

Naming trap: the Open Expenditures app calls the state's "Expense Type" `expense_category` and the state's "Expense Category" `org3`. The MCP should use the state's names.

The 2.2% empty block (state, issue_date, transaction) is exactly the 1,848 "Miscellaneous Benefits" rows.

## 4. Negative amounts

779 negative rows totalling -17,201,240.75 (largest -5,614,862.33); 18 zero rows; largest payment 62,581,788.00. Gross positive 2,552,673,389.20, net 2,535,472,148.45. **Totals are net**, and the portal's `total_amount` is the net figure.

## 5. Row identity and duplicates

- JSON `payment_id` (`row-2nwi_d7ij-fe6e`) is the SODA `:id`; unique across the dataset, and the same in two pulls within this session (same monthly load).
- It will **not** survive a monthly load: every row was created at the same instant on 2026-11-09, so ids are reissued each month. Do not use it as a key across snapshots; replace the whole fiscal year on each build.
- Exact duplicate rows across all 26 columns: **0**.
- `GET /api/payment_details.json?payment_id=...` returns the same row plus `description`; nothing new.

## 6. Endpoints the site calls (from its `application-*.js`)

All under `https://checkbook.alaska.gov/api/`, keyless.

| Endpoint | Tested | Result |
|---|---|---|
| `all_years.json` | yes | `["2026"]` |
| `totals.json?year=2026` | yes | `{"total":2535472148.45,"count":"85593"}`; first call took 12.9 s, cached after |
| `entities_count.json?year=2026` | yes | `{"org1":18,"org2":145,"org3":22,"vendor":6085,"expense_category":233}` |
| `chart_data.json?year=2026&child_entity=org1` | yes | **server-side group-by**: `{records:[{key,label,total}]}` |
| `checkbook_data.json` | yes | filters `vendor`, `org1`, `org2` work (exact match) |
| `checkbook_data.csv` | yes | full export, see 1 |
| `payment_details.json` | yes | see 5 |
| `search.json?q=anchorage&year=2026` | yes | `[]` (parameters not worked out) |
| `average/chart_data.json`, `transaction/chart_data.json`, `line_chart_data.json`, `historic_spending.json`, `vendor_details.json`, `vendor_locations.json`, `compare_vendor.json`, `ledger.csv`, `vendor.csv`, `content.json`, `related_content.json` | no | chart and page plumbing |

Site config (embedded in the home page): `fiscal_year_start: 7`, `org_levels: 3`, `ledger_dataset_id: qdjq-crxc`, `vendor_dataset_id: 46bc-ekd3`, `dataset_domain: stateofalaska.data.socrata.com`.

Since SODA does everything `chart_data.json` does and more, the app endpoints are only needed for `all_years.json`.

## 7. State corporations

Not present as departments. The 18 `department_name` values are the 15 executive departments, Office of the Governor, Legislature and Judiciary. No University of Alaska, Alaska Railroad, AIDEA, AGDC or AEA as a paying entity.

A few appear thinly as **divisions under the Department of Revenue**: Mental Health Trust Authority $10.3M (156 rows), Permanent Fund Dividend Division $0.2M (its operating costs, not dividends), AHFC $48K (1 row), Municipal Bond Bank Authority $79. These are state-treasury payments on their behalf, not the corporations' own spending.

Corporations do appear as **payees**: University Of Alaska (several spellings, about $9.5M together), Alaska Railroad Corporation $4.0M, Alaska Housing Finance Corporation $1.1M, Alaska Gasline Development Corp $0.2M.

## 8. Other reports under AS 37.05.210: all machine-readable

`GET https://api.us.socrata.com/api/catalog/v1?domains=stateofalaska.data.socrata.com&limit=200` lists 64 assets. Open SODA datasets:

| Id | Name | Rows | Updated |
|---|---|---|---|
| `y7di-q72w` | Revenue Data Detail (year, month, fund, dept, revenue type, source type, revenue) | 1,250 | 2026-11-09 |
| `qveb-se6i` | Fund Balance Report (CBR and SBR by category) | 10 | 2026-11-09 |
| `46bc-ekd3` | Vendor Dataset (vendor code, legal name, **street address, phone**) | 96,987 | 2026-11-09 |
| `eqcq-fsvi` | Employee Count (10y), by department: PFT / PPT / NP | 190 | 2025-08-16 |
| `k7w4-d9y9`, `wxc8-v56y` | QC AIDEA expenditures / revenue | 1,532 / | 2025-11-15 |
| `shmc-7nyi`, `sqdr-8zbt` | QC AEA expenditures / revenue | | 2025-12-17 |
| `8hab-zxq2`, `esep-w7kx` | QC AHFC expenditures / revenue | 811 / | 2024-10-09 |
| `9kvf-evu3`, `vqdy-d657` | QC APFC expenditures / revenue | 561 / | 2024-10-09 |
| `esij-6ma5` | QC AMBBA expenditures | | 2024-06-18 |
| `fajb-jfzw`, `ujp8-nm2e`, `rv8r-2ub7`, `5b2m-fqcd`, `ug9j-6vwk`, `ss6v-n8nn`, `byvw-34p3`, `fh5v-fh92` | ten-year General Fund expenditure, payroll, revenue, debt, assets vs. liabilities series | | 2024 to 2025 |

**Revenue Data Detail (`y7di-q72w`), measured 2026-11-30.** Columns `year`, `month` (text, "Jul"), `fund`, `fund_name`, `dept` (number), `department_name`, `revenue_type` (code, or `FUND`), `rev_source_type_name`, `revenue`. 1,250 rows, July to October 2026, net $8,688,310,658.23; 169 funds, 19 departments, 80 revenue types. `year` is 2026 on every row so far, which is both the calendar year and the portal's FY label for these months: the two readings part in January (see `clean_revenue_row`). (`year`, `month`, `fund`, `dept`, `revenue_type`) is unique. `revenue_type` `FUND` / "FUND ONLY" is 551 rows and 64% of the net: revenue booked to a fund with no source named (General Fund $2.52B, Permanent Fund Dividend Fund $617M, Public Education Fund $585M, then the PERS and TRS pension and retiree health trusts). The largest negative rows are those trusts in September 2026 (PERS DB Pension -$160M). Transfers between funds appear as revenue of the receiving fund, so the sum across funds is not the State's revenue. Last-Modified 2026-11-09T19:39:25Z, the same refresh as the payments.

The quasi-corporation files are stale (2024 to 2025) and each has its own column layout. No Alaska Railroad, AGDC or University dataset.

**Privacy note.** Vendor names include individuals (employee travel reimbursements, small payments to named people). The Vendor Dataset adds street addresses and phone numbers for all 96,987 vendors, individuals included. Recommend the MCP does not load the Vendor Dataset, and treats `alias_dba` with care since it sometimes holds an address line.

## 9. Division of Finance Payment Detail Reports

- `https://doa.alaska.gov/dof/reports/ckbkonline.html` returns the department's "page cannot be found" page (read in a browser; `doa.alaska.gov` answers scripted clients with 403).
- `https://doa.alaska.gov/dof/reports/` now says only: "Checkbook Alaska is updated monthly and includes State of Alaska expenditures, revenues, and fund balance reports for the current fiscal year", with a link to checkbook.alaska.gov. `transparency.html` links nothing else for payments.
- So there are no fiscal years, file URLs or columns to map. Earlier years would need a request to the Division of Finance or a web archive. Section 9 of the work order ("earlier fiscal years from the Payment Detail CSVs") has no source today.

## 10. Distinct counts and concentration

Vendors 6,085; departments 18; divisions 145; expense categories 22; expense types 233; funds 94.

Top 20 vendors by net total:

| Net | Share | Rows | Vendor |
|---|---|---|---|
| 445,236,042.33 | 17.56% | 1,848 | **Miscellaneous Benefits** (aggregate) |
| 160,830,415.24 | 6.34% | 118 | Anchorage School District |
| 113,058,259.20 | 4.46% | 196 | Colaska Inc |
| 78,745,001.35 | 3.11% | 49 | Mat-su Borough School District |
| 65,516,063.80 | 2.58% | 221 | Granite Construction Company |
| 62,581,788.00 | 2.47% | 1 | Comprehensive Health Insurance Association |
| 51,568,510.13 | 2.03% | 22 | Brice Incorporated |
| 45,521,020.79 | 1.80% | 36 | North Star Borough School District |
| 42,686,940.82 | 1.68% | 57 | Knik Construction Co Inc |
| 38,649,682.70 | 1.52% | 36 | Lower Kuskokwim School District |
| 34,023,788.51 | 1.34% | 35 | Great Northwest Inc |
| 33,911,985.08 | 1.34% | 34 | Cruz Construction Inc |
| 33,843,019.32 | 1.33% | 42 | Kenai Peninsula School District |
| 29,349,483.99 | 1.16% | 423 | Municipality Of Anchorage |
| 25,420,409.13 | 1.00% | 12 | Colaska Qap Traylor Joint Venture |
| 25,081,692.82 | 0.99% | 268 | Shi International Corp |
| 22,495,920.21 | 0.89% | 41 | Northwest Arctic Borough School District |
| 20,897,478.26 | 0.82% | 8 | Stanley Tyler Huntington |
| 20,162,769.28 | 0.80% | 17 | Hamilton Construction Alaska Company |
| 20,115,140.08 | 0.79% | 25 | Galena City School District |

- "Miscellaneous Benefits" is the only aggregate pseudo-vendor: 1,848 rows, 17.56% of dollars, all with empty state, issue date and transaction. It spans 8 departments: $413.2M of the $445.2M is Department of Administration / Division of Retirement and Benefits; the rest is student aid (Postsecondary Education, $14.7M), Family and Community Services, Public Assistance, Disaster Relief and smaller programs. No other `Misc%` vendor exists.
- Spelling variants are real: `Municipality Of Anchorage` (423 rows, $29.3M) and `Municpality Of Anchorage` (3 rows, $4,688); `Anchorage Community Mental Health Svcs` and `... Services Inc`; `University Of Alaska Anchorage` and `University Of Alaska - Anchorage`.
- Departments: Transportation and Public Facilities 30.8%, Education and Early Development 25.2%, Administration 18.2%, Commerce 7.4%, Health 5.1%; the other 13 share 13.3%.
- Expense categories: Grants 37.9%, Structures and Infrastructure 24.6%, Benefits 17.6%, Non-Interagency Svcs 14.4%.
- No payroll: there is no personal-services category beyond 3 rows ($1,500).

## Test fixtures (as of the 2026-11-09 load)

- Rows 85,593; net 2,535,472,148.45; dates 2026-07-01 to 2026-10-28.
- Department of Transportation and Public Facilities 781,231,307.37; 18 departments sum to the net total.
- `anchorage` substring: more than 40 vendor names, led by Anchorage School District 160,830,415.24 (118 rows).
- Miscellaneous Benefits 445,236,042.33 (1,848 rows).
