"""Draft each site's L3 met series and CO2 Ta order (one-off seed, then edit by hand).

L3 builds exactly the series a site's L3 config lists: there is no default merge
order at run time. This drafts them, for review, with the rules L3 used to apply
itself (until 2026-12-11):

- series: for each quantity in MERGE_ORDER, its sources by class in order:
  IRGA / SONIC = the instrument's own {q}_IRGA_Av / {q}_SONIC_Av (Ta_SONIC_Av is
  calculated by L3 from Tv_SONIC_Av); slow = every unqualified sensor of the
  quantity, nearest the flux height first (ties: unlettered before lettered,
  then by name). A series that would only copy a same-named variable is left out.
- co2 Ta (for the CO2 dry mole fraction): probes within CO2_TA_TOLERANCE of the
  IRGA's height, then the sonic, then the other probes, nearest the IRGA first.

REVIEW comments mark: no Ta probe at EC height; a source whose name and height
attr disagree (by more than 1 m and 20% of the named height: names are nominal);
a source that has never reported.

    python -m tools.draft_l3_met_series [SITE ...]          # print
    python -m tools.draft_l3_met_series --write [SITE ...]  # add to L3 configs

--write appends co2 and series sections to a site's L3 config (dropping an empty
`series:` header) and skips files that already have entries under either.
"""

import argparse
import math
import re

import numpy as np
import xarray as xr
from fluxcore.services.metadata.variable_name_parser import (
    VariableNameParseError,
    parse_variable_name,
)

from infrastructure import paths
from infrastructure.paths import homogenised_zarr_dir

L3_CONFIG_DIR = paths.get_local_stream_path("configs", "site_config_files_L3")
MERGE_ORDER = {
    "Ta": ["slow", "SONIC"],
    "RH": ["slow"],
    "AH": ["IRGA", "slow"],
    "CO2": ["IRGA"],
    "Ws": ["SONIC", "slow"],
    "Wd": ["SONIC", "slow"],
    "Fsd": ["slow"],
    "Fsu": ["slow"],
    "Fld": ["slow"],
    "Flu": ["slow"],
    "Fn": ["slow"],
}
# Series L3 calculates, keyed to the L2 variable each needs.
L3_CALCULATED = {"Ta_SONIC_Av": "Tv_SONIC_Av", "CO2_IRGA_Av": "CO2c_IRGA_Av"}
# A Ta probe this close to the IRGA's height (m) counts as at EC height.
CO2_TA_TOLERANCE = 2.0


def _parsed(names):
    out = {}
    for name in names:
        try:
            p = parse_variable_name(name)
        except VariableNameParseError:
            continue
        if p.variable_type_id is None:
            out[name] = p
    return out


def slow_sensors(heights, quantity, reference_height):
    """A quantity's unqualified Av sensors, nearest reference_height first."""
    parsed = _parsed(heights)

    def key(name):
        h = heights.get(name)
        p = parsed[name]
        dist = (
            abs(h - reference_height)
            if h is not None and reference_height is not None
            else math.inf
        )
        return (dist, bool(p.horizontal_location or p.replicate), name)

    slow = [
        n
        for n, p in parsed.items()
        if p.quantity == quantity
        and p.qualifier is None
        and p.statistic_id in (None, "Av")
    ]
    return sorted(slow, key=key)


def flux_height(heights):
    """The flux measurement height (m), from the first flux variable with one."""
    for name in ("Fco2", "UxC", "Ux_SONIC_Av", "Fh"):
        if heights.get(name) is not None:
            return heights[name]
    return None


def met_series(heights):
    """{quantity: [sources]} by MERGE_ORDER (identity copies left out)."""
    series = {}
    for q, order in MERGE_ORDER.items():
        sources = []
        for cls in order:
            if cls == "slow":
                sources += slow_sensors(heights, q, flux_height(heights))
            else:
                name = f"{q}_{cls}_Av"
                if name in heights or L3_CALCULATED.get(name) in heights:
                    sources.append(name)
        if sources and sources != [q]:
            series[q] = sources
    return series


