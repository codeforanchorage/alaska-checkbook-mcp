"""Invariants on the shipped deployment configuration.

Unlike the rest of the suite, these tests read the REAL files this fork
deploys (``config-alaska-checkbook.yaml``, ``config.yaml``,
``terraform/aws/*.tfvars``) rather than fixtures. They exist because the
values below are only wrong at runtime, in production, under load -- there is
no unit under test that would otherwise notice.

Which file is authoritative: ``config.yaml`` is what ``scripts/deploy.sh``
packages, but it is GITIGNORED, so a fresh clone (and CI) does not have it.
``config-alaska-checkbook.yaml`` is the tracked source of truth. The two
must stay byte-identical; that is pinned below, and the ladder is asserted
against the tracked copy so these tests are meaningful in CI.

Scope: ``alaska_checkbook``, the only plugin this fork ships or configures.
"""

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_TRACKED = REPO_ROOT / "config-alaska-checkbook.yaml"
CONFIG_DEPLOYED = REPO_ROOT / "config.yaml"
TFVARS = REPO_ROOT / "terraform" / "aws"

# The one plugin this fork actually runs (one fork = one MCP server).
PLUGIN = "alaska_checkbook"

# API Gateway REST integrations time out at 29 seconds. This is a hard AWS
# service limit -- not a quota, not adjustable by support -- so every timeout
# underneath it must be strictly smaller. See terraform/aws/api_gateway.tf,
# which uses aws_api_gateway_rest_api.
API_GATEWAY_INTEGRATION_TIMEOUT = 29


def _load(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _tfvar_int(env: str, name: str) -> int:
    """Read a bare integer variable out of one environment's tfvars."""
    text = (TFVARS / f"{env}.tfvars").read_text(encoding="utf-8")
    match = re.search(rf"^{name}\s*=\s*(\d+)\s*$", text, re.MULTILINE)
    assert match, f"{name} not found in {env}.tfvars"
    return int(match.group(1))


class TestTimeoutLadder:
    """API Gateway (29s) > Lambda > plugin HTTP, strictly decreasing.

    Inverting any pair produces a failure mode that unit tests cannot see:

    * Lambda above the gateway -- the client gets a 504 at 29s while the
      Lambda keeps burning a reserved-concurrency slot for the remainder.
    * Plugin above the Lambda -- a hung upstream never yields a readable
      "upstream timed out" tool error; the Lambda is killed mid-flight and
      the caller gets an opaque 502.
    """

    def test_lambda_timeout_below_api_gateway_ceiling(self):
        lambda_timeout = _load(CONFIG_TRACKED)["aws"]["lambda_timeout"]
        assert lambda_timeout < API_GATEWAY_INTEGRATION_TIMEOUT, (
            f"lambda_timeout={lambda_timeout}s is at or above API Gateway's "
            f"hard {API_GATEWAY_INTEGRATION_TIMEOUT}s integration timeout"
        )

    def test_plugin_timeout_below_lambda_timeout(self):
        config = _load(CONFIG_TRACKED)
        lambda_timeout = config["aws"]["lambda_timeout"]
        plugin_timeout = config["plugins"][PLUGIN]["timeout"]
        assert plugin_timeout < lambda_timeout, (
            f"{PLUGIN} timeout={plugin_timeout}s is at or above "
            f"lambda_timeout={lambda_timeout}s"
        )

    def test_plugin_timeout_leaves_headroom_to_return(self):
        """The plugin must finish AND render its response inside the Lambda.

        data_status is the worst case: its local queries share the tool
        budget, and its one live request to the portal has a timeout of its
        own on top. Both must end before the Lambda does.
        """
        config = _load(CONFIG_TRACKED)
        plugin = config["plugins"][PLUGIN]
        headroom = config["aws"]["lambda_timeout"] - (
            plugin["timeout"] + plugin["live_check_timeout"]
        )
        assert headroom >= 5, (
            f"only {headroom}s between the plugin timeout and the Lambda "
            "timeout; a slow upstream would leave no time to format and "
            "return the error"
        )


class TestTerraformAgreesWithConfig:
    """config.yaml wins for these, but drift still misleads whoever reads
    the tfvars -- see the locals block in terraform/aws/main.tf.

    Both environments are checked: one config file feeds staging AND prod,
    so a value set there lands on both.
    """

    @pytest.mark.parametrize("env", ["staging", "prod"])
    @pytest.mark.parametrize("key", ["lambda_timeout", "lambda_memory"])
    def test_tfvars_matches_config(self, env, key):
        assert _tfvar_int(env, key) == _load(CONFIG_TRACKED)["aws"][key], (
            f"{key} differs between config-alaska-checkbook.yaml "
            f"(authoritative) and {env}.tfvars; main.tf reads the config "
            f"first, so the tfvars value is silently ignored"
        )


class TestConfigCopiesInSync:
    """The tracked config and the deployed config must be identical.

    deploy.sh packages ``config.yaml``, which is gitignored;
    ``config-alaska-checkbook.yaml`` is the tracked copy that code review
    actually sees. Nothing enforces the relationship at deploy time, so a fix
    applied to only one of them ships half-applied -- or, worse, is reviewed
    in one file and deployed from the other.
    """

    def test_identical(self):
        if not CONFIG_DEPLOYED.exists():
            pytest.skip(
                "config.yaml is gitignored and absent (fresh clone / CI); "
                "the tracked copy is asserted on directly"
            )
        assert CONFIG_DEPLOYED.read_bytes() == CONFIG_TRACKED.read_bytes(), (
            "config.yaml and config-alaska-checkbook.yaml have drifted "
            "apart; deploy.sh ships config.yaml"
        )


API_GATEWAY_TF = REPO_ROOT / "terraform" / "aws" / "api_gateway.tf"


class TestCapacity:
    """Throttle and concurrency settings that only bite under real load.

    The sizing invariants are asserted on prod only: staging deliberately
    runs a reserved concurrency (5) below its burst (10).
    """

    def test_stage_throttle_reads_the_tfvars(self):
        """The stage-wide method settings must use the tfvars, not literals.

        They are the ONLY throttle on the unkeyed public /mcp route (the
        usage plan applies to API-key requests). They were once hard-coded
        to 10/5, so raising api_*_limit in prod.tfvars silently changed
        nothing for real users.
        """
        text = API_GATEWAY_TF.read_text(encoding="utf-8")
        block = re.search(
            r'resource "aws_api_gateway_method_settings" "mcp_post" \{.*?\n\}',
            text,
            re.DOTALL,
        )
        assert block, "aws_api_gateway_method_settings.mcp_post not found"
        body = block.group(0)
        assert re.search(r"throttling_burst_limit\s*=\s*var\.api_burst_limit", body)
        assert re.search(r"throttling_rate_limit\s*=\s*var\.api_rate_limit", body)

    def test_burst_at_least_rate(self):
        assert _tfvar_int("prod", "api_burst_limit") >= _tfvar_int(
            "prod", "api_rate_limit"
        )

    def test_reserved_concurrency_covers_burst(self):
        """Every request the gateway admits in a burst should find a Lambda
        slot; otherwise the overflow surfaces as Lambda throttles (502s)
        rather than clean gateway 429s."""
        assert _tfvar_int("prod", "lambda_reserved_concurrency") >= _tfvar_int(
            "prod", "api_burst_limit"
        )

    def test_staging_throttle_unchanged_by_the_wiring(self):
        """Staging's tfvars must equal the literals the method settings used
        to carry, so wiring in the variables changed prod only."""
        assert _tfvar_int("staging", "api_rate_limit") == 5
        assert _tfvar_int("staging", "api_burst_limit") == 10
