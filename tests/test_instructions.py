"""The shipped configuration: its ``instructions`` block and what it packages.

The instructions reach every client in ``initialize``, before any tool
call, and they state dated facts (which fiscal years are held, through
which date). Those facts go stale the moment the snapshot is rebuilt, so
they are checked against the snapshot file whenever it is present.
"""

import re
from pathlib import Path

import pytest
import yaml

from plugins.alaska_checkbook import snapshot
from plugins.alaska_checkbook.config_schema import AlaskaCheckbookPluginConfig
from plugins.alaska_checkbook.plugin import AlaskaCheckbookPlugin

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG = yaml.safe_load(
    (REPO_ROOT / "config-alaska-checkbook.yaml").read_text(encoding="utf-8")
)
INSTRUCTIONS = CONFIG["instructions"]
PLUGIN_CONFIG = CONFIG["plugins"]["alaska_checkbook"]
SNAPSHOT = REPO_ROOT / PLUGIN_CONFIG["snapshot_path"]


class TestInstructions:
    @pytest.mark.parametrize(
        "phrase",
        [
            "UNAUDITED",
            "snapshot",
            "NOT PUBLISHED HERE",
            "July 1 of N-1",
            "Permanent Fund Dividend",
            "payroll",
            "Miscellaneous Benefits",
            "unnormalized",
            "NET",
            "no contract, purchase-order or bid field",
            "private individuals",
            "spending_stats(group_by=['department']",
            "search_by_vendor(name='anchorage')",
            "Anchorage Municipal Checkbook server",
            "AS 37.05.210",
            "Alaska Legislature server",
            "NOT total state revenue",
            "FUND ONLY",
        ],
    )
    def test_states_each_trap_and_route(self, phrase):
        assert phrase in " ".join(INSTRUCTIONS.split())

    def test_names_only_tools_that_exist(self):
        real = {tool.name for tool in AlaskaCheckbookPlugin({}).get_tools()}
        for name in real:
            assert name in INSTRUCTIONS
        # Tools of the Anchorage server this one was forked from.
        for gone in ("list_tables", "get_table_schema"):
            assert gone not in INSTRUCTIONS

    def test_versions_agree(self):
        assert CONFIG["server_version"] == AlaskaCheckbookPlugin.plugin_version

    def test_plugin_config_validates(self):
        AlaskaCheckbookPluginConfig(**PLUGIN_CONFIG)

    def test_exactly_one_plugin_is_enabled(self):
        enabled = [n for n, c in CONFIG["plugins"].items() if c.get("enabled")]
        assert enabled == ["alaska_checkbook"]


@pytest.mark.skipif(
    not SNAPSHOT.exists(), reason="snapshot not built (fresh clone / CI)"
)
class TestInstructionsMatchTheSnapshot:
    """After a rebuild these fail until the instructions are updated."""

    @pytest.fixture(scope="class")
    def meta(self):
        conn = snapshot.connect_ro(SNAPSHOT)
        try:
            return snapshot.read_meta(conn)
        finally:
            conn.close()

    def test_years_held(self, meta):
        years = [y["fiscal_year"] for y in meta["years"]]
        stated = sorted({int(y) for y in re.findall(r"FY(20\d\d)", INSTRUCTIONS)})
        assert set(years) <= set(stated), (
            f"the snapshot holds {years}; the instructions mention {stated}"
        )
        held_line = re.search(r"Years held: (.+?)\.", INSTRUCTIONS, re.S).group(1)
        assert sorted(int(y) for y in re.findall(r"FY(20\d\d)", held_line)) == years

    def test_pull_date(self, meta):
        assert f"pulled {meta['info']['pulled_at'][:10]}" in INSTRUCTIONS

    def test_last_payment_date_of_the_newest_year(self, meta):
        assert f"through {meta['years'][-1]['max_date']}" in " ".join(
            INSTRUCTIONS.split()
        )

    def test_revenue_months_held(self, meta):
        label = AlaskaCheckbookPlugin._month_label
        revenue = meta["revenue_years"]
        assert revenue, "the snapshot holds no revenue"
        span = f"from {label(revenue[0]['first_month'])} through {label(revenue[-1]['last_month'])}"
        assert span in " ".join(INSTRUCTIONS.split())

    def test_aggregate_share_is_about_right(self, meta):
        conn = snapshot.connect_ro(SNAPSHOT)
        pooled, total = conn.execute(
            "SELECT SUM(CASE WHEN vendor = 'Miscellaneous Benefits' THEN "
            "amount_cents END), SUM(amount_cents) FROM payments"
        ).fetchone()
        conn.close()
        stated = int(re.search(r"about (\d+)% of dollars", INSTRUCTIONS).group(1))
        assert abs(100 * pooled / total - stated) <= 3


class TestPackaging:
    DEPLOY = (REPO_ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")

    def test_deploy_packages_the_snapshot_where_the_config_points(self):
        assert f'SNAPSHOT="{PLUGIN_CONFIG["snapshot_path"]}"' in self.DEPLOY
        assert 'cp "$SNAPSHOT" "$PACKAGE_DIR/data/"' in self.DEPLOY
        assert "scripts/check_snapshot.py" in self.DEPLOY

    def test_deploy_uses_this_servers_workspaces(self):
        assert 'TF_WORKSPACE="alaska-checkbook-prod"' in self.DEPLOY
        assert 'TF_WORKSPACE="alaska-checkbook-staging"' in self.DEPLOY

    def test_prod_tfvars(self):
        text = (REPO_ROOT / "terraform" / "aws" / "prod.tfvars").read_text("utf-8")
        for line in (
            'lambda_name = "alaska-checkbook-mcp-prod"',
            'aws_region  = "us-west-2"',
            'custom_domain = "alaska-checkbook.codeforanchorage.org"',
        ):
            assert line in text

    def test_state_bucket_is_this_servers_own(self):
        text = (REPO_ROOT / "terraform" / "aws" / "backend.tf").read_text("utf-8")
        assert 'bucket         = "alaska-checkbook-opencontext-tfstate"' in text
        assert 'key            = "terraform.tfstate"' in text
        assert 'dynamodb_table = "terraform-state-lock"' in text

    def test_the_data_directory_is_not_tracked(self):
        ignore = (REPO_ROOT / ".gitignore").read_text("utf-8").splitlines()
        assert "data/" in ignore
