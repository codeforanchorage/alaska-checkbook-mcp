"""``build_snapshot.py --upload``: what is copied where, and what counts as done.

No test here calls AWS: the AWS CLI is replaced by a recorder.
"""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "build_snapshot.py"
spec = importlib.util.spec_from_file_location("build_snapshot", SCRIPT)
build_snapshot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_snapshot)


@pytest.fixture
def files(tmp_path):
    db = tmp_path / "alaska_checkbook.sqlite"
    db.write_bytes(b"x" * 300)
    raw = tmp_path / "expense_details_fy2027_2026-11-29.csv.gz"
    raw.write_bytes(b"y" * 40)
    return db, raw


@pytest.fixture
def aws(monkeypatch):
    """A stand-in CLI that stores what it is given and reports it back."""
    calls, stored = [], {}
    monkeypatch.setattr(build_snapshot.shutil, "which", lambda name: "aws")

    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1:3] == ["s3", "cp"]:
            stored[cmd[4]] = Path(cmd[3]).stat().st_size
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        url = f"s3://{cmd[cmd.index('--bucket') + 1]}/{cmd[cmd.index('--key') + 1]}"
        body = json.dumps({"ContentLength": stored[url]})
        return SimpleNamespace(returncode=0, stdout=body, stderr="")

    return SimpleNamespace(run=run, calls=calls, stored=stored)


def test_keys_are_dated_and_split_by_kind(files):
    db, raw = files
    targets = build_snapshot.upload_targets(db, raw, "2026-11-29T17:40:46Z")
    assert [key for _, key in targets] == [
        "raw/expense_details_fy2027_2026-11-29.csv.gz",
        "snapshot/alaska_checkbook_2026-11-29.sqlite",
    ]


def test_a_build_from_a_saved_file_uploads_only_the_snapshot(files):
    db, _ = files
    targets = build_snapshot.upload_targets(db, None, "2026-12-03T00:00:00Z")
    assert [key for _, key in targets] == [
        "snapshot/alaska_checkbook_2026-12-03.sqlite"
    ]


def test_upload_copies_each_file_and_reads_its_size_back(files, aws):
    db, raw = files
    targets = build_snapshot.upload_targets(db, raw, "2026-11-29T17:40:46Z")
    done = build_snapshot.upload(targets, "a-bucket", run=aws.run)
    assert done == [
        ("s3://a-bucket/raw/expense_details_fy2027_2026-11-29.csv.gz", 40),
        ("s3://a-bucket/snapshot/alaska_checkbook_2026-11-29.sqlite", 300),
    ]
    assert len(aws.calls) == 4


def test_a_size_that_differs_is_a_failure(files, aws):
    db, _ = files

    def short(cmd, **kwargs):
        result = aws.run(cmd, **kwargs)
        if cmd[1] == "s3api":
            result.stdout = json.dumps({"ContentLength": 299})
        return result

    with pytest.raises(build_snapshot.UploadError, match="299 bytes stored"):
        build_snapshot.upload([(db, "snapshot/s.sqlite")], "a-bucket", run=short)


def test_a_failed_copy_reports_what_the_cli_said(files, aws):
    db, _ = files

    def denied(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="AccessDenied\n")

    with pytest.raises(build_snapshot.UploadError, match="AccessDenied"):
        build_snapshot.upload([(db, "snapshot/s.sqlite")], "a-bucket", run=denied)


def test_no_cli_is_said_plainly(files, monkeypatch):
    db, _ = files
    monkeypatch.setattr(build_snapshot.shutil, "which", lambda name: None)
    with pytest.raises(build_snapshot.UploadError, match="not on PATH"):
        build_snapshot.upload([(db, "snapshot/s.sqlite")], "a-bucket")


@pytest.mark.parametrize(
    "size, shown",
    [
        (16_776, "16.8 KB"),  # the raw revenue pull: once printed "0.0 MB"
        (999_949, "999.9 KB"),
        (999_950, "1.0 MB"),
        (39_500_000, "39.5 MB"),
    ],
)
def test_sizes_are_printed_in_a_unit_that_shows_them(size, shown):
    assert build_snapshot._size(size) == shown
