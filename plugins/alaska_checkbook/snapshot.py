"""The Checkbook Alaska snapshot: schema, loader and reader helpers.

The server answers from a SQLite file built from the State of Alaska's
"Expense Details Updated" dataset (stateofalaska.data.socrata.com,
qdjq-crxc), the dataset behind checkbook.alaska.gov. The portal
publishes only the current state fiscal year and empties the dataset
each July, so the snapshot is also the archive: a build replaces only
the fiscal years present in the pull and never drops a year because
upstream stopped serving it.

This module is standard library only. ``scripts/build_snapshot.py`` is
the command line around ``pull_rows`` and ``load_rows``; the tests use
``load_rows`` to build their fixture database, so the test database and
the shipped one are made by the same code.

What is deliberately NOT loaded: ``alias_dba`` (sometimes an address
line) and the separate Vendor Dataset (street addresses and phone
numbers, individuals included). Neither is requested from upstream.
"""

import csv
import io
import json
import os
import shutil
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

DATASET_DOMAIN = "stateofalaska.data.socrata.com"
DATASET_ID = "qdjq-crxc"
RESOURCE_URL = f"https://{DATASET_DOMAIN}/resource/{DATASET_ID}"
PORTAL_URL = "https://checkbook.alaska.gov"
SOURCE_SODA = "checkbook_soda"

USER_AGENT = (
    "alaska-checkbook-mcp/1.0 (Code for Anchorage civic data project; "
    "+https://codeforanchorage.org)"
)

# Upstream column -> snapshot column. The order is the pull's $select.
# alias_dba is absent on purpose (see the module docstring).
# expense_name is absent because it repeats expense_type on every row.
UPSTREAM_COLUMNS: List[Tuple[str, str]] = [
    ("fy", "portal_fy"),
    ("period", "portal_period"),
    ("transaction_date", "payment_date"),
    ("dept", "dept_code"),
    ("department_name", "department"),
    ("division", "division_code"),
    ("division_name", "division"),
    ("expense_category", "expense_category"),
    ("expense_type", "expense_type"),
    ("description", "description"),
    ("fund", "fund"),
    ("fund_name", "fund_name"),
    ("vendor_name", "vendor"),
    ("state", "vendor_state"),
    ("issue_date", "issue_date"),
    ("check_number", "check_number"),
    ("payment_method", "payment_method"),
    ("payment_status", "payment_status"),
    ("transaction", "transaction_id"),
    ("invoice_number", "invoice_number"),
    ("invoice_date", "invoice_date"),
    ("amount", "amount"),
    ("expense", "expense_code"),
    ("expense_description", "expense_description"),
    (":id", "row_id"),
]

DATE_COLUMNS = ("payment_date", "issue_date", "invoice_date")
INT_COLUMNS = ("portal_fy", "portal_period")

