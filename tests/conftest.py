"""Shared pytest fixtures.

The plugin tests run against a small synthetic snapshot built by the same
loader (``plugins.alaska_checkbook.snapshot.load_rows``) that builds the
shipped one, so they need neither the network nor the real data file.
"""

import asyncio
import itertools

import pytest

from plugins.alaska_checkbook import snapshot

_ids = itertools.count(1)


def upstream_row(
    date,
    vendor,
    amount,
    department="Department of Administration",
    division="Division of Finance",
    category="Non-Interagency Svcs",
    expense_type="Software Licensing",
    fund=("1004", "General Fund"),
    description="",
    state="AK",
    method="Electronic",
    fy="2026",
):
    """One record shaped like the upstream dataset (upstream column names)."""
    return {
        "fy": fy,
        "period": str(int(date[5:7])),
        "transaction_date": f"{date}T00:00:00.000",
        "dept": "2",
        "department_name": department,
        "division": "DIV",
        "division_name": division,
        "expense_category": category,
        "expense_type": expense_type,
        "description": description,
        "fund": fund[0],
        "fund_name": fund[1],
        "vendor_name": vendor,
        # Present upstream, never loaded: the test for that depends on it.
        "alias_dba": "PMB #550",
        "state": state,
        "issue_date": f"{date}T00:00:00.000",
        "check_number": "123",
        "payment_method": method,
        "payment_status": "Paid",
        "transaction": "AD-01-AD270000073-1",
        "invoice_number": "INV-1",
        "invoice_date": f"{date}T00:00:00.000",
        "amount": amount,
        "expense": "3058",
        "expense_name": expense_type,
        "expense_description": "Standard description",
        ":id": f"row-{next(_ids)}",
    }


DOT = "Department of Transportation and Public Facilities"
DEED = "Department of Education and Early Development"

# FY2027 (July 2026 on), the partial current year.
FY2027_ROWS = [
    (
        "2026-07-01",
        "Miscellaneous Benefits",
        "1713061.25",
        dict(
            expense_type="Retirement Benefits",
            category="Benefits",
            state="",
            fund=("1097", "Group Health & Life Benefits"),
        ),
    ),
    ("2026-07-15", "Municipality Of Anchorage", "29000.00", dict(department=DOT)),
    ("2026-08-03", "Municipality Of Anchorage", "349.99", dict(department=DOT)),
    ("2026-08-04", "Municpality Of Anchorage", "4688.00", {}),
    (
        "2026-08-12",
        "Anchorage School District",
        "28095910.00",
        dict(
            department=DEED,
            category="Grants",
            expense_type="State and Federal Sub-Recipient Pass-Thru Grants",
            fund=("3201", "Public Education Fund"),
        ),
    ),
    (
        "2026-09-02",
        "Colaska Inc",
        "500000.00",
        dict(
            department=DOT,
            category="Structures and Infrastructure",
            expense_type="Highways",
        ),
    ),
    (
        "2026-09-09",
        "Colaska Inc",
        "-12000.50",
        dict(
            department=DOT,
            category="Structures and Infrastructure",
            expense_type="Highways",
        ),
    ),
    (
        "2026-09-20",
        "IBEW Local Union 1547",
        "2500.00",
        dict(description="Training; apprenticeship"),
    ),
    ("2026-10-01", "Credit Union 1", "150.00", dict(method="Check")),
    (
        "2026-10-28",
        "Xerox Corporation",
        "225.17",
        dict(description="Xerox copier maintenance", state="CA"),
    ),
]
# FY2026 (a closed year the portal no longer serves).
FY2026_ROWS = [
    ("2026-01-10", "Colaska Inc", "100000.00", dict(department=DOT, fy="2025")),
    ("2026-06-30", "Xerox Corporation", "300.00", dict(fy="2025")),
]


def revenue_row(year, month, fund, dept, revenue_type, source, amount):
    """One record shaped like the upstream revenue dataset."""
    return {
        "year": year,
        "month": month,
        "fund": fund[0],
        "fund_name": fund[1],
        "dept": dept[0],
        "department_name": dept[1],
        "revenue_type": revenue_type,
        "rev_source_type_name": source,
        "revenue": amount,
    }


