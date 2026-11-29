"""Input validators for the Checkbook Alaska escape-hatch query tool.

Carried over from the Anchorage Open Checkbook server and adapted to a
local SQLite snapshot. The design is the same: reject injection SHAPES
(``UNION ... SELECT``, ``INSERT INTO``, ...) found outside string
literals, never bare keywords. ``vendor LIKE '%UNION%'`` and
``vendor = 'Credit Union 1'`` are ordinary questions about payees and
must not be refused.

This validator is the readable first line, not the only one. The query
also runs on a read-only connection, under a SQLite authorizer that
allows reading the ``payments`` table and a short list of functions and
nothing else (see ``AlaskaCheckbookPlugin._run_guarded``).

Every rejection here is caller input by construction, so each raises
ToolInputError: a refused clause logs as a warning, not a server fault.
"""

import difflib
import re
from typing import Iterable, Optional

from core.interfaces import ToolInputError


class CheckbookWhereValidator:
    """Validates a raw WHERE clause for the escape-hatch tool."""

    INJECTION_SHAPES = [
        (r"\bUNION\s+(ALL\s+)?SELECT\b", "UNION ... SELECT"),
        (r"\bSELECT\b", "SELECT (subqueries are not allowed)"),
        (r"\bINSERT\s+INTO\b", "INSERT INTO"),
        (r"\bUPDATE\s+\w+\s+SET\b", "UPDATE ... SET"),
        (r"\bDELETE\s+FROM\b", "DELETE FROM"),
        (r"\bDROP\s+(TABLE|VIEW|INDEX|TRIGGER)\b", "DROP"),
        (r"\bALTER\s+TABLE\b", "ALTER TABLE"),
        (r"\bCREATE\s+(TABLE|VIEW|INDEX|TRIGGER|VIRTUAL)\b", "CREATE"),
        (r"\bATTACH\b", "ATTACH"),
        (r"\bDETACH\b", "DETACH"),
        (r"\bPRAGMA\b", "PRAGMA"),
        (r"\bVACUUM\b", "VACUUM"),
        (r"\bREPLACE\s+INTO\b", "REPLACE INTO"),
    ]

    # No use in a single WHERE clause. Scanned on the literal-masked
    # copy, so quoted data never trips them. Double quotes, backticks
    # and brackets are SQLite's identifier quoting: refusing them keeps
    # every identifier a bare word the schema check can read.
    FORBIDDEN_SUBSTRINGS = [";", "--", "/*", "*/", '"', "`", "[", "]"]

    MAX_LENGTH = 2000

    @staticmethod
    def _mask_string_literals(where: str) -> str:
        """Blank out the contents of '...' literals so the scan only sees
        SQL, never quoted data ('Credit Union 1', 'SMITH; JONES').

        Handles the '' escape. Raises on an unbalanced quote.
        """
        out = []
        i, n = 0, len(where)
        in_str = False
        while i < n:
            c = where[i]
            if not in_str:
                out.append(c)
                if c == "'":
                    in_str = True
                i += 1
            elif c == "'":
                if i + 1 < n and where[i + 1] == "'":
                    i += 2
                    continue
                in_str = False
                out.append(c)
                i += 1
            else:
                i += 1
        if in_str:
            raise ToolInputError("Unbalanced quote in WHERE clause")
        return "".join(out)

    @classmethod
    def validate(cls, where: str) -> str:
        """Return the clause if it is a plain filter expression."""
        if not where or not where.strip():
            raise ToolInputError(
                "where is required: a filter expression such as "
                "\"vendor LIKE '%Union%' AND amount > 100000\"."
            )
        where = where.strip()
        if len(where) > cls.MAX_LENGTH:
            raise ToolInputError(
                f"WHERE clause exceeds max length ({cls.MAX_LENGTH} chars)"
            )

        masked = cls._mask_string_literals(where)

        # The clause is wrapped as `(<clause>)`; a clause that closes
        # below depth zero would end that wrapper early.
        depth = 0
        for ch in masked:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    break
        if depth != 0:
            raise ToolInputError("Unbalanced parentheses in WHERE clause")

        for bad in cls.FORBIDDEN_SUBSTRINGS:
            if bad in masked:
                raise ToolInputError(
                    f"Forbidden character sequence {bad!r} in WHERE clause "
                    f"(outside string literals). Only one filter expression "
                    f"is allowed; quote text values with single quotes."
                )

        for pattern, shape in cls.INJECTION_SHAPES:
            if re.search(pattern, masked, re.IGNORECASE):
                raise ToolInputError(
                    f"SQL statement shape '{shape}' detected in WHERE "
                    f"clause. Only filter expressions are allowed. Data "
                    f"VALUES containing SQL-looking words are fine when "
                    f"quoted: vendor LIKE '%Union%' is a valid clause."
                )
        return where

    # Words that are syntax or allowed functions, not field references.
    SQL_RESERVED = frozenset(
        {
            "AND",
            "OR",
            "NOT",
            "BETWEEN",
            "IN",
            "LIKE",
            "GLOB",
            "ESCAPE",
            "IS",
            "NULL",
            "CASE",
            "WHEN",
            "THEN",
            "ELSE",
            "END",
            "UPPER",
            "LOWER",
            "TRIM",
            "LTRIM",
            "RTRIM",
            "LENGTH",
            "SUBSTR",
            "INSTR",
            "REPLACE",
            "COALESCE",
            "IFNULL",
            "NULLIF",
            "CAST",
            "AS",
            "INTEGER",
            "REAL",
            "TEXT",
            "ABS",
            "ROUND",
            "STRFTIME",
            "DATE",
            "COLLATE",
            "NOCASE",
        }
    )

    # The portal's and the upstream dataset's names for fields this
    # server names differently: a caller who has seen the portal will
    # reach for these.
    UPSTREAM_NAMES = {
        "vendor_name": "vendor",
        "department_name": "department",
        "org1": "department",
        "division_name": "division",
        "org2": "division",
        "org3": "expense_category",
        "transaction_date": "payment_date",
        "date": "payment_date",
        "state": "vendor_state",
        "transaction": "transaction_id",
        "fy": "fiscal_year",
        "year": "fiscal_year",
        "period": "month",
        "expense": "expense_code",
    }

    _STRING_LITERAL_RE = re.compile(r"'(?:[^']|'')*'")
    _NUM_LITERAL_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
    _IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")

    @classmethod
    def validate_against_schema(
        cls,
        where: str,
        allowed_fields: Iterable[str],
        schema_hint: str = "",
    ) -> None:
        """Every bare word must be a field, a keyword or an allowed function.

        Catches a mistyped field with a did-you-mean before SQLite
        answers 'no such column'.
        """
        allowed_set = {f for f in allowed_fields if f}
        no_strings = cls._STRING_LITERAL_RE.sub("", where)
        no_numbers = cls._NUM_LITERAL_RE.sub("", no_strings)
        candidates = {
            c
            for c in cls._IDENT_RE.findall(no_numbers)
            if c.upper() not in cls.SQL_RESERVED
        }
        unknown = sorted(c for c in candidates if c not in allowed_set)
        if not unknown:
            return
        sorted_allowed = sorted(allowed_set)
        parts = []
        for u in unknown:
            renamed = cls.UPSTREAM_NAMES.get(u.lower())
            close = (
                [renamed]
                if renamed
                else difflib.get_close_matches(
                    u.lower(), sorted_allowed, n=1, cutoff=0.6
                )
            )
            if close:
                parts.append(f"Field {u!r} not found -- did you mean {close[0]!r}?")
            else:
                parts.append(f"Field {u!r} not found.")
        parts.append(schema_hint or f"Fields: {', '.join(sorted_allowed)}.")
        raise ToolInputError(" ".join(parts))


