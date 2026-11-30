"""Check a snapshot file before it is packaged, and say what it holds.

    python scripts/check_snapshot.py data/alaska_checkbook.sqlite

Exits non-zero when the file is unreadable, holds no fiscal year, or its
per-year totals do not match its rows. Standard library only, so
scripts/deploy.sh can run it with any Python.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "plugins" / "alaska_checkbook"))

import snapshot  # noqa: E402  (imported by path: the package needs opencontext-core)


def main() -> int:
    path = Path(sys.argv[1])
    try:
        conn = snapshot.connect_ro(path)
        snapshot.verify(conn)
        meta = snapshot.read_meta(conn)
        conn.close()
    except Exception as exc:
        print(f"Snapshot {path} failed its check: {exc}", file=sys.stderr)
        return 1
    if not meta["years"]:
        print(f"Snapshot {path} holds no fiscal years.", file=sys.stderr)
        return 1
    if "--pulled-at" in sys.argv:
        print(meta["info"].get("pulled_at") or "")
        return 0
    print(f"Snapshot {path} ({path.stat().st_size / 1e6:.1f} MB)")
    for year in meta["years"]:
        print(
            f"  FY{year['fiscal_year']}: {year['row_count']:,} rows, net "
            f"${year['net_cents'] / 100:,.2f}, {year['min_date']} to "
            f"{year['max_date']}, pulled {year['pulled_at']}"
        )
    for year in meta["revenue_years"]:
        print(
            f"  FY{year['fiscal_year']} revenue: {year['row_count']:,} rows, "
            f"net ${year['net_cents'] / 100:,.2f}, {year['first_month']} to "
            f"{year['last_month']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