GENERAL_FUND = ("1004", "General Fund")
REVENUE_DEPT = ("4", "Revenue")
ADMIN_DEPT = ("2", "Administration")
# FY2027 revenue, July to October 2026 (upstream labels them 2026).
FY2027_REVENUE = [
    revenue_row(
        "2026", "Jul", GENERAL_FUND, REVENUE_DEPT, "FUND", "FUND ONLY", "1000000.00"
    ),
    revenue_row(
        "2026", "Jul", GENERAL_FUND, ADMIN_DEPT, "5002", "Federal Receipts", "250000.50"
    ),
    revenue_row(
        "2026",
        "Aug",
        GENERAL_FUND,
        ("1", "Office of the Governor"),
        "6004",
        "General Fund Receipts",
        "20675.01",
    ),
    revenue_row(
        "2026",
        "Aug",
        ("3380", "PERS DB Pension"),
        REVENUE_DEPT,
        "FUND",
        "FUND ONLY",
        "-400000.00",
    ),
    revenue_row(
        "2026",
        "Sep",
        ("1050", "Permanent Fund Dividend Fund"),
        ADMIN_DEPT,
        "FUND",
        "FUND ONLY",
        "300000.00",
    ),
    revenue_row(
        "2026", "Oct", GENERAL_FUND, ADMIN_DEPT, "5002", "Federal Receipts", "49999.49"
    ),
]
FY2027_REVENUE_NET = 1220675.00
FY2027_FUND_ONLY_NET = 900000.00


def build_rows(specs):
    return [upstream_row(d, v, a, **kw) for d, v, a, kw in specs]


def build_db(path, specs=None, **kwargs):
    conn = snapshot.connect_rw(path)
    try:
        snapshot.load_rows(
            conn,
            build_rows(specs if specs is not None else FY2026_ROWS + FY2027_ROWS),
            pulled_at="2026-11-29T17:00:00Z",
            **kwargs,
        )
    finally:
        # The refusal tests expect load_rows to raise.
        conn.close()
    return path


@pytest.fixture
def db_path(tmp_path):
    # The archive is built the way it grows in production: the closed
    # year first, then the current one.
    path = tmp_path / "checkbook.sqlite"
    build_db(path, FY2026_ROWS)
    build_db(
        path,
        FY2027_ROWS,
        upstream={
            "count": len(FY2027_ROWS),
            "total_cents": 3033388391,
            "last_modified": "Mon, 09 Nov 2026 19:35:29 GMT",
        },
    )
    conn = snapshot.connect_rw(path)
    try:
        snapshot.load_revenue(
            conn,
            FY2027_REVENUE,
            pulled_at="2026-11-29T17:00:00Z",
            upstream={
                "count": len(FY2027_REVENUE),
                "total_cents": 122067500,
                "last_modified": "Mon, 09 Nov 2026 19:30:00 GMT",
            },
        )
    finally:
        conn.close()
    return path


@pytest.fixture(autouse=True)
def reset_live_check():
    """data_status caches its live comparison at module level so a warm
    Lambda container asks the portal once; tests must not share it."""
    from plugins.alaska_checkbook import plugin as checkbook

    checkbook._LIVE_CHECK.clear()
    yield
    checkbook._LIVE_CHECK.clear()


@pytest.fixture
def plugin(db_path):
    from plugins.alaska_checkbook.plugin import AlaskaCheckbookPlugin

    instance = AlaskaCheckbookPlugin({"enabled": True, "snapshot_path": str(db_path)})
    assert asyncio.run(instance.initialize())

    async def no_network():
        raise RuntimeError("tests must stub the live check")

    instance._fetch_upstream_totals = no_network
    yield instance
    asyncio.run(instance.shutdown())


@pytest.fixture
def call(plugin):
    """Call a tool and return its ToolResult."""

    def _call(tool, **arguments):
        return asyncio.run(plugin.execute_tool(tool, arguments))

    return _call


@pytest.fixture(autouse=True)
def reset_http_handler_globals():
    """``server.http_handler`` keeps its PluginManager and MCPServer as
    module globals so a warm Lambda can reuse them; restore them around
    every test so nothing a test installs leaks into the next."""
    from server import http_handler

    saved_plugin_manager = http_handler._plugin_manager
    saved_mcp_server = http_handler._mcp_server
    try:
        yield
    finally:
        http_handler._plugin_manager = saved_plugin_manager
        http_handler._mcp_server = saved_mcp_server