class FieldListValidator:
    """A comma-separated list of field names (``fields`` argument)."""

    _IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

    @classmethod
    def validate(cls, value: Optional[str], allowed: Iterable[str]) -> list:
        allowed_list = sorted(allowed)
        parts = [p.strip() for p in str(value).split(",") if p.strip()]
        if not parts:
            raise ToolInputError("fields is empty")
        for part in parts:
            if not cls._IDENT.match(part) or part not in allowed_list:
                close = difflib.get_close_matches(part.lower(), allowed_list, n=1)
                hint = f" Did you mean {close[0]!r}?" if close else ""
                raise ToolInputError(
                    f"Unknown field {part!r}.{hint} Fields: {', '.join(allowed_list)}."
                )
        return list(dict.fromkeys(parts))


class OrderByValidator:
    """One or more comma-separated ``<field>[ ASC|DESC]`` entries."""

    _ENTRY = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\s+(ASC|DESC))?$", re.IGNORECASE)
    MAX_FIELDS = 5

    @classmethod
    def validate(cls, order_by: str, allowed: Iterable[str]) -> str:
        allowed_list = sorted(allowed)
        parts = [p.strip() for p in str(order_by).split(",") if p.strip()]
        if not parts or len(parts) > cls.MAX_FIELDS:
            raise ToolInputError(
                f"order_by takes 1 to {cls.MAX_FIELDS} entries such as "
                f"'amount DESC' or 'payment_date, vendor'."
            )
        out = []
        for part in parts:
            match = cls._ENTRY.match(part)
            if not match:
                raise ToolInputError(f"Invalid order_by entry: {part!r}")
            name, direction = match.group(1), (match.group(2) or "ASC").upper()
            if name not in allowed_list:
                close = difflib.get_close_matches(name.lower(), allowed_list, n=1)
                hint = f" Did you mean {close[0]!r}?" if close else ""
                raise ToolInputError(f"Unknown order_by field {name!r}.{hint}")
            out.append(f"{name} {direction}")
        return ", ".join(out)
