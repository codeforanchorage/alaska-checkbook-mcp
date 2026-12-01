"""Build or refresh data/alaska_checkbook.sqlite from Checkbook Alaska.

    python scripts/build_snapshot.py                 # pull upstream
    python scripts/build_snapshot.py --from-csv data/raw/<file>.csv.gz
    python scripts/build_snapshot.py --upload        # pull, then back up to S3

Pulls the whole "Expense Details Updated" dataset (one fiscal year, the
only one the portal publishes), replaces that fiscal year in the
snapshot and leaves every other year alone. The raw pull is also saved
under data/raw/ as a gzipped CSV, so a year can be reloaded after
upstream has dropped it. Back up the file for a closed fiscal year: once
July comes it cannot be downloaded again.

It also pulls the "Revenue Data Detail" dataset (monthly revenue by
fund, department and revenue source) into the revenue table, by the
same rules, and saves that raw pull beside the payments one.

The build fails, and changes nothing, unless the rows loaded equal the
upstream row count and the net totals agree to the cent, measured both
before and after the pull, for each dataset.

--upload copies the raw pull and the finished snapshot to the private
archive bucket with the AWS CLI, after the build has succeeded, and
checks each object's size. Nothing is uploaded from a failed build.

Requests are sequential and identified by User-Agent; about eight in all.
"""

import argparse
import csv
import gzip
import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins.alaska_checkbook import snapshot  # noqa: E402

DEFAULT_DB = ROOT / "data" / "alaska_checkbook.sqlite"
RAW_DIR = ROOT / "data" / "raw"
DEFAULT_BUCKET = "alaska-checkbook-opencontext-data"


class UploadError(Exception):
    """The build is fine; the copy to S3 is not."""


def upload_targets(db: Path, raws, pulled_at: str) -> list:
    """(local file, key) pairs. Keys are dated, so nothing is overwritten
    except by a second build on the same day. ``raws`` is the raw pulls
    saved by this build (one path, a list, or None)."""
    if raws is None:
        raws = []
    elif isinstance(raws, Path):
        raws = [raws]
    targets = [(raw, f"raw/{raw.name}") for raw in raws]
    targets.append((db, f"snapshot/{db.stem}_{pulled_at[:10]}{db.suffix}"))
    return targets


def upload(targets, bucket: str, run=subprocess.run) -> list:
    """Copy each file to the bucket and confirm its size there."""
    aws = shutil.which("aws")
    if aws is None:
        raise UploadError("the AWS CLI (aws) is not on PATH")
    done = []
    for path, key in targets:
        url = f"s3://{bucket}/{key}"
        copy = run(
            [aws, "s3", "cp", str(path), url, "--only-show-errors"],
            capture_output=True,
            text=True,
        )
        if copy.returncode != 0:
            raise UploadError(f"{url}: {copy.stderr.strip() or 'aws s3 cp failed'}")
        head = run(
            [aws, "s3api", "head-object", "--bucket", bucket, "--key", key],
            capture_output=True,
            text=True,
        )
        if head.returncode != 0:
            raise UploadError(f"{url}: uploaded but could not be read back")
        stored = json.loads(head.stdout)["ContentLength"]
        local = path.stat().st_size
        if stored != local:
            raise UploadError(f"{url}: {stored:,} bytes stored, {local:,} local")
        done.append((url, local))
    return done


def _size(n: int) -> str:
    """A file size people can read: the raw revenue pull is a few KB."""
    if n >= 999_950:  # would round to "1000.0 KB"
        return f"{n / 1e6:.1f} MB"
    return f"{n / 1e3:.1f} KB"


