"""The upstream pull, with the network replaced by canned responses."""

import json
import urllib.parse

import pytest

from plugins.alaska_checkbook import snapshot
from tests.conftest import FY2027_ROWS, build_rows

HEADERS = {"Last-Modified": "Mon, 09 Nov 2026 19:35:29 GMT"}


def _csv(rows):
    columns = [name for name, _ in snapshot.UPSTREAM_COLUMNS]
    lines = [",".join(f'"{c}"' for c in columns)]
    for row in rows:
        lines.append(
            ",".join('"' + str(row[c]).replace('"', '""') + '"' for c in columns)
        )
    return ("\n".join(lines) + "\n").encode("utf-8")


@pytest.fixture
def portal(monkeypatch):
    """A stand-in for the dataset: serves pages of ``rows`` by $offset."""
    state = {"rows": build_rows(FY2027_ROWS), "urls": []}

    def fake_get(url, timeout=120.0, attempts=4):
        state["urls"].append(url)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        if "$query" in query:
            total = sum(snapshot.to_cents(r["amount"]) for r in state["rows"])
            record = {
                "n": str(len(state["rows"])),
                "total": f"{total / 100:.2f}",
                "min_date": "2026-07-01T00:00:00.000",
                "max_date": "2026-10-28T00:00:00.000",
            }
            return json.dumps([record]).encode(), HEADERS
        offset, limit = int(query["$offset"][0]), int(query["$limit"][0])
        return _csv(state["rows"][offset : offset + limit]), HEADERS

    monkeypatch.setattr(snapshot, "_get", fake_get)
    monkeypatch.setattr(snapshot.time, "sleep", lambda _s: None)
    return state


def test_totals(portal):
    totals = snapshot.upstream_totals()
    assert totals["count"] == 10
    assert totals["total_cents"] == 3033388391
    assert totals["max_date"] == "2026-10-28"
    assert totals["last_modified"] == "2026-11-09T19:35:29Z"


def test_pull_pages_until_a_short_page(portal):
    rows = list(snapshot.pull_rows(page_size=4))
    assert len(rows) == 10
    assert len({r[":id"] for r in rows}) == 10
    pages = [u for u in portal["urls"] if "%24offset" in u or "$offset" in u]
    assert len(pages) == 3


def test_pull_never_asks_for_the_alias_or_the_vendor_dataset(portal):
    list(snapshot.pull_rows())
    for url in portal["urls"]:
        assert "alias" not in urllib.parse.unquote(url)
        assert "46bc-ekd3" not in url
        assert snapshot.DATASET_ID in url


def test_pulled_rows_load_and_match_upstream(portal, tmp_path):
    result = snapshot.build(
        tmp_path / "s.sqlite", snapshot.pull_rows(), upstream=snapshot.upstream_totals()
    )
    assert result["rows"] == 10 and result["fiscal_years"] == [2027]


def test_an_empty_dataset_reports_zero_not_an_error(portal):
    portal["rows"] = []
    assert snapshot.upstream_totals()["count"] == 0


def test_http_date():
    assert snapshot.http_date_to_iso(None) is None
    assert snapshot.http_date_to_iso("not a date") == "not a date"
