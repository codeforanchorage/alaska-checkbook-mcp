"""Acceptance checks against the real snapshot, when it has been built.

Skipped on a fresh clone and in CI, where ``data/`` does not exist. Nothing
here is pinned to a dollar figure: the snapshot is rebuilt monthly, so each
check compares the tools with the snapshot's own recorded totals.
"""

import asyncio
import json
from pathlib import Path

import pytest

from plugins.alaska_checkbook import snapshot
from plugins.alaska_checkbook.plugin import AlaskaCheckbookPlugin

SNAPSHOT = Path(__file__).resolve().parent.parent / "data" / "alaska_checkbook.sqlite"

pytestmark = pytest.mark.skipif(
    not SNAPSHOT.exists(), reason="snapshot not built (fresh clone / CI)"
)


@pytest.fixture(scope="module")
def real():
    plugin = AlaskaCheckbookPlugin({"enabled": True, "snapshot_path": str(SNAPSHOT)})
    assert asyncio.run(plugin.initialize())

    def call(tool, **arguments):
        result = asyncio.run(plugin.execute_tool(tool, arguments))
        assert result.success, result.error_message
        return result

    call.plugin = plugin
    yield call
    asyncio.run(plugin.shutdown())


def test_snapshot_is_internally_consistent():
    conn = snapshot.connect_ro(SNAPSHOT)
    snapshot.verify(conn)
    info = snapshot.read_meta(conn)["info"]
    rows, cents = conn.execute(
        "SELECT COUNT(*), SUM(amount_cents) FROM payments WHERE fiscal_year IN "
        f"({info['upstream_fiscal_years']})"
    ).fetchone()
    conn.close()
    # Row count and net total equal upstream's at build time.
    assert rows == int(info["upstream_count"])
    assert cents == int(info["upstream_total_cents"])


def test_no_private_vendor_fields():
    conn = snapshot.connect_ro(SNAPSHOT)
    columns = [r[1] for r in conn.execute("PRAGMA table_info(payments)")]
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master")]
    conn.close()
    banned = ("alias", "address", "street", "phone", "zip", "email")
    assert not [c for c in columns if any(b in c for b in banned)]
    assert not [t for t in tables if "vendor" in t and "ix_" not in t]


def test_departments_sum_to_each_year_total(real):
    for year in real.plugin.meta["years"]:
        data = real(
            "spending_stats",
            group_by=["department"],
            fiscal_year=year["fiscal_year"],
            limit=200,
        ).structured_content
        assert data["total_matching"]["rows"] == year["row_count"]
        assert round(data["total_matching"]["net_total"] * 100) == year["net_cents"]
        assert sum(g["rows"] for g in data["groups"]) == year["row_count"]
        assert (
            round(sum(round(g["net_total"] * 100) for g in data["groups"]))
            == year["net_cents"]
        )


def test_anchorage_spellings_are_separate(real):
    data = real("search_by_vendor", name="anchorage", limit=100).structured_content
    names = [v["vendor"] for v in data["vendors"]]
    municipality = [
        n for n in names if "of anchorage" in n.lower() and "muni" in n.lower()
    ]
    assert "Municipality Of Anchorage" in names
    assert len(municipality) == len(set(municipality)) >= 1
    assert len(names) == len(set(names))


def test_top_vendors_flags_the_aggregate(real):
    result = real("top_vendors", limit=25)
    flagged = [v for v in result.structured_content["vendors"] if v["is_aggregate"]]
    assert [v["vendor"] for v in flagged] == ["Miscellaneous Benefits"]


def test_union_in_a_like_pattern(real):
    data = real("query_checkbook", where="vendor LIKE '%UNION%'").structured_content
    assert data["total_matching"]["rows"] > 0
    assert all("union" in r["vendor"].lower() for r in data["rows"])


def test_largest_responses_stay_under_the_cap(real):
    cap = real.plugin.MAX_RESPONSE_CHARS
    for tool, arguments in [
        ("get_line_items", {"fields": "*", "limit": 200}),
        (
            "query_checkbook",
            {"where": "description IS NOT NULL", "fields": "*", "limit": 200},
        ),
        (
            "spending_stats",
            {"group_by": ["vendor", "division", "expense_type"], "limit": 200},
        ),
        ("list_field_values", {"field": "vendor", "limit": 500}),
        ("search_by_vendor", {"name": "in", "limit": 100}),
        ("top_vendors", {"limit": 100}),
    ]:
        result = real(tool, **arguments)
        assert len(result.content[0]["text"]) <= cap, tool
        assert len(json.dumps(result.structured_content)) <= 3 * cap, tool


def test_every_tool_answers_quickly(real):
    import time

    start = time.monotonic()
    real("spending_stats", group_by=["vendor"], stat_type="median", limit=200)
    real("spending_stats", group_by=["department", "expense_category", "year_month"])
    real("query_checkbook", where="description LIKE '%maintenance%' AND amount > 1000")
    assert time.monotonic() - start < 5