def _open_text(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8-sig", newline="")
    return open(path, encoding="utf-8-sig", newline="")


def _save_raw(rows, pulled_at: str) -> Path:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    years = sorted({snapshot.fiscal_year_of(r["transaction_date"]) for r in rows})
    label = "-".join(f"fy{y}" for y in years)
    path = RAW_DIR / f"expense_details_{label}_{pulled_at[:10]}.csv.gz"
    columns = [name for name, _ in snapshot.UPSTREAM_COLUMNS]
    with gzip.open(path, "wt", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return path


def _save_raw_revenue(rows, pulled_at: str) -> Path:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    years = sorted({snapshot.clean_revenue_row(r)["fiscal_year"] for r in rows})
    label = "-".join(f"fy{y}" for y in years)
    path = RAW_DIR / f"revenue_detail_{label}_{pulled_at[:10]}.csv.gz"
    columns = [name for name, _ in snapshot.REVENUE_UPSTREAM_COLUMNS]
    with gzip.open(path, "wt", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return path


def _pull_stable(totals, pull, what: str, dataset_id: str):
    """Pull a dataset, measuring it before and after; refuse if it moved.

    The portal's rowsUpdatedAt is recorded with the build: data_status
    compares it with the live value to say whether the snapshot is behind.
    """
    stamp_before = snapshot.dataset_metadata(dataset_id)["rows_updated_at"]
    before = totals()
    rows = list(pull())
    after = totals()
    stamp_after = snapshot.dataset_metadata(dataset_id)["rows_updated_at"]
    if (before["count"], before["total_cents"], stamp_before) != (
        after["count"],
        after["total_cents"],
        stamp_after,
    ):
        raise snapshot.SnapshotError(
            f"Upstream {what} changed while it was being pulled "
            f"({before['count']:,} rows before, {after['count']:,} after; "
            f"rows updated {stamp_before}, then {stamp_after}). Nothing was "
            f"changed; run the build again."
        )
    return rows, {**after, "rows_updated_at": stamp_after}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument(
        "--from-csv",
        type=Path,
        help="Load a saved raw pull instead of calling upstream "
        "(no upstream count to check against). Revenue is left as held "
        "unless --revenue-from-csv is also given.",
    )
    parser.add_argument(
        "--revenue-from-csv",
        type=Path,
        help="With --from-csv: also reload revenue from a saved raw pull.",
    )
    parser.add_argument(
        "--allow-shrink",
        action="store_true",
        help="Let a pull replace a year with less than half its held rows.",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        help="After a successful build, copy the raw pull and the snapshot "
        "to the archive bucket (needs the AWS CLI and credentials).",
    )
    parser.add_argument(
        "--bucket",
        default=DEFAULT_BUCKET,
        help=f"Archive bucket for --upload (default {DEFAULT_BUCKET}).",
    )
    args = parser.parse_args()
    if args.revenue_from_csv and not args.from_csv:
        parser.error("--revenue-from-csv goes with --from-csv")
    raw_paths = []
    revenue_rows = revenue_upstream = None
    pulled_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        if args.from_csv:
            with _open_text(args.from_csv) as handle:
                rows = list(snapshot.read_csv(handle.read()))
            upstream = None
            print(f"Read {len(rows):,} rows from {args.from_csv}")
            if args.revenue_from_csv:
                with _open_text(args.revenue_from_csv) as handle:
                    revenue_rows = list(snapshot.read_csv(handle.read()))
                print(
                    f"Read {len(revenue_rows):,} revenue rows from "
                    f"{args.revenue_from_csv}"
                )
        else:
            rows, upstream = _pull_stable(
                snapshot.upstream_totals,
                snapshot.pull_rows,
                "payments",
                snapshot.DATASET_ID,
            )
            print(
                f"Upstream payments: {upstream['count']:,} rows, net "
                f"${upstream['total_cents'] / 100:,.2f}, "
                f"{upstream['min_date']} to {upstream['max_date']}, "
                f"last modified {upstream['last_modified']}"
            )
            revenue_rows, revenue_upstream = _pull_stable(
                snapshot.revenue_upstream_totals,
                lambda: snapshot.pull_rows(
                    resource_url=snapshot.REVENUE_RESOURCE_URL,
                    columns=snapshot.REVENUE_UPSTREAM_COLUMNS,
                ),
                "revenue",
                snapshot.REVENUE_DATASET_ID,
            )
            print(
                f"Upstream revenue: {revenue_upstream['count']:,} rows, net "
                f"${revenue_upstream['total_cents'] / 100:,.2f}, last modified "
                f"{revenue_upstream['last_modified']}"
            )
            raw_paths = [
                _save_raw(rows, pulled_at),
                _save_raw_revenue(revenue_rows, pulled_at),
            ]
            for path in raw_paths:
                print(f"Raw pull saved: {path}")

        result = snapshot.build(
            args.db,
            rows,
            upstream=upstream,
            pulled_at=pulled_at,
            allow_shrink=args.allow_shrink,
            revenue_rows=revenue_rows,
            revenue_upstream=revenue_upstream,
        )
    except snapshot.SnapshotError as exc:
        print(f"BUILD FAILED: {exc}", file=sys.stderr)
        return 1

    print(
        f"Loaded {result['rows']:,} rows, net ${result['net_cents'] / 100:,.2f}, "
        f"fiscal years {result['fiscal_years']}"
    )
    if "revenue" in result:
        rev = result["revenue"]
        print(
            f"Loaded {rev['rows']:,} revenue rows, net "
            f"${rev['net_cents'] / 100:,.2f}, fiscal years {rev['fiscal_years']}"
        )
    conn = snapshot.connect_ro(args.db)
    meta = snapshot.read_meta(conn)
    conn.close()
    for year in meta["years"]:
        print(
            f"  FY{year['fiscal_year']}: {year['row_count']:,} rows, net "
            f"${year['net_cents'] / 100:,.2f}, {year['min_date']} to "
            f"{year['max_date']}, pulled {year['pulled_at']}"
        )
    for year in meta["revenue_years"]:
        print(
            f"  FY{year['fiscal_year']} revenue: {year['row_count']:,} rows, net "
            f"${year['net_cents'] / 100:,.2f}, {year['first_month']} to "
            f"{year['last_month']}, pulled {year['pulled_at']}"
        )
    print(f"Snapshot: {args.db} ({_size(args.db.stat().st_size)})")

    if args.upload:
        try:
            targets = upload_targets(args.db, raw_paths, pulled_at)
            for url, size in upload(targets, args.bucket):
                print(f"Uploaded: {url} ({_size(size)})")
        except UploadError as exc:
            print(
                f"UPLOAD FAILED: {exc}. The snapshot was built and is "
                "unchanged; only the backup is missing.",
                file=sys.stderr,
            )
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
