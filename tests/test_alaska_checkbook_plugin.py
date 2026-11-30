"""Tool behaviour, against the synthetic snapshot in conftest.py.

The acceptance list in the work order maps to: TestTotals (department
totals sum to the year), TestVendors (spellings separate, aggregates
flagged), TestYearNotHeld, TestRawWhere, TestDataStatus and TestLimits.
"""

import asyncio
import json
import time

import jsonschema
import pytest

from plugins.alaska_checkbook import plugin as checkbook
from tests.conftest import FY2027_FUND_ONLY_NET, FY2027_REVENUE_NET, build_db

FY2027_NET = 30333883.91
FY2026_NET = 100300.00


def text_of(result):
    assert result.success, result.error_message
    return result.content[0]["text"]


def codes(result):
    return [c["code"] for c in result.structured_content["caveats"]]


class TestTotals:
    def test_departments_sum_to_the_year_total(self, call):
        result = call("spending_stats", group_by=["department"], fiscal_year=2027)
        data = result.structured_content
        assert data["total_matching"] == {"rows": 10, "net_total": FY2027_NET}
        assert round(sum(g["net_total"] for g in data["groups"]), 2) == FY2027_NET
        assert sum(g["rows"] for g in data["groups"]) == 10

    def test_total_matching_is_the_first_line(self, call):
        text = text_of(call("spending_stats", fiscal_year=2027))
        assert text.startswith("TOTAL MATCHING: 10 rows, net $30,333,883.91")

    def test_totals_are_net_and_say_so(self, call):
        result = call("spending_stats", vendor="colaska inc", fiscal_year=2027)
        assert result.structured_content["total_matching"]["net_total"] == 487999.50
        assert "NET_OF_REFUNDS" in codes(result)

    def test_partial_year_is_always_flagged(self, call):
        result = call("spending_stats", fiscal_year=2027)
        assert "PARTIAL_YEAR" in codes(result)
        assert "through 2026-10-28" in text_of(result)

    def test_a_complete_year_is_not_called_partial(self, call):
        assert "PARTIAL_YEAR" not in codes(call("spending_stats", fiscal_year=2026))

    @pytest.mark.parametrize(
        "year, last_day",
        [
            (2026, "2026-06-30"),  # Tuesday
            (2029, "2029-06-29"),  # June 30 is a Saturday
            (2030, "2030-06-28"),  # June 30 is a Sunday
        ],
    )
    def test_the_last_payment_day_skips_a_weekend(self, year, last_day):
        assert checkbook.AlaskaCheckbookPlugin._last_payment_day(year) == last_day

    @pytest.mark.parametrize(
        "max_date, partial",
        [("2030-06-28", False), ("2030-06-27", True), ("2029-06-29", False)],
    )
    def test_a_year_ending_on_a_weekend_is_complete_on_its_friday(
        self, plugin, max_date, partial
    ):
        year = int(max_date[:4])
        plugin.meta["years"] = [{"fiscal_year": year, "max_date": max_date}]
        assert plugin._is_partial(year) is partial

    def test_no_year_filter_says_years_are_combined(self, call):
        result = call("spending_stats")
        assert "ALL_YEARS_COMBINED" in codes(result)
        assert result.structured_content["total_matching"]["rows"] == 12

    def test_median(self, call):
        result = call("spending_stats", stat_type="median", vendor_contains="anchorage")
        # 349.99, 4688.00, 29000.00, 28095910.00 -> (4688 + 29000) / 2
        assert result.structured_content["groups"][0]["median_amount"] == 16844.0

    def test_month_groups_sort_in_calendar_order(self, call):
        result = call(
            "spending_stats", group_by=["month"], fiscal_year=2027, order="group"
        )
        months = [g["month"] for g in result.structured_content["groups"]]
        assert months == [7, 8, 9, 10]
        assert "07 Jul" in text_of(result)

    def test_fund_is_shown_with_its_name(self, call):
        result = call("spending_stats", group_by=["fund"], fiscal_year=2027)
        biggest = max(result.structured_content["groups"], key=lambda g: g["rows"])
        assert (biggest["fund"], biggest["fund_name"]) == ("1004", "General Fund")

    def test_truncated_groups_are_announced(self, call):
        result = call("spending_stats", group_by=["vendor"], limit=2)
        assert "TRUNCATED" in codes(result)
        assert result.structured_content["total_groups"] == 8


