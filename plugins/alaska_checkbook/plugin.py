"""Checkbook Alaska plugin implementation for OpenContext.

Read-only tools over the State of Alaska Division of Finance payment
checkbook (checkbook.alaska.gov). Unlike its municipal sibling, which
proxies an ArcGIS feature service, this server answers from a SQLite
snapshot it builds itself (``scripts/build_snapshot.py``): the portal
publishes only the current fiscal year and empties its dataset every
July, so the snapshot is both the query engine and the archive.

The data traps are the point of the plugin, and each is handled where a
caller cannot miss it:

* A fiscal year the snapshot does not hold answers "not published
  here", never a zero.
* Totals are net of refunds and corrections, and say so.
* "Miscellaneous Benefits" pools confidential payments; it is flagged
  wherever it appears as if it were a payee.
* Vendor spellings are listed separately, never silently merged.
* The newest fiscal year is partial, and every total over it says
  through which date.

One live request is made, by ``data_status`` only, to compare the
snapshot with what the portal serves now.
"""

import asyncio
import difflib
import json
import logging
import math
import re
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from core.interfaces import (
    MCPPlugin,
    PluginType,
    ToolDefinition,
    ToolInputError,
    ToolResult,
)
from plugins.alaska_checkbook import snapshot
from plugins.alaska_checkbook.config_schema import AlaskaCheckbookPluginConfig
from plugins.alaska_checkbook.where_validator import (
    CheckbookWhereValidator,
    FieldListValidator,
    OrderByValidator,
)

logger = logging.getLogger(__name__)

PACKAGE_ROOT = Path(__file__).resolve().parents[2]

# ── Field registry ─────────────────────────────────────────────────────
# name -> description. These are the State's own names for its columns;
# the portal's app calls department ``org1`` and expense type
# ``expense_category``, which is not carried over.
FIELDS: Dict[str, str] = {
    "fiscal_year": (
        "State fiscal year, derived from payment_date: FY N runs July 1 "
        "of N-1 through June 30 of N (integer, e.g. 2027)"
    ),
    "month": "Calendar month of payment_date, 1-12 (7 = July, the first month of a fiscal year)",
    "payment_date": "Payment date, YYYY-MM-DD",
    "department": "Paying department (18 values; includes Legislature and Judiciary)",
    "division": "Division within the department",
    "expense_category": "Top level of payment purpose (22 values, e.g. Grants)",
    "expense_type": "Second level of payment purpose (about 230 values)",
    "description": "Free-text line description; empty on most rows",
    "fund": "Fund code (text, e.g. '1004')",
    "fund_name": "Fund name (e.g. General Fund)",
    "vendor": "Payee name as entered; unnormalized, may be an individual",
    "vendor_state": "Vendor's state (two letters). Where the vendor is, NOT where money was spent",
    "payment_method": "Electronic or Check",
    "check_number": "Check or electronic disbursement number; one disbursement can span several rows",
    "transaction_id": "State accounting document number",
    "invoice_number": "Vendor invoice number as entered",
    "invoice_date": "Invoice date as entered; unreliable (values from 2002 to 2029)",
    "amount": "Payment amount in dollars; negative rows are refunds and corrections",
    "dept_code": "Department number",
    "division_code": "Division code",
    "expense_code": "Expenditure account code",
    "expense_description": "Standard description of the expenditure account",
    "issue_date": (
        "Issue date, YYYY-MM-DD. Almost always the same day as payment_date, "
        "occasionally a few days earlier. Empty on the pooled 'Miscellaneous "
        "Benefits' rows, so a filter on it leaves them out: filter dates with "
        "payment_date"
    ),
    "payment_status": "Always 'Paid' in the data seen so far",
    "portal_fy": "The portal's own FY label. NOT the state fiscal year: it showed 2026 for FY2027 payments. Use fiscal_year",
    "portal_period": "The portal's period label (the calendar month)",
    "row_id": "Portal row id. Reissued on every monthly load; not a stable key",
    "source": "Where the row was loaded from",
}

DEFAULT_ROW_FIELDS = [
    "payment_date",
    "department",
    "division",
    "vendor",
    "amount",
    "expense_category",
    "expense_type",
    "fund_name",
    "description",
]

# Text dimensions a caller filters by name. A value is matched exactly
# (ignoring case) when it is a real value, else as a substring, else it
# is refused with the closest real values.
TEXT_DIMENSIONS = (
    "department",
    "division",
    "expense_category",
    "expense_type",
    "fund_name",
    "payment_method",
)

# group_by / list_field_values name -> SQL expression.
GROUP_EXPRESSIONS: Dict[str, str] = {
    "fiscal_year": "fiscal_year",
    "month": "month",
    "year_month": "substr(payment_date, 1, 7)",
    "department": "department",
    "division": "division",
    "expense_category": "expense_category",
    "expense_type": "expense_type",
    "fund": "fund",
    "fund_name": "fund_name",
    "vendor": "vendor",
    "vendor_state": "vendor_state",
    "payment_method": "payment_method",
}

STAT_TYPES = ("sum", "count", "avg", "min", "max", "median")

# revenue_stats: group_by name -> SQL expression over the revenue table.
REVENUE_GROUP_EXPRESSIONS: Dict[str, str] = {
    "fiscal_year": "fiscal_year",
    "month": "month",
    "year_month": "year_month",
    "department": "department",
    "fund": "fund",
    "fund_name": "fund_name",
    "revenue_source": "revenue_source",
}
REVENUE_TEXT_DIMENSIONS = ("department", "fund_name", "revenue_source")
# Revenue booked to a fund with no revenue source named.
FUND_ONLY_TYPE = "FUND"

# Functions a raw WHERE may call (SQLite reports LIKE and GLOB as
# functions too). Everything else is denied by the authorizer.
ALLOWED_FUNCTIONS = frozenset(
    {
        "like",
        "glob",
        "upper",
        "lower",
        "trim",
        "ltrim",
        "rtrim",
        "length",
        "substr",
        "instr",
        "replace",
        "coalesce",
        "ifnull",
        "nullif",
        "abs",
        "round",
        "strftime",
        "date",
        "count",
        "sum",
    }
)

CAVEAT_NET = "NET_OF_REFUNDS"
CAVEAT_PARTIAL_YEAR = "PARTIAL_YEAR"
CAVEAT_ALL_YEARS = "ALL_YEARS_COMBINED"
CAVEAT_YEAR_NOT_PUBLISHED = "YEAR_NOT_PUBLISHED"
CAVEAT_AGGREGATE_VENDOR = "AGGREGATE_VENDOR"
CAVEAT_SPELLINGS = "VENDOR_SPELLING_VARIANTS"
CAVEAT_TRUNCATED = "TRUNCATED"
CAVEAT_LIMIT_CLAMPED = "LIMIT_CLAMPED"
CAVEAT_NO_ROWS = "NO_ROWS_MATCHED"
CAVEAT_OFFSET_PAST_END = "OFFSET_PAST_END"
CAVEAT_SUBSTRING_MATCH = "SUBSTRING_MATCH"
CAVEAT_NOT_ALL_SPENDING = "NOT_TOTAL_STATE_SPENDING"
CAVEAT_VENDOR_STATE = "VENDOR_STATE_IS_NOT_GEOGRAPHY"
CAVEAT_SNAPSHOT_STALE = "SNAPSHOT_STALE"
CAVEAT_LIVE_CHECK_FAILED = "LIVE_CHECK_UNAVAILABLE"
CAVEAT_REVENUE_BY_FUND = "REVENUE_COUNTED_BY_FUND"
CAVEAT_REVENUE_NO_SOURCE = "REVENUE_SOURCE_NOT_NAMED"
CAVEAT_REVENUE_NOT_LOADED = "REVENUE_NOT_LOADED"

CAVEAT_CODES = [
    CAVEAT_REVENUE_BY_FUND,
    CAVEAT_REVENUE_NO_SOURCE,
    CAVEAT_REVENUE_NOT_LOADED,
    CAVEAT_NET,
    CAVEAT_PARTIAL_YEAR,
    CAVEAT_ALL_YEARS,
    CAVEAT_YEAR_NOT_PUBLISHED,
    CAVEAT_AGGREGATE_VENDOR,
    CAVEAT_SPELLINGS,
    CAVEAT_TRUNCATED,
    CAVEAT_LIMIT_CLAMPED,
    CAVEAT_NO_ROWS,
    CAVEAT_OFFSET_PAST_END,
    CAVEAT_SUBSTRING_MATCH,
    CAVEAT_NOT_ALL_SPENDING,
    CAVEAT_VENDOR_STATE,
    CAVEAT_SNAPSHOT_STALE,
    CAVEAT_LIVE_CHECK_FAILED,
]

AGGREGATE_MARK = "[AGGREGATE, not a payee]"
BLANK = "(blank)"
MONTH_NAMES = (
    "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()  # index = month - 1
)

# The live comparison is cached at module level so a warm Lambda
# container asks the portal at most once per lifetime of the cache,
# however many data_status calls arrive.
# The portal republishes monthly. The check reads each dataset's
# metadata (the portal answers in about 0.2 s, the two in parallel), but
# connecting to the portal from Lambda sometimes stalls for seconds, so
# the cache also keeps that wait off most calls.
LIVE_CHECK_TTL_S = 6 * 3600.0
LIVE_CHECK_FAILURE_TTL_S = 60.0
_LIVE_CHECK: Dict[str, Any] = {}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DEPARTMENT_PREFIX = re.compile(r"^\s*department\s+of\s+(the\s+)?", re.IGNORECASE)


class _YearNotHeld(Exception):
    """The caller asked for a fiscal year the snapshot does not hold."""

    def __init__(self, year: int, dataset: str = "payments") -> None:
        super().__init__(str(year))
        self.year = year
        self.dataset = dataset


