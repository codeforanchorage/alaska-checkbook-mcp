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

The build fails, and changes nothing, unless the rows loaded equal the
upstream row count and the net totals agree to the cent, measured both
before and after the pull.

--upload copies the raw pull and the finished snapshot to the private
archive bucket with the AWS CLI, after the build has succeeded, and
checks each object's size. Nothing is uploaded from a failed build.

Requests are sequential and identified by User-Agent; about four in all.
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


def upload_targets(db: Path, raw: Path | None, pulled_at: str) -> list:
    """(local file, key) pairs. Keys are dated, so nothing is overwritten
    except by a second build on the same day."""
    targets = []
    if raw is not None:
        targets.append((raw, f"raw/{raw.name}"))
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument(
        "--from-csv",
        type=Path,
        help="Load a saved raw pull instead of calling upstream "
        "(no upstream count to check against).",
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
    raw_path = None
    pulled_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        if args.from_csv:
            with _open_text(args.from_csv) as handle:
                rows = list(snapshot.read_csv(handle.read()))
            upstream = None
            print(f"Read {len(rows):,} rows from {args.from_csv}")
        else:
            before = snapshot.upstream_totals()
            print(
                f"Upstream: {before['count']:,} rows, net "
                f"${before['total_cents'] / 100:,.2f}, "
                f"{before['min_date']} to {before['max_date']}, "
                f"last modified {before['last_modified']}"
            )
            rows = list(snapshot.pull_rows())
            after = snapshot.upstream_totals()
            if (before["count"], before["total_cents"]) != (
                after["count"],
                after["total_cents"],
            ):
                raise snapshot.SnapshotError(
                    "Upstream changed while it was being pulled "
                    f"({before['count']:,} rows before, {after['count']:,} "
                    "after). Nothing was changed; run the build again."
                )
            upstream = after
            raw_path = _save_raw(rows, pulled_at)
            print(f"Raw pull saved: {raw_path}")

        result = snapshot.build(
            args.db,
            rows,
            upstream=upstream,
            pulled_at=pulled_at,
            allow_shrink=args.allow_shrink,
        )
    except snapshot.SnapshotError as exc:
        print(f"BUILD FAILED: {exc}", file=sys.stderr)
        return 1

    print(
        f"Loaded {result['rows']:,} rows, net ${result['net_cents'] / 100:,.2f}, "
        f"fiscal years {result['fiscal_years']}"
    )
    conn = snapshot.connect_ro(args.db)
    for year in snapshot.read_meta(conn)["years"]:
        print(
            f"  FY{year['fiscal_year']}: {year['row_count']:,} rows, net "
            f"${year['net_cents'] / 100:,.2f}, {year['min_date']} to "
            f"{year['max_date']}, pulled {year['pulled_at']}"
        )
    conn.close()
    print(f"Snapshot: {args.db} ({args.db.stat().st_size / 1e6:.1f} MB)")

    if args.upload:
        try:
            targets = upload_targets(args.db, raw_path, pulled_at)
            for url, size in upload(targets, args.bucket):
                print(f"Uploaded: {url} ({size / 1e6:.1f} MB)")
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