class TestFilters:
    def test_substring_of_a_department_resolves_to_the_real_name(self, call):
        result = call("spending_stats", department="transportation")
        assert result.structured_content["filters"]["department"] == (
            "Department of Transportation and Public Facilities"
        )

    def test_substring_matching_several_values_is_flagged(self, call):
        result = call("spending_stats", department="department of")
        assert "SUBSTRING_MATCH" in codes(result)

    def test_unknown_value_gets_did_you_mean(self, call):
        result = call("spending_stats", expense_category="Grantz")
        assert not result.success
        assert "Did you mean 'Grants'" in result.error_message

    def test_unknown_vendor_points_to_the_search_tool(self, call):
        result = call("spending_stats", vendor="Colaska")
        assert not result.success
        assert "'Colaska Inc'" in result.error_message
        assert "search_by_vendor" in result.error_message

    def test_unknown_group_by_field(self, call):
        result = call("spending_stats", group_by=["departmnt"])
        assert "Did you mean 'department'" in result.error_message

    @pytest.mark.parametrize(
        "arguments",
        [
            {"month": 13},
            {"date_from": "July 2026"},
            {"fiscal_year": "last year"},
            {"limit": "many"},
            {"min_amount": "lots"},
            {"stat_type": "mode"},
        ],
    )
    def test_bad_arguments_are_caller_errors(self, call, arguments, caplog):
        result = call("spending_stats", **arguments)
        assert not result.success and result.error_message
        assert not [r for r in caplog.records if r.exc_info]

    def test_like_wildcards_in_a_search_are_literal(self, call):
        result = call("search_by_vendor", name="100%")
        assert result.structured_content["total_matching"]["vendors"] == 0


class TestVendors:
    def test_anchorage_spellings_are_listed_separately(self, call):
        result = call("search_by_vendor", name="anchorage")
        vendors = {v["vendor"]: v for v in result.structured_content["vendors"]}
        assert vendors["Municipality Of Anchorage"]["net_total"] == 29349.99
        assert vendors["Municipality Of Anchorage"]["rows"] == 2
        assert vendors["Municpality Of Anchorage"]["net_total"] == 4688.00
        assert "Anchorage School District" in vendors
        assert "VENDOR_SPELLING_VARIANTS" in codes(result)

    def test_top_vendors_flags_the_aggregate(self, call):
        result = call("top_vendors", fiscal_year=2027)
        flagged = [v for v in result.structured_content["vendors"] if v["is_aggregate"]]
        assert [v["vendor"] for v in flagged] == ["Miscellaneous Benefits"]
        assert "AGGREGATE_VENDOR" in codes(result)
        assert "Miscellaneous Benefits [AGGREGATE, not a payee]" in text_of(result)

    def test_excluding_aggregates_keeps_shares_of_the_full_total(self, call):
        result = call("top_vendors", fiscal_year=2027, exclude_aggregates=True)
        data = result.structured_content
        assert not [v for v in data["vendors"] if v["is_aggregate"]]
        assert data["total_matching"]["net_total"] == FY2027_NET
        top = data["vendors"][0]
        assert top["vendor"] == "Anchorage School District"
        assert top["share_of_net"] == round(28095910.00 / FY2027_NET, 6)

    def test_excluding_aggregates_counts_only_the_names_ranked(self, call):
        every = call("top_vendors", fiscal_year=2027).structured_content
        ranked = call(
            "top_vendors", fiscal_year=2027, exclude_aggregates=True
        ).structured_content
        assert ranked["total_matching"]["vendors"] == (
            every["total_matching"]["vendors"] - 1
        )
        assert ranked["total_matching"]["rows"] == every["total_matching"]["rows"]

    @pytest.mark.parametrize("exclude", [False, True])
    def test_top_vendors_reads_the_payments_twice(self, plugin, call, exclude):
        """One pass for the totals, one for the ranking: no repeated scan."""
        statements = []
        plugin.conn.set_trace_callback(statements.append)
        try:
            assert call(
                "top_vendors", fiscal_year=2027, exclude_aggregates=exclude
            ).success
        finally:
            plugin.conn.set_trace_callback(None)
        assert len([s for s in statements if "FROM payments" in s]) == 2

    def test_aggregate_is_flagged_in_a_vendor_grouping(self, call):
        result = call("spending_stats", group_by=["vendor"], fiscal_year=2027)
        assert "AGGREGATE_VENDOR" in codes(result)

    def test_search_needs_a_name(self, call):
        assert not call("search_by_vendor", name="a").success


