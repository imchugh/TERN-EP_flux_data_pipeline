"""One-off: seed configs/data_inventory.yml from what is on disk.

Reads the raw-data folders (/store/Raw_data, /store/Raw_data_TLS), tasks.csv,
configs/site_metadata.yml (FLUXNET codes for TLS), configs/network_devices.yml and
REMOTE_COLLECTED_SITES, and writes a first inventory for review. After review
the YAML is edited by hand; this script is not meant to be rerun over it
(it refuses to overwrite unless --force).

    python -m tools.seed_inventory [--force]
"""

import argparse
import csv
import datetime as dt
import re
import sys
from pathlib import Path

import yaml

from infrastructure import config_loader, paths
from ops.devices import load_devices
from ops.inventory import DATASETS, INVENTORY_NAME, Inventory
from services.metadata.site_registry import SITE_ALIASES

RAW = Path("/store/Raw_data")
RAW_TLS = Path("/store/Raw_data_TLS")
TODAY = dt.date.today()
ACTIVE_DAYS = 45  # newest record within this many days -> still collecting
REMOTE_COLLECTED = {"CumberlandPlain"}  # mirrors tasks/transfer_tasks.py
OUT = paths.CONFIG_PATH / f"{INVENTORY_NAME}.yml"

_DATED = re.compile(r"(_\d{8}(_\d+)?)$")
_LEADING_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}_")
_BACKUP = re.compile(r"\.(\d+\.)?backup$|\.backup_\w+$|\.(\d+\.)?patch$")
_TS = re.compile(r'^"?(\d{4}-\d{2}-\d{2})[ T]\d{2}:\d{2}')

review: list[str] = []


def note(site: str, dataset: str, text: str) -> None:
    """Add a line to the review list printed at the end."""
    review.append(f"{site} / {dataset}: {text}")


