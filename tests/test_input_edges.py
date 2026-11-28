"""Inputs and upstream conditions that produced a wrong or misleading answer.

Each class is a defect reproduced on 2026-11-28, locally or against prod,
before it was fixed. As in test_domain_correctness, the common property is
that the wrong output looked as trustworthy as the right one.
"""

import json
import logging
from unittest.mock import AsyncMock, patch

import pytest

from core.interfaces import ToolInputError
from plugins.anchorage_checkbook.config_schema import AnchorageCheckbookPluginConfig
from plugins.anchorage_checkbook.plugin import (
    NULL_PAYEE_LABEL,
    TABLES,
    AnchorageCheckbookPlugin,
)


@pytest.fixture
def plugin():
    cfg = {
        "enabled": True,
        "service_url": "https://example.com/arcgis/rest/services/X/FeatureServer",
        "city_name": "Municipality of Anchorage",
        "timeout": 20,
    }
    p = AnchorageCheckbookPlugin(cfg)
    p.plugin_config = AnchorageCheckbookPluginConfig(**cfg)
    p._pubdate_cache = {i: "2026-11-24" for i in TABLES}
    return p


def codes(structured):
    return {c["code"] for c in structured["caveats"]}


class TestIncludeDuplicatesIsReadStrictly:
    """bool("false") is True: a caller who sent the string got duplicates
    INCLUDED. Nothing ahead of the plugin checks argument types."""

    @pytest.mark.parametrize("value", [False, "false", "False", " no ", "0", 0, None])
    def test_false_spellings_keep_the_filter(self, plugin, value):
        clause, caveat = plugin._dedup_parts({"include_duplicates": value})
        assert clause == "Duplicate = 'No'"
        assert caveat["duplicate_filter"] == "excluded"

    @pytest.mark.parametrize("value", [True, "true", "TRUE", "yes", "1", 1])
    def test_true_spellings_disable_it(self, plugin, value):
        clause, caveat = plugin._dedup_parts({"include_duplicates": value})
        assert clause is None
        assert caveat["duplicate_filter"] == "included"

    @pytest.mark.parametrize("value", ["maybe", 2, [], {"a": 1}, 0.5])
    def test_anything_else_is_refused_not_guessed(self, plugin, value):
        with pytest.raises(ToolInputError, match="include_duplicates"):
            plugin._dedup_parts({"include_duplicates": value})

    @pytest.mark.asyncio
    async def test_row_tools_use_the_same_reading(self, plugin):
        query = AsyncMock(return_value=([], False))
        with (
            patch.object(plugin, "_query_table", query),
            patch.object(plugin, "_fetch_count", AsyncMock(return_value=0)),
        ):
            _, structured = await plugin._get_line_items(
                {"table": 0, "include_duplicates": "false"}
            )
        assert structured["query"]["duplicate_filter"] == "excluded"
        # Duplicate is constant under the filter, so it stays out of the
        # default field list.
        assert "Duplicate" not in query.call_args.args[2].split(",")


class TestNonFiniteNumbersAreCallerErrors:
    """json.loads accepts 1e400 and Infinity; int(inf) raises
    OverflowError, which used to escape as a server fault with a traceback."""

    @pytest.mark.parametrize(
        "args",
        [
            {"table": 0, "limit": float("inf")},
            {"table": float("inf")},
            {"table": 0, "fiscal_period": float("inf")},
            {"table": 0, "limit": json.loads("1e400")},
        ],
    )
    @pytest.mark.asyncio
    async def test_no_traceback(self, plugin, args, caplog):
        with caplog.at_level(logging.WARNING):
            result = await plugin.execute_tool("spending_stats", args)
        assert result.success is False
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert not [r for r in caplog.records if r.exc_info]


class TestBracketIsDataInLike:
    """'[' opens a character class on this backend: name_contains=
    '[bc]hugach elec' matched Chugach Electric on prod."""

    def test_bracket_is_escaped(self, plugin):
        clause = plugin._contains_clause("Vendor_Name", "[bc]hugach")
        assert clause == "Vendor_Name LIKE '%\\[bc]hugach%' ESCAPE '\\'"

    def test_plain_fragment_still_has_no_escape_clause(self, plugin):
        assert plugin._contains_clause("Vendor_Name", "chugach") == (
            "Vendor_Name LIKE '%chugach%'"
        )


class TestDepartmentCodeReachesEveryYear:
    """business_area='4000' returned FY2026 alone on prod: earlier years
    store 'Police Department', which does not contain the code."""

    def test_a_code_adds_the_department_name(self, plugin):
        clause = plugin._coded_contains_clause("Business_Area", "4000")
        assert clause == (
            "Business_Area LIKE '%4000%' OR Business_Area IN ('Police Department')"
        )

    def test_a_name_fragment_still_adds_the_code(self, plugin):
        clause = plugin._coded_contains_clause("Business_Area", "Police")
        assert clause == ("Business_Area LIKE '%Police%' OR Business_Area IN ('4000')")

    def test_an_unknown_code_is_left_alone(self, plugin):
        assert plugin._coded_contains_clause("Business_Area", "9999") == (
            "Business_Area LIKE '%9999%'"
        )

    def test_fund_codes_need_nothing_extra(self, plugin):
        # 'code : label' contains the code, so LIKE already reaches both.
        assert plugin._coded_contains_clause("Fund", "141000") == (
            "Fund LIKE '%141000%'"
        )

    def test_a_padded_gl_code_reaches_all_three_forms(self, plugin):
        # '0000200050' as typed matches only the padded FY2026 form.
        assert plugin._coded_contains_clause("G_L_Account", "0000200050") == (
            "G_L_Account LIKE '%200050%'"
        )