class TestYearNotHeld:
    @pytest.mark.parametrize(
        "tool, arguments",
        [
            ("spending_stats", {"group_by": ["department"]}),
            ("top_vendors", {}),
            ("search_by_vendor", {"name": "anchorage"}),
            ("get_line_items", {}),
            ("list_field_values", {"field": "department"}),
        ],
    )
    def test_says_not_published_never_a_bare_zero(self, call, tool, arguments):
        result = call(tool, fiscal_year=2025, **arguments)
        text = text_of(result)
        assert text.startswith("FY2025 IS NOT PUBLISHED HERE")
        assert "not zero spending" in text
        assert "TOTAL MATCHING" not in text
        data = result.structured_content
        assert data["status"] == "year_not_published"
        assert "total_matching" not in data and "groups" not in data
        assert codes(result) == ["YEAR_NOT_PUBLISHED"]

    @pytest.mark.parametrize("spelling", [2027, "2027", "FY2027", "fy27"])
    def test_held_year_spellings(self, call, spelling):
        result = call("spending_stats", fiscal_year=spelling)
        assert result.structured_content["filters"]["fiscal_year"] == 2027

    def test_no_match_in_a_held_year_is_a_different_message(self, call):
        result = call("spending_stats", vendor_contains="zzzz", fiscal_year=2027)
        assert result.structured_content["status"] == "ok"
        assert "NO_ROWS_MATCHED" in codes(result)


class TestRawWhere:
    def test_like_pattern_containing_union_works(self, call):
        result = call("query_checkbook", where="vendor LIKE '%UNION%'")
        vendors = {r["vendor"] for r in result.structured_content["rows"]}
        assert vendors == {"IBEW Local Union 1547", "Credit Union 1"}

    def test_semicolon_inside_a_quoted_value_is_data(self, call):
        result = call(
            "query_checkbook", where="description = 'Training; apprenticeship'"
        )
        assert result.structured_content["total_matching"]["rows"] == 1

    @pytest.mark.parametrize(
        "where",
        [
            "1=1; DROP TABLE payments",
            "1=1; SELECT 1",
            "amount > 0 -- comment",
            "vendor = 'x' UNION SELECT name, 1 FROM sqlite_master",
            "amount > (SELECT 1)",
            "1=1) OR (1=1",
            "vendor = 'unterminated",
            "row_id IN (SELECT row_id FROM snapshot_info)",
            '"vendor" = 1',
            "",
        ],
    )
    def test_statements_and_subqueries_are_refused(self, call, where):
        result = call("query_checkbook", where=where)
        assert not result.success

    @pytest.mark.parametrize(
        "where",
        [
            "load_extension('x') IS NULL",
            "randomblob(1000000000) IS NULL",
            "sqlite_version() = '3'",
            "hex(vendor) = '00'",
        ],
    )
    def test_the_authorizer_denies_functions_off_the_list(self, plugin, where):
        """Even past the validator, only listed functions compile."""
        with pytest.raises(checkbook.ToolInputError, match="refused by the database"):
            plugin._run_guarded(f"SELECT COUNT(*) FROM payments WHERE ({where})")

    @pytest.mark.parametrize("table", ["snapshot_info", "sqlite_master", "revenue"])
    def test_the_authorizer_denies_other_tables(self, plugin, table):
        with pytest.raises(checkbook.ToolInputError):
            plugin._run_guarded(f"SELECT COUNT(*) FROM {table}")

    def test_the_authorizer_is_removed_afterwards(self, plugin, call):
        call("query_checkbook", where="amount > 0")
        assert plugin._q("SELECT COUNT(*) FROM snapshot_info")[0][0] > 0

    def test_unknown_field_gets_did_you_mean(self, call):
        result = call("query_checkbook", where="vendor_name = 'x'")
        assert "did you mean 'vendor'" in result.error_message

    def test_functions_on_the_list_work(self, call):
        result = call(
            "query_checkbook",
            where="upper(vendor) = 'COLASKA INC' AND abs(amount) > 20000",
        )
        assert result.structured_content["total_matching"]["rows"] == 2