def first_last(path: Path) -> tuple[dt.date | None, dt.date | None]:
    """First and last record dates of a TOA5 file (header + tail only)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(65536).decode("latin-1").splitlines()
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 8192))
            tail = fh.read().decode("latin-1").splitlines()
    except OSError:
        return None, None
    if not head or not head[0].startswith('"TOA5"'):
        return None, None
    first = next((m.group(1) for line in head[4:] if (m := _TS.match(line))), None)
    last = next((m.group(1) for line in reversed(tail) if (m := _TS.match(line))), None)
    as_date = lambda s: dt.date.fromisoformat(s) if s else None  # noqa: E731
    return as_date(first), as_date(last)


def stem(name: str) -> str:
    """File stem as the L1 config names it; dated names collapse to one stem."""
    base = _BACKUP.sub("", name)
    base = re.sub(r"\.(dat|csv|txt)$", "", base)
    return _LEADING_DATE.sub("", _DATED.sub("", base))


COMMISSIONED: dict[str, dt.date] = {}
CLOCK_RESET_BEFORE = dt.date(2000, 1, 1)


def span(
    files: list[Path], site: str | None = None
) -> tuple[dt.date | None, dt.date | None]:
    """Earliest first and latest last record date over TOA5 files.

    Dates before 2000 are logger clock-reset records, not data: ignored and
    reported. Data before the site's commissioning date is kept but reported.
    """
    dates = [first_last(f) for f in files]
    resets = sorted({a for a, _ in dates if a and a < CLOCK_RESET_BEFORE})
    if resets:
        note(site, "-", f"ignored clock-reset record dates {[str(d) for d in resets]}")
        dates = [(a if a and a >= CLOCK_RESET_BEFORE else None, b) for a, b in dates]
    floor = COMMISSIONED.get(site)
    early = sorted({a for a, _ in dates if a and floor and a < floor})
    if early:
        note(site, "-", f"records from {early[0]}, before commissioning ({floor})")
    firsts = [a for a, _ in dates if a]
    lasts = [b for _, b in dates if b]
    return (min(firsts) if firsts else None, max(lasts) if lasts else None)


def end_or_none(last: dt.date | None) -> dt.date | None:
    """`last` as an end date, or None while the dataset is still active."""
    if last is None or (TODAY - last).days <= ACTIVE_DAYS:
        return None
    return last


def tabular_entry(site, dataset, folders, *, route, cadence, max_lag, logger=None):
    """An entry for a dataset of tabular (TOA5/text) files in `folders`."""
    files = [
        f for d in folders if d.is_dir() for f in sorted(d.iterdir()) if f.is_file()
    ]
    if not files:
        return None
    start, last = span(files, site)
    stems = sorted({stem(f.name) for f in files if not f.name.endswith(".yml")})
    entry = dict(
        route=route,
        canonical="remote" if route == "operator_upload" else "local",
        start=start,
        end=end_or_none(last),
        files=stems,
        cadence=cadence,
        max_lag=max_lag,
    )
    if logger:
        entry["logger"] = logger
    if entry["end"]:
        note(site, dataset, f"no record since {last}: set as ended")
    if start is None:
        note(site, dataset, "no TOA5 file to date it from; start left empty")
    return entry


def fast_entry(site, dataset, fast_dir, tasks_row):
    """Fast data held locally: TOB3 archive, loose TOB3/Time_Series files, strays."""
    if not fast_dir.is_dir():
        return None
    tob3 = fast_dir / "TOB3"
    months = (
        sorted(p.name for p in tob3.iterdir() if p.is_dir()) if tob3.is_dir() else []
    )
    loose = [f for f in fast_dir.iterdir() if f.is_file() and f.suffix == ".dat"]
    stray_dir = fast_dir / "LoggerNet_stray"
    strays = (
        [f for f in stray_dir.iterdir() if f.is_file()] if stray_dir.is_dir() else []
    )
    if not (months or loose or strays):
        return None
    entry = dict(
        route="loggernet_pull",
        canonical="local",
        cadence="daily",
        max_lag="2d",
        retention="local_window",
    )
    if months:
        sample = next((f.name for f in sorted((tob3 / months[-1]).iterdir())), "")
        entry["pattern"] = "TOB3/%Y_%m/" + re.sub(
            r"\d{4}_\d{2}_\d{2}", "%Y_%m_%d", sample
        )
        entry["start"] = dt.date.fromisoformat(months[0].replace("_", "-") + "-01")
        last_month = dt.date.fromisoformat(months[-1].replace("_", "-") + "-01")
        entry["end"] = end_or_none(last_month + dt.timedelta(days=31))
    else:
        times = sorted(
            dt.date.fromtimestamp(f.stat().st_mtime) for f in loose + strays
        ) or [None]
        entry["start"], entry["end"] = times[0], end_or_none(times[-1])
        if loose:
            entry["pattern"] = re.sub(r"\d+", "*", loose[0].name)
        note(
            site,
            dataset,
            f"no TOB3 archive; {len(loose)} loose file(s)"
            + (f" + {len(strays)} in LoggerNet_stray" if strays else "")
            + "; dates from file times",
        )
    if (
        tasks_row
        and tasks_row.get("parse_main_fast_data") != "TRUE"
        and dataset == "flux_fast"
    ):
        waiting = (
            len(list((fast_dir / "TMP").glob("*")))
            if (fast_dir / "TMP").is_dir()
            else 0
        )
        note(
            site,
            dataset,
            "held locally but parse_main_fast_data is off"
            + (f"; {waiting} files waiting in TMP" if waiting > 2 else ""),
        )
    return entry


def tls_codes(preferred: set[str]) -> dict[str, str]:
    """FLUXNET code (dir form) -> pipeline site name.

    Metadata names go through SITE_ALIASES (WombatForest -> WombatStateForest);
    where sites share a code, the one in tasks.csv wins.
    """
    meta = config_loader.load_config_file_from_name("site_metadata")
    pipeline_name = {v: k for k, v in SITE_ALIASES.items()}
    codes: dict[str, str] = {}
    for meta_site, m in meta.items():
        site = pipeline_name.get(meta_site, meta_site)
        code = (m.get("fluxnet_id") or "").replace("-", "_")
        if code and (code not in codes or site in preferred):
            codes[code] = site
    return codes


def tls_entry(site, code):
    """A TLS dataset entry, dated from the scan timestamps in its file names."""
    data = sorted(RAW_TLS.glob(f"{code}/TLS/*/data/*.gz"))
    if not data:
        note(site, "tls", f"{code} has no data files yet")
        return dict(
            route="instrument_sftp",
            canonical="local",
            cadence="daily",
            max_lag="2d",
            pattern=f"{code}/TLS/*/data/*.gz",
        )
    stamps = sorted(
        m.group(1) for f in data if (m := re.search(r"_(\d{8})-\d{6}Z_", f.name))
    )
    as_d = lambda s: dt.date(int(s[:4]), int(s[4:6]), int(s[6:]))  # noqa: E731
    last = as_d(stamps[-1]) if stamps else None
    return dict(
        route="instrument_sftp",
        canonical="local",
        start=as_d(stamps[0]) if stamps else None,
        end=end_or_none(last),
        pattern=f"{code}/TLS/*/data/*.gz",
        cadence="daily",
        max_lag="2d",
    )


def build() -> dict:
    """Assemble the inventory dict from disk and the configs."""
    tasks = {
        r["Site"]: r for r in csv.DictReader(open(paths.CONFIG_PATH / "tasks.csv"))
    }
    vpn = {s for s in load_devices().sites()}
    codes = tls_codes(set(tasks))
    meta = config_loader.load_config_file_from_name("site_metadata")
    for site in tasks:
        m = meta.get(SITE_ALIASES.get(site, site), {})
        if m.get("date_commissioned"):
            COMMISSIONED[site] = dt.date.fromisoformat(str(m["date_commissioned"])[:10])
    inv: dict[str, dict] = {}
    for site_dir in sorted(p for p in RAW.iterdir() if p.is_dir()):
        site = site_dir.name
        row = tasks.get(site)
        remote = site in REMOTE_COLLECTED
        route = "operator_upload" if remote else "loggernet_pull"
        lag = "2d" if remote else "2h"
        ds = {}
        ds["flux_slow"] = tabular_entry(
            site,
            "flux_slow",
            [site_dir / "Flux/Slow", site_dir / "Flux/Slow_patch"],
            route=route,
            cadence="30min",
            max_lag=lag,
            logger="ec" if site in vpn else None,
        )
        ds["flux_slow_aux"] = tabular_entry(
            site,
            "flux_slow_aux",
            [site_dir / "Flux_aux/Slow"],
            route="loggernet_pull",
            cadence="30min",
            max_lag="2h",
        )
        ds["flux_fast"] = fast_entry(site, "flux_fast", site_dir / "Flux/Fast", row)
        ds["flux_fast_aux"] = fast_entry(
            site, "flux_fast_aux", site_dir / "Flux_aux/Fast", row
        )
        ds["profile"] = tabular_entry(
            site,
            "profile",
            [site_dir / "Profile"],
            route=route if remote else "loggernet_pull",
            cadence=None,
            max_lag=lag,
        )
        cos = (
            [f for f in (site_dir / "Ancillary").glob("*cosmoz*")]
            if (site_dir / "Ancillary").is_dir()
            else []
        )
        if cos:
            start, last = span(cos, site)
            ds["cosmoz"] = dict(
                route="loggernet_pull",
                canonical="local",
                start=start,
                end=end_or_none(last),
                files=sorted({stem(f.name) for f in cos}),
                cadence="1h",
                max_lag="2h",
            )
        if (site_dir / "Ancillary/CampbellSci").is_dir():
            note(site, "-", "Ancillary/CampbellSci (logger-card dump?) not inventoried")
        inv[site] = {k: v for k in DATASETS if (v := ds.get(k))}
    for code_dir in sorted(p for p in RAW_TLS.iterdir() if p.is_dir()):
        site = codes.get(code_dir.name)
        if site is None:
            note(code_dir.name, "tls", "no site has this FLUXNET code; skipped")
            continue
        inv.setdefault(site, {})["tls"] = tls_entry(site, code_dir.name)
    for site in tasks:
        if site not in inv:
            note(site, "-", "in tasks.csv but has no raw-data folder")
    return inv


def main(argv=None) -> int:
    """Seed the inventory unless one exists; print the review list."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--force", action="store_true", help="overwrite an existing inventory"
    )
    args = ap.parse_args(argv)
    if OUT.exists() and not args.force:
        print(f"{OUT} exists; edit it by hand (or --force to reseed).", file=sys.stderr)
        return 1
    inv = build()
    Inventory.model_validate(inv)  # fail before writing anything invalid
    header = (
        "# Dataset inventory: which datasets TERN holds or collects, per site\n"
        "# (facts; tasks.csv holds the switches). Schema: ops/inventory.py.\n"
        f"# Seeded {TODAY} by tools/seed_inventory.py from the raw-data folders,\n"
        "# tasks.csv and site metadata; reviewed and edited by hand since.\n\n"
    )
    body = yaml.safe_dump(inv, sort_keys=False, default_flow_style=False, width=100)
    OUT.write_text(header + body)
    print(
        f"wrote {OUT}: {len(inv)} sites, {sum(len(v) for v in inv.values())} datasets"
    )
    print("\nFor review:")
    for line in review:
        print("  -", line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
