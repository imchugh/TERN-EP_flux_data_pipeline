"""The dataset inventory: which datasets TERN holds or collects, per site.

Facts, not switches: ``configs/data_inventory.yml`` says what exists (each
site's datasets, how they arrive, which copy is the original, how long they
are kept); ``configs/tasks.csv`` says what runs. Sites with no data held
here (closed before the project, or never collected) are absent; they stay in
``configs/site_metadata.yml`` only. ``tests/test_inventory.py`` checks the
inventory against the site metadata, the L1 configs, ``tasks.csv`` and the
raw-data folders.

File shape::

    <Site>:
      <dataset>:          # one of DATASETS
        route: ...        # Route
        canonical: local  # or remote
        start: 2011-01-01
        end: null         # set once collection stops
        ...
"""

import datetime as dt
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, RootModel, model_validator

from infrastructure.config_loader import load_config_file_from_name

INVENTORY_NAME = "data_inventory"

# Dataset keys. Raw-data datasets map to paths.yml streams for their
# locations (flux_slow_aux has no stream yet: Flux_aux/Slow at Boyagin and
# Gingin); dendro is reserved for dendrometry.
DATASETS = (
    "flux_slow",
    "flux_slow_aux",
    "flux_fast",
    "flux_fast_aux",
    "profile",
    "cosmoz",
    "tls",
    "dendro",
)
Dataset = Literal[
    "flux_slow",
    "flux_slow_aux",
    "flux_fast",
    "flux_fast_aux",
    "profile",
    "cosmoz",
    "tls",
    "dendro",
]


class Route(StrEnum):
    """How a dataset reaches TERN."""

    LOGGERNET_PULL = "loggernet_pull"  # LoggerNet on this VM collects it
    LOGGER_PUSH = "logger_push"  # the logger pushes it (SFTP); planned
    INSTRUMENT_SFTP = "instrument_sftp"  # an instrument uploads by SFTP (TLS)
    OPERATOR_UPLOAD = "operator_upload"  # the site operator uploads it remotely


class Retention(StrEnum):
    """How long the local copy is kept."""

    FOREVER = "forever"
    LOCAL_WINDOW = "local_window"  # rolling 12 months once verified offsite


class DatasetEntry(BaseModel):
    """One dataset of one site."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    route: Route
    canonical: Literal["local", "remote"] = "local"
    start: dt.date | None = None
    end: dt.date | None = None
    files: list[str] = []  # file stems (as the L1 config's `file:` names them)
    # The tables the sync audit checks: regular tables still being collected.
    # Tables written only on change (Status, Notes, Const, Param, tip timers)
    # and 1-minute or faster tables are left out: the logger API gives the
    # same information. Datasets of dated files (pattern) are audited whole.
    audit: list[str] = []
    pattern: str | None = None  # glob for datasets of many dated files
    cadence: str | None = None  # expected record or file interval, e.g. 30min
    max_lag: str | None = None  # acceptable delay before the audit flags it
    logger: str | None = (
        None  # logger name in the site's configs/network_devices.yml entry
    )
    retention: Retention = Retention.FOREVER
    note: str | None = None

    @model_validator(mode="after")
    def _check(self) -> "DatasetEntry":
        if self.start and self.end and self.end < self.start:
            raise ValueError(f"end {self.end} is before start {self.start}")
        unknown = [t for t in self.audit if t not in self.files]
        if unknown:
            raise ValueError(f"audit names tables not in files: {unknown}")
        if (self.route == Route.OPERATOR_UPLOAD) != (self.canonical == "remote"):
            raise ValueError(
                "an operator-uploaded dataset's original is the remote copy, "
                "and only such a dataset's"
            )
        return self


class Inventory(RootModel[dict[str, dict[Dataset, DatasetEntry]]]):
    """The whole inventory: site -> dataset -> entry."""

    def sites(self) -> list[str]:
        """Site names, sorted."""
        return sorted(self.root)

    def datasets(self, site: str) -> dict[str, DatasetEntry]:
        """A site's datasets ({} for a site not in the inventory)."""
        return dict(self.root.get(site, {}))

    def has(self, site: str, dataset: str) -> bool:
        """Whether the site holds that dataset."""
        return dataset in self.root.get(site, {})


def load_inventory(name: str = INVENTORY_NAME) -> Inventory:
    """Load and validate ``configs/<name>.yml``."""
    return Inventory.model_validate(load_config_file_from_name(name) or {})