class TestLineItems:
    def test_rows_are_a_sample_and_say_so(self, call):
        result = call("get_line_items", fiscal_year=2027, limit=3)
        data = result.structured_content
        assert len(data["rows"]) == 3
        assert data["total_matching"]["rows"] == 10
        assert "TRUNCATED" in codes(result)

    def test_limit_clamp_is_explicit(self, call):
        result = call("get_line_items", limit=5000)
        assert "LIMIT CLAMPED: requested 5000, used 200" in text_of(result)
        assert "LIMIT_CLAMPED" in codes(result)

    def test_fields_and_order(self, call):
        result = call(
            "get_line_items", fields="vendor,amount", order_by="amount DESC", limit=1
        )
        assert result.structured_content["rows"] == [
            {"vendor": "Anchorage School District", "amount": 28095910.0}
        ]

    def test_a_field_that_is_not_loaded_is_refused(self, call):
        assert not call("get_line_items", fields="vendor,alias_dba").success

    def test_refunds_can_be_found(self, call):
        result = call("get_line_items", max_amount=-0.01)
        assert [r["amount"] for r in result.structured_content["rows"]] == [-12000.5]

    def test_offset_pages(self, call):
        first = call("get_line_items", limit=2).structured_content["rows"]
        second = call("get_line_items", limit=2, offset=2).structured_content["rows"]
        assert first != second

    def test_a_huge_offset_is_a_caller_error(self, call, caplog):
        # Past 2**63 SQLite cannot bind it; that must not log as a fault.
        result = call("get_line_items", offset=10**30)
        assert not result.success
        assert "offset must be between" in result.error_message
        assert not [r for r in caplog.records if r.levelname == "ERROR"]

    @pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
    def test_a_non_finite_amount_is_refused(self, call, value):
        result = call("get_line_items", min_amount=value)
        assert not result.success
        assert "finite" in result.error_message

    def test_fields_may_be_a_list(self, call):
        result = call(
            "get_line_items", fields=["vendor", "amount"], order_by="amount DESC"
        )
        assert result.structured_content["fields"] == ["vendor", "amount"]


class TestFieldValues:
    def test_lists_exact_names(self, call):
        result = call("list_field_values", field="expense_category", fiscal_year=2027)
        values = {v["value"] for v in result.structured_content["values"]}
        assert {"Grants", "Benefits", "Structures and Infrastructure"} <= values

    def test_contains(self, call):
        result = call("list_field_values", field="vendor", contains="union")
        assert result.structured_content["total_values"] == 2

    def test_unknown_field(self, call):
        result = call("list_field_values", field="vendors")
        assert "Did you mean 'vendor'" in result.error_message