def co2_ta(heights):
    """(Ta order for the CO2 mole fraction, IRGA height, any probe at EC height)."""
    irga = heights.get("CO2c_IRGA_Av")
    slow = slow_sensors(heights, "Ta", irga)
    near = [
        n
        for n in slow
        if irga is not None
        and heights[n] is not None
        and abs(heights[n] - irga) <= CO2_TA_TOLERANCE
    ]
    sonic = ["Ta_SONIC_Av"] if "Tv_SONIC_Av" in heights else []
    return [*near, *sonic, *(n for n in slow if n not in near)], irga, bool(near)


def _reviews(ds, heights, sources):
    """REVIEW notes for a source list: name/height mismatch, never reports."""
    mismatched, silent = [], []
    for name in sources:
        m = re.search(r"_(\d+(?:\.\d+)?)m", name)
        h = heights.get(name)
        named = float(m.group(1)) if m else None
        if (
            named is not None
            and h is not None
            and abs(named - h) > max(1.0, 0.2 * named)
        ):
            mismatched.append(f"{name} ({h:g} m)")
        data = L3_CALCULATED.get(name, name)
        if data in ds and not np.isfinite(ds[data].values).any():
            silent.append(name)
    notes = []
    if mismatched:
        notes.append(f"name and height attr disagree: {', '.join(mismatched)}")
    if silent:
        notes.append(f"never reported: {', '.join(silent)}")
    return notes


def draft(site):
    """The co2 and series YAML lines for one site."""
    ds = xr.open_zarr(homogenised_zarr_dir("L2") / f"{site}_L2.zarr")
    heights = {
        v: ds[v].attrs.get("height")
        for v in ds.data_vars
        if not v.endswith("_QCFlag") and v != "crs"
    }
    lines = []
    if "CO2c_IRGA_Av" in heights:
        order, irga, at_ec = co2_ta(heights)
        lines += [
            "",
            "# Ta for the CO2 dry mole fraction, first available wins: a probe at EC",
            f"# height (within {CO2_TA_TOLERANCE:g} m of the IRGA), then the sonic, "
            "then other probes.",
        ]
        if not at_ec:
            lines.append(
                f"# REVIEW: no Ta probe within {CO2_TA_TOLERANCE:g} m of the IRGA "
                f"({irga:g} m): the sonic comes first"
            )
        lines += [f"# REVIEW: {n}" for n in _reviews(ds, heights, order)]
        lines += ["co2:", f"  Ta: [{', '.join(order)}]"]
    series = met_series(heights)
    if series:
        lines += [
            "",
            "# The met series L3 builds, and nothing else. merge: the first source",
            "# reporting wins; average: the mean of those reporting.",
            "series:",
        ]
        for q, sources in series.items():
            lines += [f"  # REVIEW: {n}" for n in _reviews(ds, heights, sources)]
            lines.append(f"  {q}: {{merge: [{', '.join(sources)}]}}")
    return lines


def write(site, lines):
    """Append the drafted sections to the site's L3 config."""
    path = L3_CONFIG_DIR / f"{site}.yml"
    text = path.read_text() if path.exists() else f"site: {site}\n"
    if re.search(r"^co2:", text, re.M) or re.search(r"^series:\n {2}\S", text, re.M):
        print(f"{site}: co2 or series already set, skipped")
        return
    text = re.sub(r"\n*^series:[ \t]*\n?\Z", "\n", text, flags=re.M).rstrip("\n")
    path.write_text(text + "\n" + "\n".join(lines) + "\n")
    print(f"{site}: written")


def main():
    """Print or write the drafts."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("sites", nargs="*")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    sites = args.sites or sorted(
        p.name[: -len("_L2.zarr")] for p in homogenised_zarr_dir("L2").glob("*_L2.zarr")
    )
    for site in sites:
        lines = draft(site)
        if args.write:
            write(site, lines)
        else:
            print(f"== {site}", *lines, sep="\n")


if __name__ == "__main__":
    main()