class AlaskaCheckbookPlugin(MCPPlugin):
    """Plugin for the State of Alaska payment checkbook."""

    plugin_name = "alaska_checkbook"
    plugin_type = PluginType.OPEN_DATA
    # One fork, one plugin: equals server_version in the config (pinned
    # by a test).
    plugin_version = "1.0.0"

    MAX_ROWS = 200
    MAX_GROUPS = 200
    MAX_VALUES = 500
    MAX_VENDORS = 100
    MAX_OFFSET = 1_000_000_000
    # Hard cap on the text of one response. Rows are dropped from the
    # end, with a TRUNCATED caveat, until the text fits.
    MAX_RESPONSE_CHARS = 80_000

    def __init__(self, config: Dict[str, Any]) -> None:
        super().__init__(config)
        self.plugin_config: Optional[AlaskaCheckbookPluginConfig] = None
        self.conn: Optional[sqlite3.Connection] = None
        self.meta: Dict[str, Any] = {"years": [], "info": {}}
        self._distinct: Dict[str, List[str]] = {}
        self._aggregates: set = set()
        self._deadline: Optional[float] = None

    # ── Lifecycle ─────────────────────────────────────────────────────

    def _snapshot_path(self) -> Path:
        assert self.plugin_config is not None
        path = Path(self.plugin_config.snapshot_path)
        return path if path.is_absolute() else PACKAGE_ROOT / path

    async def initialize(self) -> bool:
        try:
            self.plugin_config = AlaskaCheckbookPluginConfig(**self.config)
        except Exception as e:
            logger.error(f"Failed to validate alaska_checkbook config: {e}")
            return False
        path = self._snapshot_path()
        if not path.is_file():
            # Fatal: without the snapshot every tool would be wrong, and a
            # deploy that forgot to package it should fail its smoke test.
            logger.error(
                f"Snapshot not found at {path}. Build it with "
                f"`python scripts/build_snapshot.py`."
            )
            return False
        try:
            self.conn = snapshot.connect_ro(path)
            self.meta = snapshot.read_meta(self.conn)
            self.conn.set_progress_handler(self._check_deadline, 20000)
        except sqlite3.Error as e:
            logger.error(f"Snapshot at {path} is unreadable: {e}")
            await self.shutdown()
            return False
        if not self.meta["years"]:
            logger.error(f"Snapshot at {path} holds no fiscal years.")
            await self.shutdown()
            return False
        self._aggregates = {
            name.strip().lower() for name in self.plugin_config.aggregate_vendors
        }
        self._initialized = True
        logger.info(
            f"Checkbook Alaska plugin initialized: fiscal years "
            f"{self._held_years()}, pulled {self.meta['info'].get('pulled_at')}"
        )
        return True

    async def shutdown(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None
        self._initialized = False

    async def health_check(self) -> bool:
        try:
            return self._q("SELECT 1 FROM payments LIMIT 1") != []
        except Exception as e:
            logger.error(f"Health check failed: {e}")
            return False

    # ── SQLite ────────────────────────────────────────────────────────

    def _check_deadline(self) -> int:
        """Progress handler: a non-zero return aborts the running query."""
        return int(self._deadline is not None and time.monotonic() > self._deadline)

    def _q(self, sql: str, params: Tuple = ()) -> List[sqlite3.Row]:
        assert self.conn is not None
        try:
            return self.conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as e:
            if "interrupted" in str(e):
                raise ToolInputError(
                    "The query ran past this server's time budget and was "
                    "stopped. Narrow the filters."
                ) from e
            raise

    def _run_guarded(self, sql: str, params: Tuple = ()) -> List[sqlite3.Row]:
        """Run a query that embeds caller-written SQL.

        The authorizer is the enforcement: whatever the WHERE clause
        says, the statement may only read columns of ``payments`` and
        call the listed functions. Anything else fails to compile.
        """
        assert self.conn is not None
        readable = set(FIELDS) | {"amount_cents", "rowid", "ROWID"}

        def authorize(action: int, arg1: Any, arg2: Any, *_: Any) -> int:
            if action == sqlite3.SQLITE_SELECT:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ:
                ok = arg1 == "payments" and arg2 in readable
                return sqlite3.SQLITE_OK if ok else sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_FUNCTION:
                ok = str(arg2).lower() in ALLOWED_FUNCTIONS
                return sqlite3.SQLITE_OK if ok else sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_DENY

        self.conn.set_authorizer(authorize)
        try:
            return self._q(sql, params)
        except sqlite3.Error as e:
            raise ToolInputError(
                f"The WHERE clause was refused by the database: {e}. Only a "
                f"filter over the payments fields is allowed, using "
                f"comparison operators, AND/OR/NOT, IN, BETWEEN, LIKE, IS "
                f"NULL and the functions "
                f"{', '.join(sorted(ALLOWED_FUNCTIONS - {'count', 'sum'}))}."
            ) from e
        finally:
            self.conn.set_authorizer(None)

    def _distinct_values(self, field: str, table: str = "payments") -> List[str]:
        key = field if table == "payments" else f"{table}.{field}"
        if key not in self._distinct:
            rows = self._q(
                f"SELECT DISTINCT {field} FROM {table} WHERE {field} IS NOT NULL"
            )
            self._distinct[key] = sorted(str(r[0]) for r in rows)
        return self._distinct[key]

    # ── Snapshot facts ────────────────────────────────────────────────

    def _held_years(self) -> List[int]:
        return [y["fiscal_year"] for y in self.meta["years"]]

    def _year_meta(self, year: int) -> Dict[str, Any]:
        return next(y for y in self.meta["years"] if y["fiscal_year"] == year)

    def _pulled_date(self) -> str:
        return (self.meta["info"].get("pulled_at") or "unknown")[:10]

    @staticmethod
    def _year_span(year: int) -> str:
        return f"July 1, {year - 1} to June 30, {year}"

    @staticmethod
    def _last_payment_day(year: int) -> str:
        """The last weekday of fiscal year `year`: June 30, or the Friday before.

        The state pays on weekdays, so in a year whose June 30 falls on a
        weekend (2029, 2030) a complete year's last payment is June 29 or 28.
        """
        day = date(year, 6, 30)
        while day.weekday() >= 5:
            day -= timedelta(days=1)
        return day.isoformat()

    def _is_partial(self, year: int) -> bool:
        return self._year_meta(year)["max_date"] < self._last_payment_day(year)

    def _years_summary(self) -> str:
        parts = []
        for y in self.meta["years"]:
            partial = (
                f" (partial: through {y['max_date']})"
                if self._is_partial(y["fiscal_year"])
                else ""
            )
            parts.append(f"FY{y['fiscal_year']}{partial}")
        return ", ".join(parts)

    # Revenue arrives as monthly totals, so a year is complete once June
    # is in, whatever day of the week June 30 falls on.

    def _revenue_years(self) -> List[int]:
        return [y["fiscal_year"] for y in self.meta.get("revenue_years", [])]

    def _revenue_year_meta(self, year: int) -> Dict[str, Any]:
        return next(y for y in self.meta["revenue_years"] if y["fiscal_year"] == year)

    def _revenue_is_partial(self, year: int) -> bool:
        return self._revenue_year_meta(year)["last_month"] < f"{year}-06"

    @staticmethod
    def _month_label(year_month: str) -> str:
        """'2026-10' as 'Oct 2026'."""
        return f"{MONTH_NAMES[int(year_month[5:7]) - 1]} {year_month[:4]}"

    def _revenue_summary(self) -> str:
        parts = []
        for y in self.meta.get("revenue_years", []):
            partial = (
                f" (partial: {self._month_label(y['first_month'])} through "
                f"{self._month_label(y['last_month'])})"
                if self._revenue_is_partial(y["fiscal_year"])
                else ""
            )
            parts.append(f"FY{y['fiscal_year']}{partial}")
        return ", ".join(parts) or "no revenue"

    def _snapshot_block(self) -> Dict[str, Any]:
        return {
            "pulled_at": self.meta["info"].get("pulled_at"),
            "upstream_last_modified": self.meta["info"].get("upstream_last_modified"),
            "revenue_fiscal_years": [
                {
                    "fiscal_year": y["fiscal_year"],
                    "rows": y["row_count"],
                    "net_total": y["net_cents"] / 100,
                    "first_month": y["first_month"],
                    "last_month": y["last_month"],
                    "partial": self._revenue_is_partial(y["fiscal_year"]),
                }
                for y in self.meta.get("revenue_years", [])
            ],
            "fiscal_years": [
                {
                    "fiscal_year": y["fiscal_year"],
                    "rows": y["row_count"],
                    "net_total": y["net_cents"] / 100,
                    "first_payment_date": y["min_date"],
                    "last_payment_date": y["max_date"],
                    "partial": self._is_partial(y["fiscal_year"]),
                }
                for y in self.meta["years"]
            ],
        }

    # ── Caveats ───────────────────────────────────────────────────────

    @staticmethod
    def _caveat(code: str, message: str, **extra: Any) -> Dict[str, Any]:
        """One qualification, in the single form both halves render from."""
        caveat: Dict[str, Any] = {"code": code, "message": message}
        caveat.update({k: v for k, v in extra.items() if v is not None})
        return caveat

    def _net_caveat(self) -> Dict[str, Any]:
        return self._caveat(
            CAVEAT_NET,
            "Dollar figures are NET: negative rows (refunds, corrections) "
            "are included and reduce the total.",
        )

    def _scope_caveats(self, year: Optional[int]) -> List[Dict[str, Any]]:
        """What the fiscal-year scope of a figure does to its meaning."""
        caveats = []
        years = [year] if year is not None else self._held_years()
        if year is None and len(years) > 1:
            caveats.append(
                self._caveat(
                    CAVEAT_ALL_YEARS,
                    f"No fiscal_year filter: figures combine every year "
                    f"held ({self._years_summary()}).",
                )
            )
        for y in years:
            if self._is_partial(y):
                meta = self._year_meta(y)
                caveats.append(
                    self._caveat(
                        CAVEAT_PARTIAL_YEAR,
                        f"FY{y} is PARTIAL: payments from {meta['min_date']} "
                        f"through {meta['max_date']} only (the fiscal year "
                        f"runs {self._year_span(y)}). Do not present it as a "
                        f"full-year total or compare it with a full year.",
                        fiscal_year=y,
                        through=meta["max_date"],
                    )
                )
        return caveats

    def _aggregate_caveat(self, names: List[str]) -> Dict[str, Any]:
        return self._caveat(
            CAVEAT_AGGREGATE_VENDOR,
            f"{', '.join(repr(n) for n in names)} is not a company or a "
            f"person: the State pools confidential payments to individuals "
            f"(mostly retiree health benefits; also public assistance and "
            f"similar) under that name. Never present it as a payee; say "
            f"what it is.",
            vendors=names,
        )

    def _is_aggregate(self, vendor: Any) -> bool:
        return isinstance(vendor, str) and vendor.strip().lower() in self._aggregates

    # ── Argument parsing ──────────────────────────────────────────────

    @staticmethod
    def _int_arg(args: Dict[str, Any], name: str, default: Any = None) -> int:
        raw = args.get(name, default)
        if raw is None:
            raw = default
        if isinstance(raw, bool):
            raise ToolInputError(f"{name} must be an integer (got {raw!r})")
        try:
            return int(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ToolInputError(f"{name} must be an integer (got {raw!r})") from exc

    @staticmethod
    def _bool_arg(args: Dict[str, Any], name: str, default: bool = False) -> bool:
        raw = args.get(name)
        if raw is None:
            return default
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str) and raw.strip().lower() in ("true", "false"):
            return raw.strip().lower() == "true"
        raise ToolInputError(f"{name} must be true or false (got {raw!r})")

    @staticmethod
    def _float_arg(args: Dict[str, Any], name: str) -> Optional[float]:
        raw = args.get(name)
        if raw is None or raw == "":
            return None
        if isinstance(raw, bool):
            raise ToolInputError(f"{name} must be a number (got {raw!r})")
        try:
            number = float(str(raw).replace(",", "").replace("$", ""))
        except (TypeError, ValueError) as exc:
            raise ToolInputError(f"{name} must be a number (got {raw!r})") from exc
        # NaN binds as NULL and matches nothing, which would read as "no
        # rows matched" rather than as the caller's mistake.
        if not math.isfinite(number):
            raise ToolInputError(f"{name} must be a finite number (got {raw!r})")
        return number

    def _clamp_limit(
        self, args: Dict[str, Any], default: int, maximum: int
    ) -> Tuple[int, int]:
        requested = self._int_arg(args, "limit", default)
        return max(1, min(requested, maximum)), requested

    def _clamp_caveat(
        self, limit: int, requested: int, maximum: int
    ) -> Optional[Dict[str, Any]]:
        if requested == limit:
            return None
        return self._caveat(
            CAVEAT_LIMIT_CLAMPED,
            f"LIMIT CLAMPED: requested {requested}, used {limit} "
            f"(allowed 1 to {maximum}).",
            requested=requested,
            used=limit,
        )

    def _parse_year(self, raw: Any, dataset: str = "payments") -> Optional[int]:
        """A fiscal year argument, or None when not given.

        Raises _YearNotHeld for a well-formed year the snapshot lacks:
        that is an answer ("not published here"), not a bad argument.
        """
        held = self._held_years() if dataset == "payments" else self._revenue_years()
        if raw is None or raw == "":
            return None
        text = str(raw).strip().upper().removeprefix("FY").strip()
        if isinstance(raw, bool) or not text.isdigit():
            raise ToolInputError(
                f"fiscal_year must be a year such as 2027 (got {raw!r}). Held: {held}."
            )
        year = int(text)
        if year < 100:
            year += 2000
        if not 1990 <= year <= 2100:
            raise ToolInputError(f"fiscal_year {raw!r} is not a plausible year.")
        if year not in held:
            raise _YearNotHeld(year, dataset)
        return year

    @staticmethod
    def _like(value: str) -> str:
        """A LIKE pattern matching ``value`` as a literal substring."""
        escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    def _suggest(self, value: str, field: str, table: str = "payments") -> str:
        values = self._distinct_values(field, table)
        lowered = {v.lower(): v for v in values}
        close = difflib.get_close_matches(value.lower(), list(lowered), n=3, cutoff=0.5)
        if close:
            return "Did you mean " + " or ".join(repr(lowered[c]) for c in close) + "?"
        if len(values) <= 25:
            return "Values: " + "; ".join(values) + "."
        if table == "revenue":
            return (
                f"Call revenue_stats(group_by=['{field}']) for the "
                f"{len(values)} real values."
            )
        return f"Call list_field_values(field='{field}') for the {len(values)} real values."

    def _match_dimension(
        self,
        field: str,
        raw: Any,
        table: str,
        clauses: List[str],
        params: List[Any],
        applied: Dict[str, Any],
        caveats: List[Dict[str, Any]],
    ) -> None:
        """Filter one text field: an exact value (case ignored), else every
        value containing it (said in a caveat when several), else refused
        with the closest real values."""
        value = str(raw).strip()
        values = self._distinct_values(field, table)
        exact = [v for v in values if v.lower() == value.lower()]
        if exact:
            clauses.append(f"{field} = ?")
            params.append(exact[0])
            applied[field] = exact[0]
            return
        partial = [v for v in values if value.lower() in v.lower()]
        if not partial:
            raise ToolInputError(
                f"No {field} matches {value!r}. {self._suggest(value, field, table)}"
            )
        clauses.append(f"{field} IN ({','.join('?' for _ in partial)})")
        params.extend(partial)
        applied[field] = partial if len(partial) > 1 else partial[0]
        if len(partial) > 1:
            shown = "; ".join(partial[:8]) + ("; ..." if len(partial) > 8 else "")
            caveats.append(
                self._caveat(
                    CAVEAT_SUBSTRING_MATCH,
                    f"{field}={value!r} is not an exact value; it matched "
                    f"{len(partial)} values as a substring ({shown}). "
                    f"Figures cover all of them.",
                    field=field,
                    matched=partial,
                )
            )

    def _month_arg(self, args: Dict[str, Any]) -> Optional[int]:
        if args.get("month") in (None, ""):
            return None
        month = self._int_arg(args, "month")
        if not 1 <= month <= 12:
            raise ToolInputError(
                f"month must be a calendar month 1-12 (got {month}); 7 is "
                f"July, the first month of a fiscal year."
            )
        return month

    def _filters(
        self, args: Dict[str, Any], *, allow: Tuple[str, ...]
    ) -> Tuple[str, List[Any], Dict[str, Any], List[Dict[str, Any]], Optional[int]]:
        """WHERE clause, parameters, applied filters, caveats and the year.

        Only the names in ``allow`` are read, so the echoed filters are
        always the ones that were applied.
        """
        clauses: List[str] = []
        params: List[Any] = []
        applied: Dict[str, Any] = {}
        caveats: List[Dict[str, Any]] = []

        year = (
            self._parse_year(args.get("fiscal_year"))
            if "fiscal_year" in allow
            else None
        )
        if year is not None:
            clauses.append("fiscal_year = ?")
            params.append(year)
            applied["fiscal_year"] = year

        month = self._month_arg(args) if "month" in allow else None
        if month is not None:
            clauses.append("month = ?")
            params.append(month)
            applied["month"] = month

        for name, op in (("date_from", ">="), ("date_to", "<=")):
            if name in allow and args.get(name) not in (None, ""):
                value = str(args[name]).strip()
                if not _DATE_RE.match(value):
                    raise ToolInputError(f"{name} must be YYYY-MM-DD (got {value!r})")
                clauses.append(f"payment_date {op} ?")
                params.append(value)
                applied[name] = value

        for field in TEXT_DIMENSIONS:
            if field in allow and args.get(field) not in (None, ""):
                self._match_dimension(
                    field, args[field], "payments", clauses, params, applied, caveats
                )

        if "fund" in allow and args.get("fund") not in (None, ""):
            value = str(args["fund"]).strip()
            if value not in self._distinct_values("fund"):
                raise ToolInputError(
                    f"No fund code {value!r}. Fund codes are numbers such as "
                    f"'1004' (General Fund); filter by name with fund_name, or "
                    f"call list_field_values(field='fund')."
                )
            clauses.append("fund = ?")
            params.append(value)
            applied["fund"] = value

        if "vendor" in allow and args.get("vendor") not in (None, ""):
            value = str(args["vendor"]).strip()
            found = self._q(
                "SELECT DISTINCT vendor FROM payments WHERE vendor = ? COLLATE NOCASE",
                (value,),
            )
            if not found:
                raise ToolInputError(
                    f"No vendor is spelled exactly {value!r}. "
                    f"{self._suggest(value, 'vendor')} vendor is an exact "
                    f"match; use vendor_contains for a substring, or "
                    f"search_by_vendor to see every spelling."
                )
            clauses.append("vendor = ? COLLATE NOCASE")
            params.append(value)
            applied["vendor"] = found[0][0]

        if "vendor_contains" in allow and args.get("vendor_contains") not in (None, ""):
            value = str(args["vendor_contains"]).strip()
            clauses.append("vendor LIKE ? ESCAPE '\\'")
            params.append(self._like(value))
            applied["vendor_contains"] = value

        if "vendor_state" in allow and args.get("vendor_state") not in (None, ""):
            value = str(args["vendor_state"]).strip().upper()
            if value not in self._distinct_values("vendor_state"):
                raise ToolInputError(
                    f"No vendor_state {value!r}. Use a two-letter code such as 'AK'."
                )
            clauses.append("vendor_state = ?")
            params.append(value)
            applied["vendor_state"] = value
            caveats.append(
                self._caveat(
                    CAVEAT_VENDOR_STATE,
                    "vendor_state is the vendor's address state, not where "
                    "the money was spent or the work was done.",
                )
            )

        for name, op in (("min_amount", ">="), ("max_amount", "<=")):
            if name in allow:
                number = self._float_arg(args, name)
                if number is not None:
                    clauses.append(f"amount {op} ?")
                    params.append(number)
                    applied[name] = number

        where = " AND ".join(clauses) if clauses else "1=1"
        return where, params, applied, caveats, year

    # ── Rendering ─────────────────────────────────────────────────────

    @staticmethod
    def _money(cents_or_none: Any, *, cents: bool = True) -> str:
        if cents_or_none is None:
            return "--"
        value = cents_or_none / 100 if cents else float(cents_or_none)
        return f"-${abs(value):,.2f}" if value < 0 else f"${value:,.2f}"

    @staticmethod
    def _cell(value: Any) -> str:
        if value is None:
            return "--"
        return str(value).replace("|", "\\|").replace("\n", " ")

    def _table(self, columns: List[str], rows: List[List[Any]]) -> List[str]:
        """Compact pipe-delimited table: one header line, one line per row."""
        lines = [" | ".join(columns)]
        lines.extend(" | ".join(self._cell(v) for v in row) for row in rows)
        return lines

    def _footer(
        self,
        applied: Dict[str, Any],
        extra: Optional[List[str]] = None,
        dataset: str = "payments",
    ) -> str:
        info = self.meta["info"]
        shown = ", ".join(f"{k}={v!r}" for k, v in applied.items()) or "none"
        if dataset == "revenue":
            dataset_id = snapshot.REVENUE_DATASET_ID
            pulled = (info.get("revenue_pulled_at") or "unknown")[:10]
            modified = info.get("revenue_upstream_last_modified")
            holds = f"revenue for {self._revenue_summary()}"
        else:
            dataset_id = snapshot.DATASET_ID
            pulled = self._pulled_date()
            modified = info.get("upstream_last_modified")
            holds = self._years_summary()
        lines = [
            "---",
            "Source: Checkbook Alaska (checkbook.alaska.gov), State of Alaska "
            f"Division of Finance; dataset {snapshot.DATASET_DOMAIN}/d/{dataset_id}. Unaudited.",
            f"Snapshot: pulled {pulled}; portal data last modified "
            f"{modified or 'unknown'}; holds {holds}.",
            f"Filters applied: {shown}",
        ]
        if extra:
            lines.extend(extra)
        retrieved = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines.append(f"Retrieved: {retrieved}")
        return "\n".join(lines)

    def _compose(
        self,
        head: List[str],
        body: List[str],
        caveats: List[Dict[str, Any]],
        applied: Dict[str, Any],
        footer_extra: Optional[List[str]] = None,
        dataset: str = "payments",
    ) -> str:
        lines = list(head)
        if caveats:
            lines.append("")
            lines.extend(f"NOTE: {c['message']}" for c in caveats)
        if body:
            lines.append("")
            lines.extend(body)
        lines.append("")
        lines.append(self._footer(applied, footer_extra, dataset))
        return "\n".join(lines)

    def _fit(
        self,
        build: Any,
        count: int,
        caveats: List[Dict[str, Any]],
        total: int,
        measure: Any = None,
    ) -> Tuple[str, int]:
        """Render ``count`` rows, dropping from the end until the response
        fits. ``build(n, caveats)`` returns the text; ``measure(n,
        caveats)``, when given, returns the size of the structured half as
        serialized JSON. EACH half must fit MAX_RESPONSE_CHARS: the
        structured half repeats every row and is the larger of the two."""

        def size(text: str, n: int, cavs: List[Dict[str, Any]]) -> int:
            return max(len(text), measure(n, cavs) if measure else 0)

        shown = count
        text = build(shown, caveats)
        current = size(text, shown, caveats)
        extra = caveats
        while current > self.MAX_RESPONSE_CHARS and shown > 1:
            shown = max(1, int(shown * self.MAX_RESPONSE_CHARS / current * 0.9))
            extra = caveats + [
                self._caveat(
                    CAVEAT_TRUNCATED,
                    f"TRUNCATED to {shown:,} of {total:,} to fit the response "
                    f"size cap. Request fewer fields or narrow the filters.",
                    shown=shown,
                    total=total,
                )
            ]
            text = build(shown, extra)
            current = size(text, shown, extra)
        # The text was rendered with the TRUNCATED note whenever rows were
        # dropped, even if one row still does not fit; the structured
        # caveats must say the same.
        caveats[:] = extra
        return text, shown

    def _structured(
        self,
        applied: Dict[str, Any],
        caveats: List[Dict[str, Any]],
        **payload: Any,
    ) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "status": "ok",
            "filters": applied,
            "caveats": caveats,
            "snapshot": self._snapshot_block(),
        }
        out.update(payload)
        return out

    def _year_not_held(
        self, year: int, dataset: str = "payments"
    ) -> Tuple[str, Dict[str, Any]]:
        if dataset == "revenue":
            message = (
                f"FY{year} REVENUE IS NOT PUBLISHED HERE. This is not zero "
                f"revenue: this server holds revenue for "
                f"{self._revenue_summary()} and has none at all for FY{year} "
                f"({self._year_span(year)}). Checkbook Alaska publishes only "
                f"the current fiscal year; this server keeps revenue only "
                f"from when it began collecting it. Do not report $0 for "
                f"FY{year}."
            )
        else:
            message = (
                f"FY{year} IS NOT PUBLISHED HERE. This is not zero spending: "
                f"this server holds {self._years_summary()} and has no data at "
                f"all for FY{year} ({self._year_span(year)}). Checkbook Alaska "
                f"publishes only the current fiscal year and removes the "
                f"previous one each July; this server keeps a year only from "
                f"when it began collecting. Do not report $0 or 'no payments' "
                f"for FY{year}."
            )
        caveat = self._caveat(CAVEAT_YEAR_NOT_PUBLISHED, message, fiscal_year=year)
        text = message + "\n\n" + self._footer({"fiscal_year": year}, dataset=dataset)
        structured = {
            "status": "year_not_published",
            "filters": {"fiscal_year": year},
            "caveats": [caveat],
            "snapshot": self._snapshot_block(),
        }
        return text, structured

    def _no_rows_caveat(self, applied: Dict[str, Any]) -> Dict[str, Any]:
        return self._caveat(
            CAVEAT_NO_ROWS,
            "NO ROWS MATCHED these filters in the data held "
            f"({self._years_summary()}). That means no matching payment in "
            "this checkbook for the period held, not that none was ever "
            "made: payroll, Permanent Fund Dividends and some payment "
            "systems are not in this data.",
        )

    # ── Tools ─────────────────────────────────────────────────────────

    async def _fetch_portal_state(self) -> Dict[str, Any]:
        """The live requests: each dataset's metadata, fetched together.

        The portal answers each in about 0.2 s; the whole check took 1.3 to
        2.5 s in Lambda, and once ran past 5 s while connecting. Counting
        and summing the rows, which this replaced, took 3.5 to 7.5 s."""
        assert self.plugin_config is not None
        async with httpx.AsyncClient(
            timeout=self.plugin_config.live_check_timeout,
            headers={"User-Agent": snapshot.USER_AGENT},
        ) as client:

            async def metadata(dataset_id: str, date_field: Optional[str]) -> Any:
                resp = await client.get(snapshot.views_url(dataset_id))
                resp.raise_for_status()
                return snapshot.parse_metadata(resp.json(), date_field)

            payments, revenue = await asyncio.gather(
                metadata(snapshot.DATASET_ID, "transaction_date"),
                metadata(snapshot.REVENUE_DATASET_ID, None),
            )
        return {"payments": payments, "revenue": revenue}

    @staticmethod
    def _is_behind(
        portal: Dict[str, Any],
        recorded: Optional[str],
        pulled_at: Optional[str],
        held_rows: int,
    ) -> bool:
        """Whether the portal holds rows this snapshot does not.

        The portal's rowsUpdatedAt is compared with the value recorded at
        build time. A snapshot built before that was recorded falls back
        to "reloaded after this snapshot was pulled". A different row
        count is behind either way."""
        if portal["rows"] is not None and portal["rows"] != held_rows:
            return True
        updated = portal["rows_updated_at"]
        if not updated:
            return False
        if recorded:
            return updated != recorded
        return bool(pulled_at) and updated > str(pulled_at)

    async def _live_check(self) -> Dict[str, Any]:
        now = time.monotonic()
        if _LIVE_CHECK and now - _LIVE_CHECK["at"] < _LIVE_CHECK["ttl"]:
            return _LIVE_CHECK["result"]
        try:
            result: Dict[str, Any] = {"ok": True, **await self._fetch_portal_state()}
        except Exception as e:
            # httpx timeouts carry no message, so name the type and the wait.
            logger.warning(
                "Live check against the portal failed after %.1fs: %s %s",
                time.monotonic() - now,
                type(e).__name__,
                e,
            )
            # A failure is remembered briefly too: an unreachable portal
            # otherwise costs every data_status call the full
            # live_check_timeout of billed Lambda time.
            failed = {"ok": False, "error": type(e).__name__}
            _LIVE_CHECK.update(at=now, ttl=LIVE_CHECK_FAILURE_TTL_S, result=failed)
            return failed
        result["checked_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _LIVE_CHECK.update(at=now, ttl=LIVE_CHECK_TTL_S, result=result)
        return result

    async def _data_status(self, args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        info = self.meta["info"]
        caveats: List[Dict[str, Any]] = [
            self._caveat(
                CAVEAT_NOT_ALL_SPENDING,
                "These totals are NOT total state spending. Not in this data: "
                "state payroll, Permanent Fund Dividend payments, certain "
                "payment systems, and the spending of state corporations "
                "(University of Alaska, Alaska Railroad, AIDEA, AHFC, AGDC, "
                "Permanent Fund Corporation), which appear only as payees.",
            ),
            self._net_caveat(),
        ]
        caveats.extend(self._scope_caveats(None))

        live = await self._live_check()
        live_block: Dict[str, Any] = {"checked": live["ok"]}
        if live["ok"]:
            pay, rev = live["payments"], live["revenue"]
            held_rows = int(info.get("upstream_count") or 0)
            held_revenue = int(info.get("revenue_upstream_count") or 0)
            pay_behind = self._is_behind(
                pay,
                info.get("upstream_rows_updated_at"),
                info.get("pulled_at"),
                held_rows,
            )
            rev_behind = bool(self.meta.get("revenue_years")) and self._is_behind(
                rev,
                info.get("revenue_rows_updated_at"),
                info.get("revenue_pulled_at"),
                held_revenue,
            )
            new_year = None
            if pay["max_date"]:
                upstream_fy = snapshot.fiscal_year_of(pay["max_date"])
                if upstream_fy not in self._held_years():
                    new_year = upstream_fy
            live_block.update(
                checked_at=live["checked_at"],
                snapshot_is_stale=pay_behind or rev_behind,
                payments={
                    "rows": pay["rows"],
                    "last_payment_date": pay["max_date"],
                    "rows_updated_at": pay["rows_updated_at"],
                    "snapshot_is_behind": pay_behind,
                },
                revenue={
                    "rows": rev["rows"],
                    "rows_updated_at": rev["rows_updated_at"],
                    "snapshot_is_behind": rev_behind,
                },
            )

            def rows_text(n: Optional[int]) -> str:
                return f"{n:,} rows" if n is not None else "an unknown number of rows"

            details = []
            if pay_behind:
                detail = (
                    f"the portal's payments were reloaded "
                    f"{pay['rows_updated_at'] or 'at an unknown time'} and hold "
                    f"{rows_text(pay['rows'])} through "
                    f"{pay['max_date'] or 'an unknown date'}; this snapshot "
                    f"holds {held_rows:,} rows through "
                    f"{info.get('upstream_max_date')}, pulled {info.get('pulled_at')}"
                )
                if new_year:
                    detail += f". The portal has moved on to FY{new_year}, which is not held here yet"
                details.append(detail)
            if rev_behind:
                details.append(
                    f"the portal's revenue was reloaded "
                    f"{rev['rows_updated_at'] or 'at an unknown time'} and holds "
                    f"{rows_text(rev['rows'])}; this snapshot holds "
                    f"{held_revenue:,} revenue rows, pulled "
                    f"{info.get('revenue_pulled_at')}"
                )
            if details:
                caveats.append(
                    self._caveat(
                        CAVEAT_SNAPSHOT_STALE,
                        f"SNAPSHOT IS BEHIND THE PORTAL: {'; and '.join(details)}. "
                        f"Answers from this server omit the newer data until "
                        f"it is rebuilt.",
                    )
                )
        else:
            caveats.append(
                self._caveat(
                    CAVEAT_LIVE_CHECK_FAILED,
                    "The live comparison with the portal could not be made "
                    "just now, so whether the snapshot is current is unknown. "
                    "The snapshot figures below are unaffected.",
                )
            )

        head = [
            "CHECKBOOK ALASKA: DATA STATUS",
            f"Snapshot pulled {info.get('pulled_at')}; portal data last "
            f"modified {info.get('upstream_last_modified') or 'unknown'}.",
            "A fiscal year not listed below is NOT PUBLISHED HERE, which is "
            "different from zero spending.",
        ]
        body = ["Fiscal years held (FY N = July 1 of N-1 through June 30 of N):"]
        body.extend(
            self._table(
                [
                    "fiscal_year",
                    "rows",
                    "net_total",
                    "first_payment",
                    "last_payment",
                    "complete",
                ],
                [
                    [
                        f"FY{y['fiscal_year']}",
                        f"{y['row_count']:,}",
                        self._money(y["net_cents"]),
                        y["min_date"],
                        y["max_date"],
                        "no (partial)" if self._is_partial(y["fiscal_year"]) else "yes",
                    ]
                    for y in self.meta["years"]
                ],
            )
        )
        body.append("")
        if self.meta.get("revenue_years"):
            body.append(
                "Revenue held (revenue_stats; monthly totals by fund, "
                "department and revenue source):"
            )
            body.extend(
                self._table(
                    ["fiscal_year", "rows", "net_revenue", "months", "complete"],
                    [
                        [
                            f"FY{y['fiscal_year']}",
                            f"{y['row_count']:,}",
                            self._money(y["net_cents"]),
                            f"{self._month_label(y['first_month'])} to "
                            f"{self._month_label(y['last_month'])}",
                            "no (partial)"
                            if self._revenue_is_partial(y["fiscal_year"])
                            else "yes",
                        ]
                        for y in self.meta["revenue_years"]
                    ],
                )
            )
            body.append("")
        else:
            body.append("Revenue: not loaded in this snapshot.")
            body.append("")
        if live["ok"]:
            state = (
                "BEHIND the portal" if live_block["snapshot_is_stale"] else "current"
            )
            pay, rev = live_block["payments"], live_block["revenue"]
            body.append(
                f"Live portal check ({live['checked_at']}): payments reloaded "
                f"{pay['rows_updated_at']}, {pay['rows'] if pay['rows'] is not None else '?'} "
                f"rows through {pay['last_payment_date']}; revenue reloaded "
                f"{rev['rows_updated_at']}, "
                f"{rev['rows'] if rev['rows'] is not None else '?'} rows. "
                f"Snapshot is {state}."
            )
        else:
            body.append("Live portal check: unavailable.")
        text = self._compose(head, body, caveats, {})
        return text, self._structured({}, caveats, live=live_block)

    COMMON_FILTERS = (
        "fiscal_year",
        "month",
        "date_from",
        "date_to",
        "department",
        "division",
        "expense_category",
        "expense_type",
        "fund",
        "fund_name",
        "payment_method",
        "vendor",
        "vendor_contains",
        "vendor_state",
        "min_amount",
        "max_amount",
    )

    @staticmethod
    def _median(sorted_cents: List[int]) -> float:
        n = len(sorted_cents)
        mid = n // 2
        if n % 2:
            return sorted_cents[mid] / 100
        return (sorted_cents[mid - 1] + sorted_cents[mid]) / 200

    def _parse_group_by(
        self, raw: Any, expressions: Optional[Dict[str, str]] = None
    ) -> List[str]:
        expressions = expressions or GROUP_EXPRESSIONS
        if raw in (None, "", []):
            return []
        names = raw if isinstance(raw, list) else str(raw).split(",")
        out: List[str] = []
        for name in names:
            name = str(name).strip()
            if not name:
                continue
            if name not in expressions:
                close = difflib.get_close_matches(name.lower(), list(expressions), n=1)
                hint = f" Did you mean {close[0]!r}?" if close else ""
                raise ToolInputError(
                    f"Cannot group by {name!r}.{hint} Groupable fields: "
                    f"{', '.join(expressions)}."
                )
            if name not in out:
                out.append(name)
        if len(out) > 3:
            raise ToolInputError("group_by takes at most 3 fields.")
        return out

    @staticmethod
    def _group_display(name: str, value: Any) -> Any:
        if value is None:
            return BLANK
        if name == "month":
            return f"{int(value):02d} {MONTH_NAMES[int(value) - 1]}"
        if name == "fiscal_year":
            return f"FY{value}"
        return value

    async def _spending_stats(self, args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        where, params, applied, caveats, year = self._filters(
            args, allow=self.COMMON_FILTERS
        )
        group_by = self._parse_group_by(args.get("group_by"))
        stat = str(args.get("stat_type") or "sum").strip().lower()
        if stat not in STAT_TYPES:
            raise ToolInputError(
                f"stat_type must be one of {', '.join(STAT_TYPES)} (got {stat!r})"
            )
        order = str(args.get("order") or "value").strip().lower()
        if order not in ("value", "group"):
            raise ToolInputError("order must be 'value' or 'group'")
        limit, requested = self._clamp_limit(args, 50, self.MAX_GROUPS)
        clamp = self._clamp_caveat(limit, requested, self.MAX_GROUPS)

        caveats.insert(0, self._net_caveat())
        caveats.extend(self._scope_caveats(year))
        if clamp:
            caveats.append(clamp)

        total_rows, total_cents = self._q(
            f"SELECT COUNT(*), SUM(amount_cents) FROM payments WHERE {where}",
            tuple(params),
        )[0]
        total_cents = total_cents or 0

        # Fund is shown with its name: a bare code tells a reader nothing.
        select_names = list(group_by)
        if "fund" in group_by and "fund_name" not in group_by:
            select_names.insert(select_names.index("fund") + 1, "fund_name")
        exprs = [GROUP_EXPRESSIONS[g] for g in select_names]
        stat_sql = {
            "sum": "SUM(amount_cents) / 100.0",
            "count": "COUNT(*)",
            "avg": "AVG(amount)",
            "min": "MIN(amount)",
            "max": "MAX(amount)",
            "median": "NULL",
        }[stat]

        groups: List[Dict[str, Any]] = []
        total_groups = 0
        if total_rows:
            if group_by:
                group_clause = " GROUP BY " + ", ".join(exprs)
                select_cols = ", ".join(exprs) + ", "
            else:
                group_clause, select_cols = "", ""
            rows = self._q(
                f"SELECT {select_cols}COUNT(*), SUM(amount_cents), {stat_sql} "
                f"FROM payments WHERE {where}{group_clause}",
                tuple(params),
            )
            medians: Dict[Tuple, float] = {}
            if stat == "median":
                buckets: Dict[Tuple, List[int]] = {}
                for row in self._q(
                    f"SELECT {select_cols}amount_cents FROM payments WHERE {where} "
                    f"ORDER BY amount_cents",
                    tuple(params),
                ):
                    buckets.setdefault(tuple(row[:-1]), []).append(row[-1])
                medians = {key: self._median(vals) for key, vals in buckets.items()}
            for row in rows:
                key = tuple(row[: len(exprs)])
                value = medians[key] if stat == "median" else row[len(exprs) + 2]
                groups.append(
                    {
                        "key": key,
                        "rows": row[len(exprs)],
                        "cents": row[len(exprs) + 1] or 0,
                        "value": value,
                    }
                )
            total_groups = len(groups)
            if order == "value":
                groups.sort(
                    key=lambda g: (-(g["value"] or 0), [str(k) for k in g["key"]])
                )
            else:
                # Each column holds one type (month is an integer), so the
                # values compare directly; blanks sort last.
                groups.sort(
                    key=lambda g: [
                        (k is None, "" if k is None else k) for k in g["key"]
                    ]
                )
            groups = groups[:limit]

        if not total_rows:
            caveats.append(self._no_rows_caveat(applied))
        if total_groups > len(groups):
            caveats.append(
                self._caveat(
                    CAVEAT_TRUNCATED,
                    f"TRUNCATED: showing {len(groups):,} of {total_groups:,} "
                    f"groups (limit={limit}). The groups shown do not sum to "
                    f"the total; the TOTAL MATCHING line does.",
                    shown=len(groups),
                    total=total_groups,
                )
            )
        if "vendor" in group_by:
            flagged = sorted(
                {
                    g["key"][select_names.index("vendor")]
                    for g in groups
                    if self._is_aggregate(g["key"][select_names.index("vendor")])
                }
            )
            if flagged:
                caveats.append(self._aggregate_caveat(flagged))
        if "vendor_state" in group_by and not any(
            c["code"] == CAVEAT_VENDOR_STATE for c in caveats
        ):
            caveats.append(
                self._caveat(
                    CAVEAT_VENDOR_STATE,
                    "vendor_state is the vendor's address state, not where "
                    "the money was spent or the work was done.",
                )
            )

        head = [
            f"TOTAL MATCHING: {total_rows:,} rows, net {self._money(total_cents)}"
            + (f" in {total_groups:,} groups" if group_by else "")
        ]
        body: List[str] = []
        stat_col = None if stat in ("sum", "count") else stat
        if groups:
            columns = select_names + ["rows", "net_total", "share_of_net"]
            if stat_col:
                columns.append(f"{stat_col}_amount")
            table_rows = []
            for g in groups:
                cells = [
                    (
                        f"{v} {AGGREGATE_MARK}"
                        if n == "vendor" and self._is_aggregate(v)
                        else self._group_display(n, v)
                    )
                    for n, v in zip(select_names, g["key"])
                ]
                share = f"{g['cents'] / total_cents:.1%}" if total_cents else "--"
                cells += [f"{g['rows']:,}", self._money(g["cents"]), share]
                if stat_col:
                    cells.append(self._money(g["value"], cents=False))
                table_rows.append(cells)
            body = self._table(columns, table_rows)

        structured_groups = []
        for g in groups:
            item: Dict[str, Any] = {n: v for n, v in zip(select_names, g["key"])}
            item.update(rows=g["rows"], net_total=g["cents"] / 100)
            if stat_col:
                item[f"{stat_col}_amount"] = g["value"]
            if "vendor" in item:
                item["is_aggregate"] = self._is_aggregate(item["vendor"])
            structured_groups.append(item)

        text = self._compose(
            head,
            body,
            caveats,
            applied,
            [
                f"Grouped by: {', '.join(group_by) or 'nothing (one total)'}; stat_type={stat}; order={order}; limit={limit}"
            ],
        )
        return text, self._structured(
            applied,
            caveats,
            total_matching={"rows": total_rows, "net_total": total_cents / 100},
            group_by=group_by,
            stat_type=stat,
            total_groups=total_groups,
            groups=structured_groups,
        )

    VENDOR_FILTERS = (
        "fiscal_year",
        "month",
        "date_from",
        "date_to",
        "department",
        "division",
        "expense_category",
        "expense_type",
        "fund",
        "fund_name",
    )

    def _vendor_rows(
        self, where: str, params: List[Any], limit: int
    ) -> Tuple[List[sqlite3.Row], int, int, int]:
        total_vendors, total_rows, total_cents = self._q(
            f"SELECT COUNT(DISTINCT vendor), COUNT(*), SUM(amount_cents) "
            f"FROM payments WHERE {where}",
            tuple(params),
        )[0]
        return (
            self._vendor_groups(where, params, limit),
            total_vendors,
            total_rows,
            total_cents or 0,
        )

    def _vendor_groups(
        self, where: str, params: List[Any], limit: int
    ) -> List[sqlite3.Row]:
        return self._q(
            f"SELECT vendor, COUNT(*), SUM(amount_cents), MIN(payment_date), "
            f"MAX(payment_date), COUNT(DISTINCT department) FROM payments "
            f"WHERE {where} GROUP BY vendor ORDER BY SUM(amount_cents) DESC, vendor "
            f"LIMIT ?",
            tuple(params) + (limit,),
        )

    def _vendor_items(
        self, rows: List[sqlite3.Row], total_cents: int
    ) -> List[Dict[str, Any]]:
        return [
            {
                "rank": i,
                "vendor": r[0],
                "rows": r[1],
                "net_total": (r[2] or 0) / 100,
                "share_of_net": round((r[2] or 0) / total_cents, 6)
                if total_cents
                else None,
                "first_payment_date": r[3],
                "last_payment_date": r[4],
                "departments": r[5],
                "is_aggregate": self._is_aggregate(r[0]),
            }
            for i, r in enumerate(rows, 1)
        ]

    def _vendor_table(self, items: List[Dict[str, Any]], with_rank: bool) -> List[str]:
        columns = (["rank"] if with_rank else []) + [
            "vendor",
            "rows",
            "net_total",
            "share_of_net",
            "first_payment",
            "last_payment",
            "departments",
        ]
        table_rows = []
        for item in items:
            name = item["vendor"] if item["vendor"] is not None else BLANK
            if item["is_aggregate"]:
                name = f"{name} {AGGREGATE_MARK}"
            share = (
                f"{item['share_of_net']:.1%}"
                if item["share_of_net"] is not None
                else "--"
            )
            cells = [
                name,
                f"{item['rows']:,}",
                self._money(item["net_total"], cents=False),
                share,
                item["first_payment_date"],
                item["last_payment_date"],
                item["departments"],
            ]
            table_rows.append(([item["rank"]] if with_rank else []) + cells)
        return self._table(columns, table_rows)

    async def _search_by_vendor(
        self, args: Dict[str, Any]
    ) -> Tuple[str, Dict[str, Any]]:
        name = str(args.get("name") or "").strip()
        if len(name) < 2:
            raise ToolInputError(
                "name is required: at least 2 characters of a vendor name."
            )
        where, params, applied, caveats, year = self._filters(
            args, allow=self.VENDOR_FILTERS
        )
        where = f"vendor LIKE ? ESCAPE '\\' AND {where}"
        params = [self._like(name)] + params
        applied = {"name_contains": name, **applied}
        limit, requested = self._clamp_limit(args, 25, self.MAX_VENDORS)
        clamp = self._clamp_caveat(limit, requested, self.MAX_VENDORS)

        rows, total_vendors, total_rows, total_cents = self._vendor_rows(
            where, params, limit
        )
        items = self._vendor_items(rows, total_cents)
        for item in items:
            del item["rank"]

        caveats.insert(0, self._net_caveat())
        caveats.extend(self._scope_caveats(year))
        if clamp:
            caveats.append(clamp)
        if total_vendors > 1:
            caveats.append(
                self._caveat(
                    CAVEAT_SPELLINGS,
                    f"{total_vendors:,} distinct vendor names contain "
                    f"{name!r}. Each is listed separately with its own total. "
                    f"Names are as entered: some are different spellings of "
                    f"one entity, others are unrelated entities that share "
                    f"the word. Add up only the ones you can justify, and say "
                    f"which.",
                )
            )
        if not total_rows:
            caveats.append(self._no_rows_caveat(applied))
        if total_vendors > len(items):
            caveats.append(
                self._caveat(
                    CAVEAT_TRUNCATED,
                    f"TRUNCATED: showing the {len(items):,} largest of "
                    f"{total_vendors:,} matching vendor names (limit={limit}).",
                    shown=len(items),
                    total=total_vendors,
                )
            )
        flagged = [i["vendor"] for i in items if i["is_aggregate"]]
        if flagged:
            caveats.append(self._aggregate_caveat(flagged))

        head = [
            f"TOTAL MATCHING: {total_vendors:,} vendor names containing "
            f"{name!r}; {total_rows:,} rows, net {self._money(total_cents)} "
            f"across all of them"
        ]
        body = self._vendor_table(items, with_rank=False) if items else []
        if items:
            body.insert(
                0, "share_of_net is each name's share of the combined total above."
            )
        text = self._compose(head, body, caveats, applied, [f"limit={limit}"])
        return text, self._structured(
            applied,
            caveats,
            total_matching={
                "vendors": total_vendors,
                "rows": total_rows,
                "net_total": total_cents / 100,
            },
            vendors=items,
        )

    async def _top_vendors(self, args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        where, params, applied, caveats, year = self._filters(
            args, allow=self.VENDOR_FILTERS
        )
        exclude = self._bool_arg(args, "exclude_aggregates", False)
        limit, requested = self._clamp_limit(args, 10, self.MAX_VENDORS)
        clamp = self._clamp_caveat(limit, requested, self.MAX_VENDORS)

        # The share is always of everything matching the filters, pooled
        # payments included, so excluding them does not inflate it. One
        # pass gives the totals and the count of names ranked: all of them,
        # or those left once the pooled aggregates are set aside.
        rank_where, rank_params = where, list(params)
        counted, counted_params = "vendor", []
        if exclude and self._aggregates:
            marks = ",".join("?" for _ in self._aggregates)
            pooled = sorted(self._aggregates)
            rank_where = (
                f"{where} AND (vendor IS NULL OR lower(vendor) NOT IN ({marks}))"
            )
            rank_params += pooled
            counted = f"CASE WHEN lower(vendor) NOT IN ({marks}) THEN vendor END"
            counted_params = pooled
            applied["exclude_aggregates"] = True
        total_vendors, all_rows, all_cents = self._q(
            f"SELECT COUNT(DISTINCT {counted}), COUNT(*), SUM(amount_cents) "
            f"FROM payments WHERE {where}",
            tuple(counted_params) + tuple(params),
        )[0]
        all_cents = all_cents or 0
        rows = self._vendor_groups(rank_where, rank_params, limit)
        items = self._vendor_items(rows, all_cents)

        caveats.insert(0, self._net_caveat())
        caveats.extend(self._scope_caveats(year))
        if clamp:
            caveats.append(clamp)
        flagged = [i["vendor"] for i in items if i["is_aggregate"]]
        if flagged:
            caveats.append(self._aggregate_caveat(flagged))
        caveats.append(
            self._caveat(
                CAVEAT_SPELLINGS,
                "Each row is one spelling of a vendor name. An entity "
                "entered under several spellings is split across rows and "
                "ranks lower than it should; check with search_by_vendor.",
            )
        )
        if not all_rows:
            caveats.append(self._no_rows_caveat(applied))

        head = [
            f"TOTAL MATCHING: {all_rows:,} rows, net {self._money(all_cents)}; "
            f"{total_vendors:,} vendor names"
            + (" (pooled aggregate rows excluded from the ranking)" if exclude else "")
            + f". Showing the top {len(items)}."
        ]
        body = self._vendor_table(items, with_rank=True) if items else []
        text = self._compose(head, body, caveats, applied, [f"limit={limit}"])
        return text, self._structured(
            applied,
            caveats,
            total_matching={
                "vendors": total_vendors,
                "rows": all_rows,
                "net_total": all_cents / 100,
            },
            vendors=items,
        )

    def _rows_response(
        self,
        *,
        where: str,
        params: List[Any],
        guarded: bool,
        args: Dict[str, Any],
        applied: Dict[str, Any],
        caveats: List[Dict[str, Any]],
        year: Optional[int],
    ) -> Tuple[str, Dict[str, Any]]:
        raw_fields = args.get("fields")
        if isinstance(raw_fields, list):
            # Clients often send a list where the schema says a string.
            raw_fields = ",".join(str(f) for f in raw_fields)
        fields = (
            FieldListValidator.validate(raw_fields, FIELDS)
            if raw_fields not in (None, "", "*")
            else list(FIELDS if raw_fields == "*" else DEFAULT_ROW_FIELDS)
        )
        order_by = OrderByValidator.validate(
            args.get("order_by") or "payment_date DESC, amount DESC", FIELDS
        )
        limit, requested = self._clamp_limit(args, 25, self.MAX_ROWS)
        clamp = self._clamp_caveat(limit, requested, self.MAX_ROWS)
        offset = max(0, self._int_arg(args, "offset", 0))
        if offset > self.MAX_OFFSET:
            # SQLite cannot bind an integer past 2**63; refuse it as the
            # caller's error instead of failing as a server fault.
            raise ToolInputError(
                f"offset must be between 0 and {self.MAX_OFFSET:,} (got {offset})"
            )
        run = self._run_guarded if guarded else self._q

        total_rows, total_cents = run(
            f"SELECT COUNT(*), SUM(amount_cents) FROM payments WHERE {where}",
            tuple(params),
        )[0]
        total_cents = total_cents or 0
        rows = run(
            f"SELECT {', '.join(fields)} FROM payments WHERE {where} "
            f"ORDER BY {order_by}, rowid LIMIT ? OFFSET ?",
            tuple(params) + (limit, offset),
        )
        records = [dict(zip(fields, row)) for row in rows]

        caveats.insert(0, self._net_caveat())
        caveats.extend(self._scope_caveats(year))
        if clamp:
            caveats.append(clamp)
        if not total_rows:
            caveats.append(self._no_rows_caveat(applied))
        elif not records:
            caveats.append(
                self._caveat(
                    CAVEAT_OFFSET_PAST_END,
                    f"OFFSET PAST THE END: offset={offset:,} but only "
                    f"{total_rows:,} rows match. Rows do match these "
                    f"filters; use an offset below {total_rows:,}.",
                )
            )
        elif offset + len(records) < total_rows or offset:
            caveats.append(
                self._caveat(
                    CAVEAT_TRUNCATED,
                    f"TRUNCATED: showing rows {offset + 1:,} to "
                    f"{offset + len(records):,} of {total_rows:,} matching. The "
                    f"rows shown are a SAMPLE in {order_by} order: do not sum "
                    f"or count them as if complete. The TOTAL MATCHING line is "
                    f"the full figure; page with offset for more rows.",
                    shown=len(records),
                    total=total_rows,
                )
            )
        flagged = sorted(
            {r["vendor"] for r in records if self._is_aggregate(r.get("vendor"))}
        )
        if flagged:
            caveats.append(self._aggregate_caveat(flagged))

        head = [f"TOTAL MATCHING: {total_rows:,} rows, net {self._money(total_cents)}"]
        extra = [
            f"order_by={order_by}; limit={limit}; offset={offset}; fields={','.join(fields)}"
        ]

        def render(n: int, cavs: List[Dict[str, Any]]) -> str:
            body = (
                self._table(
                    fields,
                    [
                        [
                            self._money(r[f], cents=False) if f == "amount" else r[f]
                            for f in fields
                        ]
                        for r in records[:n]
                    ],
                )
                if records
                else []
            )
            return self._compose(head, body, cavs, applied, extra)

        def structured(n: int, cavs: List[Dict[str, Any]]) -> Dict[str, Any]:
            return self._structured(
                applied,
                cavs,
                total_matching={"rows": total_rows, "net_total": total_cents / 100},
                fields=fields,
                order_by=order_by,
                limit=limit,
                offset=offset,
                rows=records[:n],
            )

        def measure(n: int, cavs: List[Dict[str, Any]]) -> int:
            return len(json.dumps(structured(n, cavs), default=str))

        text, shown = self._fit(render, len(records), caveats, total_rows, measure)
        return text, structured(shown, caveats)

    async def _get_line_items(self, args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        where, params, applied, caveats, year = self._filters(
            args, allow=self.COMMON_FILTERS
        )
        return self._rows_response(
            where=where,
            params=params,
            guarded=False,
            args=args,
            applied=applied,
            caveats=caveats,
            year=year,
        )

    async def _query_checkbook(
        self, args: Dict[str, Any]
    ) -> Tuple[str, Dict[str, Any]]:
        raw = CheckbookWhereValidator.validate(str(args.get("where") or ""))
        CheckbookWhereValidator.validate_against_schema(
            raw, FIELDS, f"Fields: {', '.join(FIELDS)}."
        )
        caveats: List[Dict[str, Any]] = []
        # A raw WHERE can name any year, so the year scope is unknown:
        # report every held year's status rather than guess.
        text, structured = self._rows_response(
            where=f"({raw})",
            params=[],
            guarded=True,
            args=args,
            applied={"where": raw},
            caveats=caveats,
            year=None,
        )
        return text, structured

    VALUE_FIELDS = tuple(GROUP_EXPRESSIONS) + (
        "payment_status",
        "dept_code",
        "division_code",
        "expense_code",
        "source",
        "portal_fy",
    )

    async def _list_field_values(
        self, args: Dict[str, Any]
    ) -> Tuple[str, Dict[str, Any]]:
        field = str(args.get("field") or "").strip()
        if field not in self.VALUE_FIELDS:
            close = difflib.get_close_matches(
                field.lower(), list(self.VALUE_FIELDS), n=1
            )
            hint = f" Did you mean {close[0]!r}?" if close else ""
            raise ToolInputError(
                f"Cannot list values of {field!r}.{hint} Fields: {', '.join(self.VALUE_FIELDS)}."
            )
        where, params, applied, caveats, year = self._filters(
            args, allow=("fiscal_year", "department")
        )
        applied = {"field": field, **applied}
        expr = GROUP_EXPRESSIONS.get(field, field)
        contains = str(args.get("contains") or "").strip()
        if contains:
            where = f"{where} AND CAST({expr} AS TEXT) LIKE ? ESCAPE '\\'"
            params.append(self._like(contains))
            applied["contains"] = contains
        order = str(args.get("order") or "total").strip().lower()
        order_sql = {
            "total": "SUM(amount_cents) DESC, 1",
            "count": "COUNT(*) DESC, 1",
            "value": "1",
        }.get(order)
        if order_sql is None:
            raise ToolInputError("order must be 'total', 'count' or 'value'")
        limit, requested = self._clamp_limit(args, 100, self.MAX_VALUES)
        clamp = self._clamp_caveat(limit, requested, self.MAX_VALUES)

        total_values = self._q(
            f"SELECT COUNT(*) FROM (SELECT 1 FROM payments WHERE {where} GROUP BY {expr})",
            tuple(params),
        )[0][0]
        # fund is listed with its name beside it.
        with_name = field == "fund"
        name_sql = ", MIN(fund_name)" if with_name else ""
        rows = self._q(
            f"SELECT {expr}, COUNT(*), SUM(amount_cents){name_sql} FROM payments "
            f"WHERE {where} GROUP BY {expr} ORDER BY {order_sql} LIMIT ?",
            tuple(params) + (limit,),
        )
        values = []
        for r in rows:
            item: Dict[str, Any] = {
                "value": r[0],
                "rows": r[1],
                "net_total": (r[2] or 0) / 100,
            }
            if with_name:
                item["fund_name"] = r[3]
            if field == "vendor":
                item["is_aggregate"] = self._is_aggregate(r[0])
            values.append(item)

        caveats.insert(0, self._net_caveat())
        caveats.extend(self._scope_caveats(year))
        if clamp:
            caveats.append(clamp)
        if not total_values:
            caveats.append(self._no_rows_caveat(applied))
        if total_values > len(values):
            caveats.append(
                self._caveat(
                    CAVEAT_TRUNCATED,
                    f"TRUNCATED: showing {len(values):,} of {total_values:,} "
                    f"distinct values (limit={limit}, order={order}). Narrow "
                    f"with contains.",
                    shown=len(values),
                    total=total_values,
                )
            )
        flagged = [v["value"] for v in values if v.get("is_aggregate")]
        if flagged:
            caveats.append(self._aggregate_caveat(flagged))

        head = [f"TOTAL MATCHING: {total_values:,} distinct values of {field}"]
        columns = [field] + (["fund_name"] if with_name else []) + ["rows", "net_total"]
        body = (
            self._table(
                columns,
                [
                    [
                        f"{v['value']} {AGGREGATE_MARK}"
                        if v.get("is_aggregate")
                        else (BLANK if v["value"] is None else v["value"])
                    ]
                    + ([v["fund_name"]] if with_name else [])
                    + [f"{v['rows']:,}", self._money(v["net_total"], cents=False)]
                    for v in values
                ],
            )
            if values
            else []
        )
        text = self._compose(
            head, body, caveats, applied, [f"order={order}; limit={limit}"]
        )
        return text, self._structured(
            applied, caveats, field=field, total_values=total_values, values=values
        )

    # ── Revenue ───────────────────────────────────────────────────────

    def _revenue_caveats(
        self, year: Optional[int], fund_only_cents: int, total_cents: int
    ) -> List[Dict[str, Any]]:
        """What every revenue figure needs said with it."""
        caveats = [
            self._caveat(
                CAVEAT_NET,
                "Revenue figures are NET: negative rows are included and "
                "reduce the total (some months of the pension and retiree "
                "health trust funds are negative by tens of millions).",
            ),
            self._caveat(
                CAVEAT_REVENUE_BY_FUND,
                "This is revenue as booked to each state fund, NOT total "
                "state revenue. Money moved from one fund to another (for "
                "example from the General Fund into the Permanent Fund "
                "Dividend Fund or the Public Education Fund) can appear as "
                "revenue of both, and retirement and trust funds are "
                "included, so a sum across funds overstates what the State "
                "took in. Report figures per fund or per revenue source; do "
                "not call a cross-fund total 'state revenue'.",
            ),
        ]
        if fund_only_cents:
            share = (
                f"{fund_only_cents / total_cents:.0%} of this net total"
                if total_cents > 0
                else "Part of this net total"
            )
            caveats.append(
                self._caveat(
                    CAVEAT_REVENUE_NO_SOURCE,
                    f"{share} ({self._money(fund_only_cents)}) is "
                    f"revenue_source 'FUND ONLY': revenue booked to a fund "
                    f"with no revenue source named. The data does not say "
                    f"whether it is a tax, a royalty, investment income or a "
                    f"transfer from another fund. exclude_fund_only=true "
                    f"leaves it out.",
                    net_total=fund_only_cents / 100,
                )
            )
        years = [year] if year is not None else self._revenue_years()
        if year is None and len(years) > 1:
            caveats.append(
                self._caveat(
                    CAVEAT_ALL_YEARS,
                    f"No fiscal_year filter: figures combine every year of "
                    f"revenue held ({self._revenue_summary()}).",
                )
            )
        for y in years:
            if self._revenue_is_partial(y):
                meta = self._revenue_year_meta(y)
                caveats.append(
                    self._caveat(
                        CAVEAT_PARTIAL_YEAR,
                        f"FY{y} revenue is PARTIAL: "
                        f"{self._month_label(meta['first_month'])} through "
                        f"{self._month_label(meta['last_month'])} only (the "
                        f"fiscal year runs {self._year_span(y)}). Do not "
                        f"present it as a full-year total or compare it with "
                        f"a full year.",
                        fiscal_year=y,
                        through=meta["last_month"],
                    )
                )
        return caveats

    async def _revenue_stats(self, args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        if not self.meta.get("revenue_years"):
            caveat = self._caveat(
                CAVEAT_REVENUE_NOT_LOADED,
                "This snapshot holds no revenue data (it was built before "
                "revenue was added). Nothing here says what the State took "
                "in; this is not zero revenue.",
            )
            text = self._compose(["REVENUE NOT LOADED"], [], [caveat], {})
            return text, self._structured({}, [caveat])

        clauses: List[str] = []
        params: List[Any] = []
        applied: Dict[str, Any] = {}
        caveats: List[Dict[str, Any]] = []
        year = self._parse_year(args.get("fiscal_year"), "revenue")
        if year is not None:
            clauses.append("fiscal_year = ?")
            params.append(year)
            applied["fiscal_year"] = year
        month = self._month_arg(args)
        if month is not None:
            clauses.append("month = ?")
            params.append(month)
            applied["month"] = month
        for field in REVENUE_TEXT_DIMENSIONS:
            if args.get(field) not in (None, ""):
                value = str(args[field])
                if field == "department":
                    # The revenue data names departments without the
                    # "Department of" the payments use ("Revenue", not
                    # "Department of Revenue"); accept either.
                    value = _DEPARTMENT_PREFIX.sub("", value).strip() or value
                self._match_dimension(
                    field, value, "revenue", clauses, params, applied, caveats
                )
        if args.get("fund") not in (None, ""):
            value = str(args["fund"]).strip()
            if value not in self._distinct_values("fund", "revenue"):
                raise ToolInputError(
                    f"No fund code {value!r} in the revenue data. Fund codes "
                    f"are numbers such as '1004' (General Fund); filter by "
                    f"name with fund_name."
                )
            clauses.append("fund = ?")
            params.append(value)
            applied["fund"] = value
        if self._bool_arg(args, "exclude_fund_only"):
            clauses.append("revenue_type IS NOT ?")
            params.append(FUND_ONLY_TYPE)
            applied["exclude_fund_only"] = True
        where = " AND ".join(clauses) if clauses else "1=1"

        group_by = self._parse_group_by(args.get("group_by"), REVENUE_GROUP_EXPRESSIONS)
        order = str(args.get("order") or "value").strip().lower()
        if order not in ("value", "group"):
            raise ToolInputError("order must be 'value' or 'group'")
        limit, requested = self._clamp_limit(args, 50, self.MAX_GROUPS)
        clamp = self._clamp_caveat(limit, requested, self.MAX_GROUPS)

        total_rows, total_cents, fund_only_cents = self._q(
            f"SELECT COUNT(*), SUM(amount_cents), SUM(CASE WHEN revenue_type = ? "
            f"THEN amount_cents ELSE 0 END) FROM revenue WHERE {where}",
            (FUND_ONLY_TYPE, *params),
        )[0]
        total_cents = total_cents or 0
        caveats[:0] = self._revenue_caveats(year, fund_only_cents or 0, total_cents)
        if clamp:
            caveats.append(clamp)

        select_names = list(group_by)
        if "fund" in group_by and "fund_name" not in group_by:
            select_names.insert(select_names.index("fund") + 1, "fund_name")
        exprs = [REVENUE_GROUP_EXPRESSIONS[g] for g in select_names]
        groups: List[Dict[str, Any]] = []
        total_groups = 0
        if total_rows and group_by:
            rows = self._q(
                f"SELECT {', '.join(exprs)}, COUNT(*), SUM(amount_cents) "
                f"FROM revenue WHERE {where} GROUP BY {', '.join(exprs)}",
                tuple(params),
            )
            groups = [
                {
                    "key": tuple(r[: len(exprs)]),
                    "rows": r[len(exprs)],
                    "cents": r[len(exprs) + 1] or 0,
                }
                for r in rows
            ]
            total_groups = len(groups)
            if order == "value":
                groups.sort(key=lambda g: (-g["cents"], [str(k) for k in g["key"]]))
            else:
                groups.sort(
                    key=lambda g: [
                        (k is None, "" if k is None else k) for k in g["key"]
                    ]
                )
            groups = groups[:limit]

        if not total_rows:
            caveats.append(
                self._caveat(
                    CAVEAT_NO_ROWS,
                    f"NO ROWS MATCHED these filters in the revenue held "
                    f"({self._revenue_summary()}). That means no matching "
                    f"revenue row for the months held, not that none was "
                    f"received.",
                )
            )
        if total_groups > len(groups):
            caveats.append(
                self._caveat(
                    CAVEAT_TRUNCATED,
                    f"TRUNCATED: showing {len(groups):,} of {total_groups:,} "
                    f"groups (limit={limit}). The groups shown do not sum to "
                    f"the total; the TOTAL MATCHING line does.",
                    shown=len(groups),
                    total=total_groups,
                )
            )

        head = [
            f"TOTAL MATCHING: {total_rows:,} rows, net revenue "
            f"{self._money(total_cents)}"
            + (f" in {total_groups:,} groups" if group_by else "")
        ]
        body: List[str] = []
        if groups:
            body = self._table(
                select_names + ["rows", "net_revenue", "share_of_net"],
                [
                    [self._group_display(n, v) for n, v in zip(select_names, g["key"])]
                    + [
                        f"{g['rows']:,}",
                        self._money(g["cents"]),
                        f"{g['cents'] / total_cents:.1%}" if total_cents else "--",
                    ]
                    for g in groups
                ],
            )
        structured_groups = []
        for g in groups:
            item: Dict[str, Any] = dict(zip(select_names, g["key"]))
            item.update(rows=g["rows"], net_total=g["cents"] / 100)
            structured_groups.append(item)

        text = self._compose(
            head,
            body,
            caveats,
            applied,
            [
                f"Grouped by: {', '.join(group_by) or 'nothing (one total)'}; "
                f"order={order}; limit={limit}"
            ],
            dataset="revenue",
        )
        return text, self._structured(
            applied,
            caveats,
            total_matching={
                "rows": total_rows,
                "net_total": total_cents / 100,
                "fund_only_net_total": (fund_only_cents or 0) / 100,
            },
            group_by=group_by,
            total_groups=total_groups,
            groups=structured_groups,
        )

    # ── Tool definitions ──────────────────────────────────────────────

    @staticmethod
    def _output_schema(extra: Dict[str, Any]) -> Dict[str, Any]:
        """Every tool shares one envelope. ``status`` is ``ok`` or
        ``year_not_published``; in the second case only the envelope is
        present, so the tool-specific properties are optional."""
        properties: Dict[str, Any] = {
            "status": {"type": "string", "enum": ["ok", "year_not_published"]},
            "filters": {"type": "object"},
            "caveats": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "code": {"type": "string", "enum": CAVEAT_CODES},
                        "message": {"type": "string"},
                    },
                    "required": ["code", "message"],
                },
            },
            "snapshot": {
                "type": "object",
                "properties": {
                    "pulled_at": {"type": ["string", "null"]},
                    "upstream_last_modified": {"type": ["string", "null"]},
                    "fiscal_years": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "fiscal_year": {"type": "integer"},
                                "rows": {"type": "integer"},
                                "net_total": {"type": "number"},
                                "first_payment_date": {"type": "string"},
                                "last_payment_date": {"type": "string"},
                                "partial": {"type": "boolean"},
                            },
                            "required": ["fiscal_year", "rows", "net_total", "partial"],
                        },
                    },
                    "revenue_fiscal_years": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "fiscal_year": {"type": "integer"},
                                "rows": {"type": "integer"},
                                "net_total": {"type": "number"},
                                "first_month": {"type": "string"},
                                "last_month": {"type": "string"},
                                "partial": {"type": "boolean"},
                            },
                            "required": ["fiscal_year", "rows", "net_total", "partial"],
                        },
                    },
                },
                "required": ["fiscal_years"],
            },
        }
        properties.update(extra)
        return {
            "type": "object",
            "properties": properties,
            "required": ["status", "filters", "caveats", "snapshot"],
        }

    def get_tools(self) -> List[ToolDefinition]:
        annotations = {"readOnlyHint": True, "openWorldHint": False}
        held = self._years_summary() if self.meta["years"] else "see data_status"
        revenue_held = (
            self._revenue_summary()
            if self.meta.get("revenue_years")
            else "see data_status"
        )
        scope = (
            f"State of Alaska payments from Checkbook Alaska, answered from a "
            f"snapshot holding {held}. A fiscal year not held is NOT "
            f"PUBLISHED HERE, which is not zero spending."
        )
        net = "Dollar figures are net of refunds and corrections."
        total_matching = {
            "type": "object",
            "properties": {
                "rows": {"type": "integer"},
                "net_total": {"type": "number"},
                "vendors": {"type": "integer"},
            },
        }
        fy = {
            "type": ["integer", "string"],
            "description": (
                "State fiscal year, e.g. 2027 (July 1, 2026 to June 30, "
                f"2027). Held: {held}. Omit for every year held."
            ),
        }

        def dim(what: str, example: str) -> Dict[str, Any]:
            return {
                "type": "string",
                "description": (
                    f"{what}. Exact value (case ignored) or a substring, e.g. "
                    f"{example!r}; a value matching nothing is refused with "
                    f"the closest real values."
                ),
            }

        common: Dict[str, Any] = {
            "fiscal_year": fy,
            "month": {
                "type": "integer",
                "minimum": 1,
                "maximum": 12,
                "description": "Calendar month 1-12 (7 = July, first month of the fiscal year).",
            },
            "date_from": {
                "type": "string",
                "description": "Earliest payment date, YYYY-MM-DD.",
            },
            "date_to": {
                "type": "string",
                "description": "Latest payment date, YYYY-MM-DD.",
            },
            "department": dim("Paying department", "Transportation"),
            "division": dim("Division within a department", "Motor Vehicles"),
            "expense_category": dim("Top-level payment purpose", "Grants"),
            "expense_type": dim("Second-level payment purpose", "Retirement Benefits"),
            "fund": {
                "type": "string",
                "description": "Fund CODE, exact, e.g. '1004'. Use fund_name to filter by name.",
            },
            "fund_name": dim("Fund name", "General Fund"),
        }
        row_filters: Dict[str, Any] = {
            **common,
            "payment_method": dim("Payment method", "Check"),
            "vendor": {
                "type": "string",
                "description": "Vendor name, EXACT spelling (case ignored). One spelling only.",
            },
            "vendor_contains": {
                "type": "string",
                "description": "Substring of the vendor name (case ignored). Matches every spelling containing it.",
            },
            "vendor_state": {
                "type": "string",
                "description": "Vendor's address state, two letters. Not where money was spent.",
            },
            "min_amount": {
                "type": "number",
                "description": "Rows of at least this many dollars.",
            },
            "max_amount": {
                "type": "number",
                "description": "Rows of at most this many dollars (use a negative value to find refunds).",
            },
        }
        field_names = ", ".join(FIELDS)
        vendor_items = {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "rank": {"type": "integer"},
                    "vendor": {"type": ["string", "null"]},
                    "rows": {"type": "integer"},
                    "net_total": {"type": "number"},
                    "share_of_net": {"type": ["number", "null"]},
                    "is_aggregate": {"type": "boolean"},
                },
                "required": ["vendor", "rows", "net_total", "is_aggregate"],
            },
        }
        rows_schema = self._output_schema(
            {
                "total_matching": total_matching,
                "fields": {"type": "array", "items": {"type": "string"}},
                "order_by": {"type": "string"},
                "limit": {"type": "integer"},
                "offset": {"type": "integer"},
                "rows": {"type": "array", "items": {"type": "object"}},
            }
        )
        row_shape = {
            "fields": {
                "type": "string",
                "description": f"Comma-separated fields to return, or '*' for all. Default: {', '.join(DEFAULT_ROW_FIELDS)}. All fields: {field_names}.",
            },
            "order_by": {
                "type": "string",
                "default": "payment_date DESC, amount DESC",
                "description": "e.g. 'amount DESC'.",
            },
            "limit": {
                "type": "integer",
                "default": 25,
                "description": f"Rows to return, 1-{self.MAX_ROWS}. A larger value is clamped and the response says so.",
            },
            "offset": {
                "type": "integer",
                "default": 0,
                "description": "Rows to skip, for paging.",
            },
        }

        return [
            ToolDefinition(
                name="data_status",
                title="Checkbook Alaska: data status",
                description=(
                    "START HERE when unsure what this server holds. Lists the "
                    "fiscal years held, with rows, net total and date range "
                    "for each, the revenue months held, the snapshot date, "
                    "and a live comparison with the portal that says "
                    "whether the payments or the revenue are behind. "
                    "Also states what the data leaves out (payroll, Permanent "
                    "Fund Dividends, state corporations). " + scope
                ),
                input_schema={"type": "object", "properties": {}},
                output_schema=self._output_schema({"live": {"type": "object"}}),
                annotations={"readOnlyHint": True, "openWorldHint": True},
            ),
            ToolDefinition(
                name="spending_stats",
                title="Checkbook Alaska: totals and breakdowns",
                description=(
                    "THE WORKHORSE for 'how much' questions: row count and net "
                    "total over the matching payments, optionally grouped by "
                    "up to 3 of fiscal_year, month, year_month, department, "
                    "division, expense_category, expense_type, fund, "
                    "fund_name, vendor, vendor_state, payment_method. Example "
                    "-- spending by department in FY2027: "
                    "spending_stats(group_by=['department'], fiscal_year=2027). "
                    "stat_type adds avg, min, max or median of the row "
                    f"amounts. {net} {scope}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "group_by": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "enum": list(GROUP_EXPRESSIONS),
                            },
                            "description": "Up to 3 fields. Omit for one overall total.",
                        },
                        "stat_type": {
                            "type": "string",
                            "enum": list(STAT_TYPES),
                            "default": "sum",
                            "description": "Row count and net total are always returned; avg/min/max/median add that statistic of the row amounts and rank by it.",
                        },
                        "order": {
                            "type": "string",
                            "enum": ["value", "group"],
                            "default": "value",
                            "description": "'value' ranks largest first; 'group' sorts by group name (use for month or year_month).",
                        },
                        "limit": {
                            "type": "integer",
                            "default": 50,
                            "description": f"Groups to return, 1-{self.MAX_GROUPS}.",
                        },
                        **row_filters,
                    },
                },
                output_schema=self._output_schema(
                    {
                        "total_matching": total_matching,
                        "group_by": {"type": "array", "items": {"type": "string"}},
                        "stat_type": {"type": "string"},
                        "total_groups": {"type": "integer"},
                        "groups": {"type": "array", "items": {"type": "object"}},
                    }
                ),
                annotations=annotations,
            ),
            ToolDefinition(
                name="search_by_vendor",
                title="Checkbook Alaska: find a vendor",
                description=(
                    "Who was paid: case-insensitive substring search of vendor "
                    "names. Every distinct spelling is listed SEPARATELY with "
                    "its own rows and net total, because names are "
                    "unnormalized and a search word also matches unrelated "
                    "entities. Example -- search_by_vendor(name='anchorage') "
                    "returns 'Municipality Of Anchorage', 'Municpality Of "
                    "Anchorage', 'Anchorage School District' and others as "
                    f"separate rows. {net} {scope}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Substring of the vendor name, at least 2 characters.",
                        },
                        "limit": {
                            "type": "integer",
                            "default": 25,
                            "description": f"Vendor names to return, largest first, 1-{self.MAX_VENDORS}.",
                        },
                        **common,
                    },
                    "required": ["name"],
                },
                output_schema=self._output_schema(
                    {"total_matching": total_matching, "vendors": vendor_items}
                ),
                annotations=annotations,
            ),
            ToolDefinition(
                name="top_vendors",
                title="Checkbook Alaska: largest payees",
                description=(
                    "Ranking of vendor names by net total, with optional "
                    "fiscal year, department, division, category and fund "
                    "filters. Rows marked AGGREGATE (e.g. 'Miscellaneous "
                    "Benefits') are pooled confidential payments, not a "
                    "payee: never report one as the top vendor; set "
                    "exclude_aggregates=true to rank real payees only. "
                    f"{net} {scope}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "default": 10,
                            "description": f"Vendors to return, 1-{self.MAX_VENDORS}.",
                        },
                        "exclude_aggregates": {
                            "type": "boolean",
                            "default": False,
                            "description": "Leave pooled aggregate rows out of the ranking. Shares stay relative to the full total.",
                        },
                        **common,
                    },
                },
                output_schema=self._output_schema(
                    {"total_matching": total_matching, "vendors": vendor_items}
                ),
                annotations=annotations,
            ),
            ToolDefinition(
                name="get_line_items",
                title="Checkbook Alaska: payment rows",
                description=(
                    "Individual payment rows matching the filters, newest "
                    "first by default. The first line is TOTAL MATCHING (the "
                    "full count and net total); the rows are a sample of it, "
                    "so never sum them yourself -- use spending_stats. Some "
                    "payees are private individuals: report what the question "
                    f"needs and no more. {net} {scope}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {**row_filters, **row_shape},
                },
                output_schema=rows_schema,
                annotations=annotations,
            ),
            ToolDefinition(
                name="list_field_values",
                title="Checkbook Alaska: values of a field",
                description=(
                    "The distinct values of one field with row count and net "
                    "total for each: how to find the exact department, "
                    "division, expense category, expense type or fund name "
                    "before filtering on it. Example -- "
                    "list_field_values(field='expense_category'). " + scope
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "field": {"type": "string", "enum": list(self.VALUE_FIELDS)},
                        "contains": {
                            "type": "string",
                            "description": "Only values containing this text (case ignored).",
                        },
                        "fiscal_year": fy,
                        "department": common["department"],
                        "order": {
                            "type": "string",
                            "enum": ["total", "count", "value"],
                            "default": "total",
                        },
                        "limit": {
                            "type": "integer",
                            "default": 100,
                            "description": f"Values to return, 1-{self.MAX_VALUES}.",
                        },
                    },
                    "required": ["field"],
                },
                output_schema=self._output_schema(
                    {
                        "field": {"type": "string"},
                        "total_values": {"type": "integer"},
                        "values": {"type": "array", "items": {"type": "object"}},
                    }
                ),
                annotations=annotations,
            ),
            ToolDefinition(
                name="query_checkbook",
                title="Checkbook Alaska: custom filter",
                description=(
                    "ESCAPE HATCH, for a filter the other tools cannot "
                    "express: one SQL WHERE expression over the payment "
                    "fields, e.g. \"vendor LIKE '%Union%' AND amount > "
                    "100000\" or \"description LIKE '%copier%' AND "
                    'fiscal_year = 2027". Returns matching rows plus TOTAL '
                    "MATCHING. Text is quoted with single quotes; LIKE "
                    "ignores case. No subqueries, no second statement. A "
                    "fiscal year absent from the snapshot simply matches "
                    f"nothing here: check data_status first. Fields: "
                    f"{field_names}. {net} {scope}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "where": {
                            "type": "string",
                            "description": "A WHERE expression (without the word WHERE).",
                        },
                        **row_shape,
                    },
                    "required": ["where"],
                },
                output_schema=rows_schema,
                annotations=annotations,
            ),
            ToolDefinition(
                name="revenue_stats",
                title="Checkbook Alaska: revenue by fund and source",
                description=(
                    "What the State took in, from Checkbook Alaska's Revenue "
                    "Data Detail: monthly net revenue by fund, department and "
                    "revenue source, optionally grouped by up to 3 of "
                    f"{', '.join(REVENUE_GROUP_EXPRESSIONS)}. Example -- "
                    "revenue by source in FY2027: "
                    "revenue_stats(group_by=['revenue_source'], "
                    "fiscal_year=2027). This is revenue as booked to each "
                    "fund, NOT total state revenue: transfers between funds "
                    "can count twice, and the largest source, 'FUND ONLY', "
                    "names no source at all. Monthly totals only, no "
                    "individual receipts or payers. "
                    f"Revenue held: {revenue_held}. A fiscal year not held "
                    "is NOT PUBLISHED HERE, which is not zero revenue."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "group_by": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "enum": list(REVENUE_GROUP_EXPRESSIONS),
                            },
                            "description": "Up to 3 fields. Omit for one overall total.",
                        },
                        "fiscal_year": {
                            **fy,
                            "description": (
                                "State fiscal year, e.g. 2027. Revenue held: "
                                f"{revenue_held}. Omit for every year held."
                            ),
                        },
                        "month": common["month"],
                        "department": dim(
                            "Department the revenue is booked to, named "
                            "without 'Department of' (that prefix is also "
                            "accepted)",
                            "Revenue",
                        ),
                        "fund_name": dim("Fund name", "General Fund"),
                        "fund": common["fund"],
                        "revenue_source": dim("Revenue source", "Federal Receipts"),
                        "exclude_fund_only": {
                            "type": "boolean",
                            "default": False,
                            "description": "Leave out 'FUND ONLY' rows (revenue with no source named).",
                        },
                        "order": {
                            "type": "string",
                            "enum": ["value", "group"],
                            "default": "value",
                            "description": "'value' ranks largest first; 'group' sorts by group name (use for month or year_month).",
                        },
                        "limit": {
                            "type": "integer",
                            "default": 50,
                            "description": f"Groups to return, 1-{self.MAX_GROUPS}.",
                        },
                    },
                },
                output_schema=self._output_schema(
                    {
                        "total_matching": {
                            "type": "object",
                            "properties": {
                                "rows": {"type": "integer"},
                                "net_total": {"type": "number"},
                                "fund_only_net_total": {"type": "number"},
                            },
                        },
                        "group_by": {"type": "array", "items": {"type": "string"}},
                        "total_groups": {"type": "integer"},
                        "groups": {"type": "array", "items": {"type": "object"}},
                    }
                ),
                annotations=annotations,
            ),
        ]

    async def execute_tool(
        self, tool_name: str, arguments: Dict[str, Any]
    ) -> ToolResult:
        handlers: Dict[str, Any] = {
            "data_status": self._data_status,
            "spending_stats": self._spending_stats,
            "search_by_vendor": self._search_by_vendor,
            "top_vendors": self._top_vendors,
            "get_line_items": self._get_line_items,
            "list_field_values": self._list_field_values,
            "query_checkbook": self._query_checkbook,
            "revenue_stats": self._revenue_stats,
        }
        handler = handlers.get(tool_name)
        if handler is None:
            return ToolResult(
                content=[], success=False, error_message=f"Unknown tool: {tool_name}"
            )
        if self.plugin_config is not None:
            self._deadline = time.monotonic() + float(self.plugin_config.timeout)
        try:
            try:
                text, structured = await handler(arguments or {})
            except _YearNotHeld as missing:
                # An answer, not an error: the caller must be able to
                # tell "not published here" from "nothing was spent".
                text, structured = self._year_not_held(missing.year, missing.dataset)
            return ToolResult(
                content=[{"type": "text", "text": text}],
                success=True,
                structured_content=structured,
            )
        except ToolInputError as e:
            logger.warning(
                f"Invalid arguments for tool {tool_name}: {e}",
                extra={"tool_name": tool_name, "error_type": type(e).__name__},
            )
            return ToolResult(
                content=[],
                success=False,
                error_message=str(e) or "Invalid tool arguments",
            )
        except Exception as e:
            logger.error(f"Error executing tool {tool_name}: {e}", exc_info=True)
            return ToolResult(
                content=[],
                success=False,
                error_message=str(e) or "Tool execution failed",
            )
        finally:
            self._deadline = None