class TestDataStatus:
    # What the portal's metadata says when it matches the fixture snapshot.
    # The fixture records no rowsUpdatedAt, so these compare with its pull
    # time (2026-11-29T17:00:00Z) unless a test records one.
    PAYMENTS = {
        "rows_updated_at": "2026-11-09T19:36:30Z",
        "rows": 10,
        "max_date": "2026-10-28",
    }
    REVENUE = {"rows_updated_at": "2026-11-09T19:39:26Z", "rows": 6, "max_date": None}

    def _stub(self, plugin, payments=None, revenue=None):
        calls = []

        async def fetch():
            calls.append(1)
            return {
                "payments": {**self.PAYMENTS, **(payments or {})},
                "revenue": {**self.REVENUE, **(revenue or {})},
            }

        plugin._fetch_portal_state = fetch
        return calls

    def test_lists_years_held_with_rows_and_totals(self, plugin, call):
        self._stub(plugin)
        result = call("data_status")
        years = result.structured_content["snapshot"]["fiscal_years"]
        assert [
            (y["fiscal_year"], y["rows"], y["net_total"], y["partial"]) for y in years
        ] == [(2026, 2, FY2026_NET, False), (2027, 10, FY2027_NET, True)]
        assert "NOT_TOTAL_STATE_SPENDING" in codes(result)

    def test_current_when_upstream_matches(self, plugin, call):
        self._stub(plugin)
        result = call("data_status")
        assert result.structured_content["live"]["snapshot_is_stale"] is False
        assert "SNAPSHOT_STALE" not in codes(result)

    def test_stale_when_the_upstream_count_differs(self, plugin, call):
        self._stub(plugin, payments={"rows": 14, "max_date": "2026-11-30"})
        result = call("data_status")
        live = result.structured_content["live"]
        assert live["snapshot_is_stale"] is True
        assert live["payments"]["snapshot_is_behind"] is True
        assert live["revenue"]["snapshot_is_behind"] is False
        assert "SNAPSHOT IS BEHIND THE PORTAL" in text_of(result)
        assert "14 rows through 2026-11-30" in text_of(result)

    def test_stale_when_reloaded_after_the_pull(self, plugin, call):
        """Same row count, but the portal reloaded its rows after this
        snapshot was pulled: amounts may have changed."""
        self._stub(plugin, payments={"rows_updated_at": "2026-12-09T19:36:30Z"})
        assert call("data_status").structured_content["live"]["snapshot_is_stale"]

    def test_a_recorded_stamp_is_compared_exactly(self, plugin, call):
        plugin.meta["info"]["upstream_rows_updated_at"] = "2026-11-09T19:36:30Z"
        self._stub(plugin)
        assert not call("data_status").structured_content["live"]["snapshot_is_stale"]
        checkbook._LIVE_CHECK.clear()
        # Any other stamp is a reload, even an earlier-looking one.
        self._stub(plugin, payments={"rows_updated_at": "2026-11-09T19:36:31Z"})
        assert call("data_status").structured_content["live"]["snapshot_is_stale"]

    def test_stale_revenue_is_reported_too(self, plugin, call):
        self._stub(plugin, revenue={"rows": 9})
        result = call("data_status")
        live = result.structured_content["live"]
        assert live["snapshot_is_stale"] is True
        assert live["payments"]["snapshot_is_behind"] is False
        assert "the portal's revenue was reloaded" in text_of(result)

    def test_missing_column_summaries_are_not_stale(self, plugin, call):
        self._stub(plugin, payments={"rows": None, "max_date": None})
        assert not call("data_status").structured_content["live"]["snapshot_is_stale"]

    def test_a_new_fiscal_year_upstream_is_named(self, plugin, call):
        self._stub(plugin, payments={"rows": 3, "max_date": "2027-07-20"})
        assert "moved on to FY2028" in text_of(call("data_status"))

    def test_the_fetch_reads_both_datasets_metadata(self, plugin, monkeypatch):
        """The real request path, with the network replaced: two metadata
        documents, parsed by the same code the build uses."""
        seen = []

        def handler(request):
            seen.append(request.url.path)
            if "qdjq-crxc" in request.url.path:
                doc = {
                    "rowsUpdatedAt": 1794252990,
                    "columns": [
                        {
                            "fieldName": "transaction_date",
                            "cachedContents": {
                                "non_null": "85593",
                                "null": "0",
                                "largest": "2026-10-28T00:00:00.000",
                            },
                        }
                    ],
                }
            else:
                doc = {
                    "rowsUpdatedAt": 1794253166,
                    "columns": [{"cachedContents": {"non_null": "1250", "null": "0"}}],
                }
            return checkbook.httpx.Response(200, json=doc)

        real_client = checkbook.httpx.AsyncClient
        monkeypatch.setattr(
            checkbook.httpx,
            "AsyncClient",
            lambda **kw: real_client(
                transport=checkbook.httpx.MockTransport(handler), **kw
            ),
        )
        # The fixture stubs the method on the instance; call the real one.
        state = asyncio.run(checkbook.AlaskaCheckbookPlugin._fetch_portal_state(plugin))
        assert sorted(seen) == [
            "/api/views/qdjq-crxc.json",
            "/api/views/y7di-q72w.json",
        ]
        assert state == {
            "payments": {
                "rows_updated_at": "2026-11-09T19:36:30Z",
                "rows": 85593,
                "max_date": "2026-10-28",
            },
            "revenue": {
                "rows_updated_at": "2026-11-09T19:39:26Z",
                "rows": 1250,
                "max_date": None,
            },
        }

    def test_portal_unreachable_still_answers(self, call):
        result = call("data_status")  # the fixture's fetch raises
        assert result.structured_content["live"] == {"checked": False}
        assert "LIVE_CHECK_UNAVAILABLE" in codes(result)

    def test_one_live_request_per_cache_lifetime(self, plugin, call):
        calls = self._stub(plugin)
        call("data_status")
        call("data_status")
        assert len(calls) == 1

    def test_a_failed_live_check_is_remembered_briefly(self, plugin, call):
        calls = []

        async def down():
            calls.append(1)
            raise TimeoutError("portal down")

        plugin._fetch_portal_state = down
        call("data_status")
        call("data_status")
        assert len(calls) == 1
        # ...but only for the short failure TTL, not the full one.
        checkbook._LIVE_CHECK["at"] -= checkbook.LIVE_CHECK_FAILURE_TTL_S + 1
        call("data_status")
        assert len(calls) == 2