class TestLongInListIsShortenedInTheEcho:
    """gl_account='e' expands to 1,210 codes; the WHERE was echoed in full
    twice, about 30 KB of a response that is otherwise a few hundred bytes."""

    def test_the_query_is_sent_whole_and_echoed_short(self, plugin):
        sent = plugin._coded_contains_clause("G_L_Account", "e")
        assert sent.count("'") > 2000
        echoed = plugin._echo_where(sent)
        assert len(echoed) < 400
        assert "more values not shown" in echoed
        assert echoed.startswith("G_L_Account LIKE '%e%' OR G_L_Account IN ('")

    def test_a_short_list_is_untouched(self, plugin):
        where = "(Duplicate = 'No') AND (Fund LIKE '%Roads%' OR Fund IN ('141000'))"
        assert plugin._echo_where(where) == where

    def test_quotes_inside_values_do_not_break_it(self, plugin):
        items = ", ".join(f"'O''Brien {i}'" for i in range(30))
        echoed = plugin._echo_where(f"Vendor_Name IN ({items})")
        assert "18 more values not shown" in echoed
        assert echoed.count("O''Brien") == 12

    @pytest.mark.asyncio
    async def test_both_channels_use_the_short_form(self, plugin):
        stats = AsyncMock(return_value=[{"sum_Amount": 1.0, "row_count": 1}])
        with patch.object(plugin, "_query_statistics", stats):
            text, structured = await plugin._spending_stats(
                {"table": 0, "gl_account": "e"}
            )
        assert len(stats.call_args.args[1]) > 10_000
        assert len(structured["query"]["where"]) < 500
        assert len(text) < 3_000


class TestTruncationSurvivesAFailedCount:
    """With the count query failed, a listing cut at the limit used to read
    as complete: no banner, truncated=false, no next-page hint."""

    @pytest.mark.asyncio
    async def test_the_transfer_limit_flag_is_used(self, plugin):
        rows = [{"Vendor_Name": "A", "Amount": 1.0}] * 100
        with (
            patch.object(plugin, "_query_table", AsyncMock(return_value=(rows, True))),
            patch.object(plugin, "_fetch_count", AsyncMock(return_value=None)),
        ):
            text, structured = await plugin._get_line_items({"table": 0})
        assert structured["summary"]["truncated"] is True
        assert structured["summary"]["total_count"] is None
        assert "TRUNCATED" in codes(structured)
        assert "MORE MATCH" in text
        assert "offset=100" in text

    @pytest.mark.asyncio
    async def test_a_complete_listing_is_not_called_truncated(self, plugin):
        rows = [{"Vendor_Name": "A", "Amount": 1.0}] * 3
        with (
            patch.object(plugin, "_query_table", AsyncMock(return_value=(rows, False))),
            patch.object(plugin, "_fetch_count", AsyncMock(return_value=None)),
        ):
            text, structured = await plugin._query_checkbook(
                {"table": 0, "where": "1=1"}
            )
        assert structured["summary"]["truncated"] is False
        assert "TRUNCATED" not in text


class TestPagingOrderIsTotal:
    """'Amount DESC' leaves equal amounts in no fixed order, so two offset
    pages could each hold, or each miss, the same row."""

    def test_objectid_breaks_ties(self, plugin):
        assert plugin._paging_order("Amount DESC") == "Amount DESC,OBJECTID"
        assert plugin._paging_order("") == "OBJECTID"

    def test_it_is_not_added_twice(self, plugin):
        assert plugin._paging_order("OBJECTID DESC") == "OBJECTID DESC"

    @pytest.mark.asyncio
    async def test_row_tools_send_it(self, plugin):
        query = AsyncMock(return_value=([], False))
        with (
            patch.object(plugin, "_query_table", query),
            patch.object(plugin, "_fetch_count", AsyncMock(return_value=0)),
        ):
            await plugin._get_line_items({"table": 0, "order_by": "Amount DESC"})
        assert query.call_args.kwargs["order_by"] == "Amount DESC,OBJECTID"


class TestBlankPayeeInAValueList:
    @pytest.mark.asyncio
    async def test_it_is_labelled_not_printed_as_none(self, plugin):
        values = AsyncMock(return_value=[None, "", "ACME INC"])
        with patch.object(plugin, "_fetch_distinct_values", values):
            text, _ = await plugin._list_field_values(
                {"table": 0, "field": "Vendor_Name"}
            )
        assert "- None" not in text
        assert text.count(f"- {NULL_PAYEE_LABEL}") == 2
        assert "- ACME INC" in text


class TestDefaultTimeoutFitsTheLadder:
    def test_an_omitted_timeout_stays_under_the_lambda(self):
        assert AnchorageCheckbookPluginConfig(enabled=True).timeout == 20