# Indexes are kept to the three that pay for themselves. Department,
# category and fund have 18 to 233 distinct values: an index on each
# added a third to the file (13 MB per four months of data) and a full
# scan of a fiscal year answers in well under a tenth of a second.
SCHEMA = """
CREATE TABLE IF NOT EXISTS payments (
    fiscal_year INTEGER NOT NULL,
    month INTEGER NOT NULL,
    payment_date TEXT NOT NULL,
    department TEXT,
    division TEXT,
    expense_category TEXT,
    expense_type TEXT,
    description TEXT,
    fund TEXT,
    fund_name TEXT,
    vendor TEXT,
    vendor_state TEXT,
    payment_method TEXT,
    check_number TEXT,
    transaction_id TEXT,
    invoice_number TEXT,
    invoice_date TEXT,
    amount REAL NOT NULL,
    amount_cents INTEGER NOT NULL,
    dept_code TEXT,
    division_code TEXT,
    expense_code TEXT,
    expense_description TEXT,
    issue_date TEXT,
    payment_status TEXT,
    portal_fy INTEGER,
    portal_period INTEGER,
    row_id TEXT,
    source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_payments_fy ON payments (fiscal_year);
CREATE INDEX IF NOT EXISTS ix_payments_vendor ON payments (vendor COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS ix_payments_date ON payments (payment_date);
CREATE TABLE IF NOT EXISTS snapshot_meta (
    fiscal_year INTEGER PRIMARY KEY,
    row_count INTEGER NOT NULL,
    net_cents INTEGER NOT NULL,
    min_date TEXT NOT NULL,
    max_date TEXT NOT NULL,
    portal_labels TEXT,
    pulled_at TEXT NOT NULL,
    upstream_last_modified TEXT,
    source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshot_info (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

PAYMENT_COLUMNS = [
    "fiscal_year",
    "month",
    "payment_date",
    "department",
    "division",
    "expense_category",
    "expense_type",
    "description",
    "fund",
    "fund_name",
    "vendor",
    "vendor_state",
    "payment_method",
    "check_number",
    "transaction_id",
    "invoice_number",
    "invoice_date",
    "amount",
    "amount_cents",
    "dept_code",
    "division_code",
    "expense_code",
    "expense_description",
    "issue_date",
    "payment_status",
    "portal_fy",
    "portal_period",
    "row_id",
    "source",
]


class SnapshotError(RuntimeError):
    """The build cannot produce a snapshot it can vouch for."""


def fiscal_year_of(date_iso: str) -> int:
    """State fiscal year of a date: FY N runs July 1 of N-1 to June 30 of N.

    Derived from the payment date, not taken from the portal's ``fy``
    column, which labelled July-October 2026 payments (FY2027 documents)
    as 2026.
    """
    year, month = int(date_iso[0:4]), int(date_iso[5:7])
    return year + 1 if month >= 7 else year


def to_cents(amount: str) -> int:
    """Exact cents from a decimal string such as '-62.2' or '1713061.25'."""
    text = amount.strip()
    negative = text.startswith("-")
    if negative:
        text = text[1:]
    whole, _, frac = text.partition(".")
    if not (whole or frac) or not (whole + frac).isdigit() or len(frac) > 2:
        raise SnapshotError(f"Amount is not a plain two-decimal number: {amount!r}")
    cents = int(whole or "0") * 100 + int((frac + "00")[:2])
    return -cents if negative else cents


def clean_row(raw: Dict[str, Any], source: str = SOURCE_SODA) -> Dict[str, Any]:
    """One upstream record (upstream column names) as a snapshot row."""
    row: Dict[str, Any] = {}
    for upstream, column in UPSTREAM_COLUMNS:
        value = raw.get(upstream)
        if isinstance(value, str):
            value = value.strip()
        row[column] = value if value not in ("", None) else None
    for column in DATE_COLUMNS:
        if row[column]:
            row[column] = str(row[column])[:10]
    for column in INT_COLUMNS:
        if row[column] is not None:
            row[column] = int(float(row[column]))
    if not row["payment_date"]:
        raise SnapshotError(f"Row {row.get('row_id')!r} has no transaction_date")
    if row["amount"] is None:
        raise SnapshotError(f"Row {row.get('row_id')!r} has no amount")
    cents = to_cents(str(row["amount"]))
    row["amount_cents"] = cents
    row["amount"] = cents / 100
    row["fiscal_year"] = fiscal_year_of(row["payment_date"])
    row["month"] = int(row["payment_date"][5:7])
    row["source"] = source
    return row


# ── Upstream ───────────────────────────────────────────────────────────


def _get(url: str, timeout: float = 120.0, attempts: int = 4) -> Tuple[bytes, Any]:
    """One polite GET: identified, sequential, backing off on 429 and 5xx."""
    last: Optional[Exception] = None
    for attempt in range(attempts):
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read(), response.headers
        except urllib.error.HTTPError as exc:
            exc.close()  # it holds the open response
            if exc.code != 429 and exc.code < 500:
                raise SnapshotError(f"HTTP {exc.code} from {url}") from exc
            last = exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last = exc
        time.sleep(2.0 * (2**attempt))
    raise SnapshotError(f"No answer from {url} after {attempts} tries: {last}")


def http_date_to_iso(value: Optional[str]) -> Optional[str]:
    """'Mon, 09 Nov 2026 19:35:29 GMT' as '2026-11-09T19:35:29Z'."""
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return value
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")


def upstream_totals() -> Dict[str, Any]:
    """Row count, net total in cents and date range of the whole dataset."""
    query = (
        "select count(*) as n, sum(amount) as total, "
        "min(transaction_date) as min_date, max(transaction_date) as max_date"
    )
    url = f"{RESOURCE_URL}.json?" + urllib.parse.urlencode({"$query": query})
    body, headers = _get(url, timeout=60.0)
    record = json.loads(body)[0]
    count = int(record.get("n") or 0)
    return {
        "count": count,
        "total_cents": to_cents(record["total"]) if count else 0,
        "min_date": (record.get("min_date") or "")[:10] or None,
        "max_date": (record.get("max_date") or "")[:10] or None,
        "last_modified": http_date_to_iso(headers.get("Last-Modified")),
        "url": url,
    }


def pull_rows(page_size: int = 50000, pause_s: float = 1.0) -> Iterator[Dict[str, Any]]:
    """Every row of the dataset, in upstream column names, by ``:id``."""
    select = ",".join(name for name, _ in UPSTREAM_COLUMNS)
    offset = 0
    while True:
        params = {
            "$select": select,
            "$order": ":id",
            "$limit": page_size,
            "$offset": offset,
        }
        body, _ = _get(f"{RESOURCE_URL}.csv?" + urllib.parse.urlencode(params))
        page = list(read_csv(body.decode("utf-8-sig")))
        yield from page
        if len(page) < page_size:
            return
        offset += page_size
        time.sleep(pause_s)


def read_csv(text: str) -> Iterator[Dict[str, Any]]:
    """Rows of a saved or fetched CSV export, keyed by upstream column."""
    reader = csv.DictReader(io.StringIO(text, newline=""))
    for record in reader:
        yield {(key or "").strip(): value for key, value in record.items()}


# ── Loading ────────────────────────────────────────────────────────────


def connect_rw(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    return conn


def load_rows(
    conn: sqlite3.Connection,
    raw_rows: Iterable[Dict[str, Any]],
    *,
    pulled_at: Optional[str] = None,
    upstream: Optional[Dict[str, Any]] = None,
    source: str = SOURCE_SODA,
    allow_shrink: bool = False,
) -> Dict[str, Any]:
    """Replace the fiscal years present in ``raw_rows``; keep every other.

    ``upstream`` is the dataset's own count and net total at pull time.
    When given, the load is rolled back unless the rows loaded match it
    exactly in count and to the cent in total. A fiscal year is never
    replaced by a pull holding fewer than half the rows already held for
    it unless ``allow_shrink`` is set: upstream empties the dataset each
    July, and a half-loaded month must not overwrite a full year.
    """
    conn.executescript(SCHEMA)
    conn.isolation_level = None  # explicit BEGIN / COMMIT below
    pulled_at = pulled_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [clean_row(raw, source) for raw in raw_rows]
    if not rows:
        raise SnapshotError(
            "The pull returned no rows. Nothing was changed: upstream is "
            "empty or unreachable, and the snapshot is the only archive."
        )

    ids = [row["row_id"] for row in rows if row["row_id"]]
    if len(set(ids)) != len(ids):
        raise SnapshotError("The pull repeats a row id: pages overlapped.")

    total_cents = sum(row["amount_cents"] for row in rows)
    if upstream is not None:
        if len(rows) != upstream["count"]:
            raise SnapshotError(
                f"Loaded {len(rows):,} rows but upstream reports "
                f"{upstream['count']:,}. Nothing was changed."
            )
        if abs(total_cents - upstream["total_cents"]) > 1:
            raise SnapshotError(
                f"Loaded net total {total_cents / 100:,.2f} but upstream "
                f"reports {upstream['total_cents'] / 100:,.2f}. Nothing was changed."
            )

    by_year: Dict[int, List[Dict[str, Any]]] = {}
    for row in rows:
        by_year.setdefault(row["fiscal_year"], []).append(row)

    try:
        conn.execute("BEGIN")
        for year, year_rows in sorted(by_year.items()):
            held = conn.execute(
                "SELECT COUNT(*) FROM payments WHERE fiscal_year = ? AND source = ?",
                (year, source),
            ).fetchone()[0]
            if held and len(year_rows) * 2 < held and not allow_shrink:
                raise SnapshotError(
                    f"FY{year}: the pull has {len(year_rows):,} rows but the "
                    f"snapshot already holds {held:,}. Refusing to replace a "
                    f"year with less than half of itself; pass --allow-shrink "
                    f"if upstream really removed them."
                )
            conn.execute(
                "DELETE FROM payments WHERE fiscal_year = ? AND source = ?",
                (year, source),
            )
            placeholders = ",".join("?" for _ in PAYMENT_COLUMNS)
            conn.executemany(
                f"INSERT INTO payments ({','.join(PAYMENT_COLUMNS)}) "
                f"VALUES ({placeholders})",
                [[row[c] for c in PAYMENT_COLUMNS] for row in year_rows],
            )
            labels = sorted({r["portal_fy"] for r in year_rows if r["portal_fy"]})
            conn.execute(
                "INSERT OR REPLACE INTO snapshot_meta VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    year,
                    len(year_rows),
                    sum(r["amount_cents"] for r in year_rows),
                    min(r["payment_date"] for r in year_rows),
                    max(r["payment_date"] for r in year_rows),
                    ",".join(str(label) for label in labels),
                    pulled_at,
                    (upstream or {}).get("last_modified"),
                    source,
                ),
            )
        info = {
            "pulled_at": pulled_at,
            "upstream_count": len(rows),
            "upstream_total_cents": total_cents,
            "upstream_min_date": min(r["payment_date"] for r in rows),
            "upstream_max_date": max(r["payment_date"] for r in rows),
            "upstream_last_modified": (upstream or {}).get("last_modified"),
            "upstream_fiscal_years": ",".join(str(y) for y in sorted(by_year)),
            "dataset": f"{DATASET_DOMAIN}/d/{DATASET_ID}",
        }
        for key, value in info.items():
            conn.execute(
                "INSERT OR REPLACE INTO snapshot_info VALUES (?, ?)",
                (key, None if value is None else str(value)),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    verify(conn)
    return {
        "rows": len(rows),
        "net_cents": total_cents,
        "fiscal_years": sorted(by_year),
        "pulled_at": pulled_at,
    }


def verify(conn: sqlite3.Connection) -> None:
    """The per-year meta must describe the rows actually in the table."""
    actual = {
        year: (count, cents)
        for year, count, cents in conn.execute(
            "SELECT fiscal_year, COUNT(*), SUM(amount_cents) FROM payments "
            "GROUP BY fiscal_year"
        )
    }
    recorded = {
        year: (count, cents)
        for year, count, cents in conn.execute(
            "SELECT fiscal_year, row_count, net_cents FROM snapshot_meta"
        )
    }
    if actual != recorded:
        raise SnapshotError(
            f"snapshot_meta does not match the payments table: "
            f"meta={recorded} table={actual}"
        )


def build(
    db_path: Path,
    raw_rows: Iterable[Dict[str, Any]],
    *,
    upstream: Optional[Dict[str, Any]] = None,
    pulled_at: Optional[str] = None,
    allow_shrink: bool = False,
) -> Dict[str, Any]:
    """Load into a copy of ``db_path`` and swap it in only on success."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    work = db_path.with_suffix(".building")
    if work.exists():
        work.unlink()
    if db_path.exists():
        shutil.copyfile(db_path, work)
    conn = connect_rw(work)
    try:
        result = load_rows(
            conn,
            raw_rows,
            upstream=upstream,
            pulled_at=pulled_at,
            allow_shrink=allow_shrink,
        )
        conn.execute("ANALYZE")
        conn.execute("VACUUM")
        conn.commit()
    except Exception:
        conn.close()
        work.unlink(missing_ok=True)
        raise
    conn.close()
    os.replace(work, db_path)
    return result


# ── Reading ────────────────────────────────────────────────────────────


def connect_ro(path: Path) -> sqlite3.Connection:
    """Open the snapshot read-only. The file is never written at query
    time, and ``immutable`` lets SQLite skip locking on Lambda's
    read-only package directory."""
    uri = f"file:{urllib.parse.quote(path.as_posix())}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def read_meta(conn: sqlite3.Connection) -> Dict[str, Any]:
    years = [
        dict(row)
        for row in conn.execute("SELECT * FROM snapshot_meta ORDER BY fiscal_year")
    ]
    info = {key: value for key, value in conn.execute("SELECT * FROM snapshot_info")}
    return {"years": years, "info": info}