class TestEveryResponse:
    CALLS = [
        ("data_status", {}),
        ("spending_stats", {"group_by": ["department", "expense_category"]}),
        ("spending_stats", {"vendor_contains": "zzzz"}),
        ("spending_stats", {"fiscal_year": 2019}),
        ("search_by_vendor", {"name": "anchorage"}),
        ("search_by_vendor", {"name": "zzzz"}),
        ("top_vendors", {}),
        ("get_line_items", {"fields": "*"}),
        ("get_line_items", {"vendor_contains": "zzzz"}),
        ("list_field_values", {"field": "fund"}),
        ("query_checkbook", {"where": "amount < 0"}),
        ("query_checkbook", {"where": "amount > 1000000000000"}),
        ("revenue_stats", {}),
        ("revenue_stats", {"group_by": ["fund", "month"], "order": "group"}),
        ("revenue_stats", {"fiscal_year": 2026}),
        ("revenue_stats", {"month": 12}),
    ]

    @pytest.mark.parametrize("tool, arguments", CALLS)
    def test_structured_output_conforms_and_text_carries_provenance(
        self, plugin, call, tool, arguments
    ):
        result = call(tool, **arguments)
        text = text_of(result)
        schema = next(t for t in plugin.get_tools() if t.name == tool).output_schema
        jsonschema.validate(result.structured_content, schema)
        json.dumps(result.structured_content)
        assert "Source: Checkbook Alaska" in text
        assert "Snapshot: pulled 2026-11-29" in text
        assert "Filters applied:" in text
        # One list feeds both halves: every structured caveat is in the text.
        for caveat in result.structured_content["caveats"]:
            assert caveat["message"] in text

    def test_all_tools_are_read_only_and_declare_a_schema(self, plugin):
        tools = plugin.get_tools()
        assert [t.name for t in tools] == [
            "data_status",
            "spending_stats",
            "search_by_vendor",
            "top_vendors",
            "get_line_items",
            "list_field_values",
            "query_checkbook",
            "revenue_stats",
        ]
        for tool in tools:
            assert tool.annotations["readOnlyHint"] is True
            assert tool.output_schema

    def test_unknown_tool(self, call):
        assert not call("drop_everything").success


