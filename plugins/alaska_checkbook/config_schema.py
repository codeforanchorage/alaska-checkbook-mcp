"""Pydantic configuration schema for the Checkbook Alaska plugin."""

from typing import List

from pydantic import BaseModel, ConfigDict, Field, field_validator


class AlaskaCheckbookPluginConfig(BaseModel):
    """Configuration for the Checkbook Alaska plugin.

    The field semantics (which column is the payee, which the dollar
    measure) are structural to this dataset and live in the ``FIELDS``
    registry in plugin.py; they are not configurable.
    """

    enabled: bool = Field(default=False, description="Whether plugin is enabled")
    snapshot_path: str = Field(
        default="data/alaska_checkbook.sqlite",
        description=(
            "SQLite snapshot built by scripts/build_snapshot.py. A relative "
            "path is resolved against the package root (the directory "
            "holding plugins/), which is the repo root locally and "
            "/var/task in the Lambda."
        ),
    )
    # A whole tool call is a few local SQLite queries (well under a
    # second). The budget only exists so a pathological WHERE cannot run
    # to the Lambda timeout.
    timeout: int = Field(
        default=10,
        ge=1,
        le=25,
        description="Time budget for one whole tool call, in seconds",
    )
    live_check_timeout: float = Field(
        default=10.0,
        gt=0,
        le=15,
        description=(
            "Timeout for data_status's live requests to the portal (the "
            "two datasets' metadata, fetched in parallel). "
            "timeout + live_check_timeout must stay under lambda_timeout."
        ),
    )
    aggregate_vendors: List[str] = Field(
        default_factory=lambda: ["Miscellaneous Benefits"],
        description=(
            "Vendor names that are pooled confidential payments, not "
            "payees. Flagged wherever they appear in a ranking."
        ),
    )

    @field_validator("snapshot_path")
    @classmethod
    def validate_snapshot_path(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("snapshot_path cannot be empty")
        return v.strip()

    model_config = ConfigDict(extra="forbid")
