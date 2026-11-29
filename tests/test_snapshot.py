"""The snapshot loader: what it keeps, what it refuses, what it never loads."""

import sqlite3

import pytest

from plugins.alaska_checkbook import snapshot
from tests.conftest import FY2026_ROWS, FY2027_ROWS, build_db, build_rows

FY2027_CENTS = 3033388391


def _years(path):
    conn = snapshot.connect_ro(path)
    try:
        return {y["fiscal_year"]: y for y in snapshot.read_meta(conn)["years"]}
    finally:
        conn.close()


class TestFiscalYear:
    @pytest.mark.parametrize(
        "date, year",
        [
            ("2026-06-30", 2026),
            ("2026-07-01", 2027),
            ("2026-12-31", 2027),
            ("2027-01-01", 2027),
            ("2027-06-30", 2027),
            ("2027-07-01", 2028),
        ],
    )
    def test_july_starts_the_next_fiscal_year(self, date, year):
        assert snapshot.fiscal_year_of(date) == year

    def test_derived_from_the_date_not_the_portal_label(self, db_path):
        """The portal labelled FY2027 payments 2026."""
        conn = snapshot.connect_ro(db_path)
        rows = conn.execute(
            "SELECT DISTINCT fiscal_year, portal_fy FROM payments "
            "WHERE payment_date >= '2026-07-01'"
        ).fetchall()
        conn.close()
        assert [tuple(r) for r in rows] == [(2027, 2026)]


class TestCents:
    @pytest.mark.parametrize(
        "text, cents",
        [
            ("536.00", 53600),
            ("-62.22", -6222),
            ("62.2", 6220),
            ("7", 700),
            ("0.05", 5),
        ],
    )
    def test_exact(self, text, cents):
        assert snapshot.to_cents(text) == cents

    @pytest.mark.parametrize("text", ["", "1e5", "12.345", "abc"])
    def test_refuses_what_it_cannot_read_exactly(self, text):
        with pytest.raises(snapshot.SnapshotError):
            snapshot.to_cents(text)


class TestLoad:
    def test_row_count_and_net_total_equal_upstream(self, db_path):
        years = _years(db_path)
        assert years[2027]["row_count"] == len(FY2027_ROWS)
        assert years[2027]["net_cents"] == FY2027_CENTS

    def test_count_mismatch_fails_and_changes_nothing(self, db_path):
        before = _years(db_path)
        with pytest.raises(snapshot.SnapshotError, match="upstream reports"):
            build_db(
                db_path,
                FY2027_ROWS,
                upstream={"count": 11, "total_cents": FY2027_CENTS},
            )
        assert _years(db_path) == before

    def test_total_off_by_more_than_a_cent_fails(self, db_path):
        with pytest.raises(snapshot.SnapshotError, match="net total"):
            build_db(
                db_path,
                FY2027_ROWS,
                upstream={"count": 10, "total_cents": FY2027_CENTS + 2},
            )

    def test_a_pull_replaces_only_its_own_year(self, db_path):
        """Upstream stops serving a closed year; the archive keeps it."""
        closed = _years(db_path)[2026]
        build_db(db_path, FY2027_ROWS[:8])
        years = _years(db_path)
        assert years[2026] == closed
        assert years[2027]["row_count"] == 8

    def test_an_empty_pull_changes_nothing(self, db_path):
        before = _years(db_path)
        with pytest.raises(snapshot.SnapshotError, match="no rows"):
            build_db(db_path, [])
        assert _years(db_path) == before

    def test_a_year_is_not_replaced_by_under_half_of_itself(self, db_path):
        with pytest.raises(snapshot.SnapshotError, match="less than half"):
            build_db(db_path, FY2027_ROWS[:3])
        build_db(db_path, FY2027_ROWS[:3], allow_shrink=True)
        assert _years(db_path)[2027]["row_count"] == 3

    def test_repeated_row_ids_fail(self, tmp_path):
        rows = build_rows(FY2027_ROWS[:2])
        rows[1][":id"] = rows[0][":id"]
        conn = snapshot.connect_rw(tmp_path / "x.sqlite")
        with pytest.raises(snapshot.SnapshotError, match="repeats a row id"):
            snapshot.load_rows(conn, rows)
        conn.close()

    def test_build_swaps_the_file_in_only_on_success(self, tmp_path):
        path = tmp_path / "data" / "s.sqlite"
        snapshot.build(path, build_rows(FY2026_ROWS))
        size = path.stat().st_size
        with pytest.raises(snapshot.SnapshotError):
            snapshot.build(
                path,
                build_rows(FY2027_ROWS),
                upstream={"count": 1, "total_cents": 0},
            )
        assert path.stat().st_size == size
        assert not path.with_suffix(".building").exists()
        assert set(_years(path)) == {2026}


class TestPrivacy:
    def test_alias_is_not_requested_from_upstream(self):
        assert "alias_dba" not in [name for name, _ in snapshot.UPSTREAM_COLUMNS]

    def test_alias_is_not_stored_even_when_a_file_carries_it(self, db_path):
        conn = sqlite3.connect(db_path)
        columns = [r[1] for r in conn.execute("PRAGMA table_info(payments)")]
        dump = "\n".join(conn.iterdump())
        conn.close()
        assert not [c for c in columns if "alias" in c or "address" in c]
        assert "PMB #550" not in dump

    def test_read_only_connection_cannot_write(self, db_path):
        conn = snapshot.connect_ro(db_path)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM payments")
        conn.close()