class TestLimits:
    def test_largest_response_stays_under_the_cap(self, tmp_path):
        """200 rows of every field, with long text, must fit the cap."""
        specs = [
            (
                "2026-08-01",
                f"Vendor With A Fairly Long Name Number {i:05d} Incorporated",
                "1234567.89",
                dict(
                    description="x" * 100,
                    division="A Division With A Long Name " * 3,
                ),
            )
            for i in range(400)
        ]
        path = build_db(tmp_path / "big.sqlite", specs)
        instance = checkbook.AlaskaCheckbookPlugin(
            {"enabled": True, "snapshot_path": str(path)}
        )
        assert asyncio.run(instance.initialize())
        try:
            result = asyncio.run(
                instance.execute_tool("get_line_items", {"fields": "*", "limit": 200})
            )
        finally:
            asyncio.run(instance.shutdown())
        text = text_of(result)
        assert len(text) <= instance.MAX_RESPONSE_CHARS
        assert "TRUNCATED" in codes(result)
        shown = len(result.structured_content["rows"])
        assert 0 < shown < 200
        table = [line for line in text.splitlines() if line.startswith("2027 | ")]
        assert len(table) == shown
        # The structured half repeats every row; it is capped too.
        size = len(json.dumps(result.structured_content))
        assert size <= instance.MAX_RESPONSE_CHARS
        for caveat in result.structured_content["caveats"]:
            assert caveat["message"] in text

    def test_a_row_too_big_for_the_cap_still_says_truncated(self, call, plugin):
        plugin.MAX_RESPONSE_CHARS = 500
        result = call("get_line_items", fields="*", limit=5)
        assert len(result.structured_content["rows"]) == 1
        assert "TRUNCATED" in codes(result)
        assert "TRUNCATED to 1 of" in text_of(result)

    def test_a_runaway_query_is_stopped(self, plugin):
        plugin._deadline = time.monotonic() - 1
        try:
            with pytest.raises(checkbook.ToolInputError, match="time budget"):
                plugin._q(
                    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 "
                    "FROM c WHERE x < 100000000) SELECT COUNT(*) FROM c"
                )
        finally:
            plugin._deadline = None


class TestStartup:
    def test_missing_snapshot_fails_initialize(self, tmp_path):
        instance = checkbook.AlaskaCheckbookPlugin(
            {"enabled": True, "snapshot_path": str(tmp_path / "absent.sqlite")}
        )
        assert asyncio.run(instance.initialize()) is False

    def test_unknown_config_key_fails_initialize(self, db_path):
        instance = checkbook.AlaskaCheckbookPlugin(
            {"enabled": True, "snapshot_path": str(db_path), "service_url": "x"}
        )
        assert asyncio.run(instance.initialize()) is False


class TestRevenue:
    def test_total_is_the_net_of_every_row(self, call):
        data = call("revenue_stats").structured_content
        assert data["total_matching"] == {
            "rows": 6,
            "net_total": FY2027_REVENUE_NET,
            "fund_only_net_total": FY2027_FUND_ONLY_NET,
        }

    def test_every_answer_says_it_is_not_total_state_revenue(self, call):
        result = call("revenue_stats", exclude_fund_only=True)
        assert "REVENUE_COUNTED_BY_FUND" in codes(result)
        assert "NOT total state revenue" in text_of(result)

    def test_fund_only_share_is_stated(self, call):
        result = call("revenue_stats")
        assert "REVENUE_SOURCE_NOT_NAMED" in codes(result)
        assert "74% of this net total ($900,000.00)" in text_of(result)

    def test_exclude_fund_only_leaves_named_sources(self, call):
        result = call("revenue_stats", exclude_fund_only=True)
        assert result.structured_content["total_matching"]["net_total"] == 320675.00
        assert "REVENUE_SOURCE_NOT_NAMED" not in codes(result)
        assert result.structured_content["filters"] == {"exclude_fund_only": True}

    def test_sources_sum_to_the_total(self, call):
        data = call("revenue_stats", group_by=["revenue_source"]).structured_content
        by_source = {g["revenue_source"]: g["net_total"] for g in data["groups"]}
        assert by_source == {
            "FUND ONLY": 900000.00,
            "Federal Receipts": 299999.99,
            "General Fund Receipts": 20675.01,
        }
        assert round(sum(by_source.values()), 2) == FY2027_REVENUE_NET

    def test_fund_is_shown_with_its_name(self, call):
        data = call("revenue_stats", group_by=["fund"]).structured_content
        assert {"fund": "3380", "fund_name": "PERS DB Pension"}.items() <= next(
            g for g in data["groups"] if g["fund"] == "3380"
        ).items()

    def test_month_filter_and_order_by_group(self, call):
        data = call(
            "revenue_stats", group_by=["year_month"], order="group"
        ).structured_content
        assert [g["year_month"] for g in data["groups"]] == [
            "2026-07",
            "2026-08",
            "2026-09",
            "2026-10",
        ]
        july = call("revenue_stats", month=7).structured_content
        assert july["total_matching"]["rows"] == 2

    def test_the_partial_year_is_flagged_by_month(self, call):
        result = call("revenue_stats", fiscal_year=2027)
        assert "PARTIAL_YEAR" in codes(result)
        assert "Jul 2026 through Oct 2026" in text_of(result)

    def test_a_year_with_payments_but_no_revenue_is_not_published(self, call):
        """FY2026 payments are held; FY2026 revenue is not."""
        result = call("revenue_stats", fiscal_year=2026)
        assert result.structured_content["status"] == "year_not_published"
        assert "REVENUE IS NOT PUBLISHED HERE" in text_of(result)
        assert "not zero revenue" in text_of(result)

    @pytest.mark.parametrize(
        "name", ["Department of Revenue", "department of revenue", "Revenue"]
    )
    def test_a_payments_style_department_name_works(self, call, name):
        """Payments say 'Department of Revenue'; revenue says 'Revenue'."""
        data = call("revenue_stats", department=name).structured_content
        assert data["filters"] == {"department": "Revenue"}
        assert data["total_matching"]["net_total"] == 600000.00

    def test_department_of_alone_is_not_every_department(self, call):
        result = call("revenue_stats", department="Department of")
        assert not result.success

    def test_a_misspelled_source_gets_the_closest_names(self, call):
        result = call("revenue_stats", revenue_source="Federal Reciepts")
        assert not result.success
        assert "Did you mean 'Federal Receipts'" in result.error_message

    def test_a_substring_matching_several_sources_says_so(self, call):
        result = call("revenue_stats", revenue_source="receipts")
        assert "SUBSTRING_MATCH" in codes(result)
        assert result.structured_content["total_matching"]["net_total"] == 320675.00

    def test_the_footer_cites_the_revenue_dataset(self, call):
        text = text_of(call("revenue_stats"))
        assert "/d/y7di-q72w" in text
        assert "holds revenue for FY2027 (partial" in text

    def test_data_status_lists_revenue(self, call):
        result = call("data_status")
        assert "Revenue held" in text_of(result)
        (year,) = result.structured_content["snapshot"]["revenue_fiscal_years"]
        assert year["fiscal_year"] == 2027 and year["partial"] is True

    def test_a_snapshot_without_revenue_says_so(self, tmp_path):
        from tests.conftest import FY2027_ROWS

        path = build_db(tmp_path / "payments_only.sqlite", FY2027_ROWS)
        instance = checkbook.AlaskaCheckbookPlugin(
            {"enabled": True, "snapshot_path": str(path)}
        )
        assert asyncio.run(instance.initialize())
        try:
            result = asyncio.run(instance.execute_tool("revenue_stats", {}))
        finally:
            asyncio.run(instance.shutdown())
        assert codes(result) == ["REVENUE_NOT_LOADED"]
        assert "not zero revenue" in text_of(result)
