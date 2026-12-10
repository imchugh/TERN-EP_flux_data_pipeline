"""Draft each site's L3 soil_arrays from its L2 store (one-off seed, then edit by hand).

L3 has no default pairing of heat flux plates with soil sensors: each site's L3
config names its arrays explicitly. This drafts them, for review, by matching names:

- one array per plate, keyed by its horizontal-location letter (and
  replicate number, where a letter has several plates);
- per Ts/Sws, one candidate per letter (and replicate): its sensor in the
  layer above the plate (depth <= plate depth) nearest the layer's middle,
  else its shallowest;
- candidates in the layer above the plate before any below it; within that,
  the plate's own letter, then unlettered sensors, then other plates' letters,
  then other letters (profiles), nearest letter first;
- below-plate sensors only where no sensor sits above the plate;
- at most MAX_SENSORS per list: the first is the array's own, the rest fallbacks.

    python -m tools.draft_l3_soil_arrays [SITE ...]          # print
    python -m tools.draft_l3_soil_arrays --write [SITE ...]  # add to L3 configs

--write adds a soil_arrays section to a site's L3 config (creating the file if
needed, before its `series:` line if it has one) and skips files that have one.
"""

import argparse

import xarray as xr
from fluxcore.services.metadata.variable_name_parser import (
    VariableNameParseError,
    parse_variable_name,
)

from infrastructure import paths
from infrastructure.paths import homogenised_zarr_dir

L3_CONFIG_DIR = paths.get_local_stream_path("configs", "site_config_files_L3")
MAX_SENSORS = 3
# Flag (for review) an array's own sensor more than this far below its plate (m).
REVIEW_BELOW = 0.05


def _soil_sensors(names):
    """{quantity: [(name, depth, letter)]} for the plain Fg/Ts/Sws variables."""
    out = {"Fg": [], "Ts": [], "Sws": []}
    for name in names:
        try:
            p = parse_variable_name(name)
        except VariableNameParseError:
            continue
        if (
            p.quantity in out
            and p.vertical_location
            and not (p.qualifier or p.statistic_id or p.variable_type_id)
        ):
            depth = float(p.vertical_location.rstrip("m"))
            out[p.quantity].append((name, depth, p.horizontal_location, p.replicate))
    return out


def _choose(sensors, plate_depth, letter, plate_letters):
    """Ts or Sws for one plate: its array's sensor first, then fallbacks."""

    def below(s):
        return s[1] > plate_depth

    def score(s):
        return (below(s), abs(s[1] - plate_depth / 2), s[0])

    by_letter = {}  # one candidate per letter and replicate
    for s in sensors:
        by_letter.setdefault((s[2], s[3]), []).append(s)

    def rank(x):
        """The array's own letter, then unlettered, other plates, profiles."""
        if x == letter:
            tier = 0
        elif x is None:
            tier = 1
        else:
            tier = 2 if x in plate_letters else 3
        distance = abs(ord(x) - ord(letter)) if x and letter else 0
        return (tier, distance, x or "")

    best = [min(group, key=score) for group in by_letter.values()]
    best.sort(key=lambda s: (below(s), rank(s[2]), s[3] or "", score(s)))
    if not best:
        return []
    # Sensors in the layer above the plate first; below it only if none is.
    return [s[0] for s in best if below(s) <= below(best[0])][:MAX_SENSORS]


def _depth_of(name):
    return float(parse_variable_name(name).vertical_location.rstrip("m"))


def draft_site(names):
    """The drafted soil_arrays for one store's variable names."""
    sensors = _soil_sensors(names)
    plate_letters = {s[2] for s in sensors["Fg"]}
    arrays = {}
    for name, depth, letter, _ in sorted(
        sensors["Fg"], key=lambda s: (s[2] or "", s[0])
    ):
        replicate = parse_variable_name(name).replicate or ""
        arrays[f"{letter}{replicate}" if letter else name] = {
            "Fg": name,
            **{
                q: _choose(sensors[q], depth, letter, plate_letters)
                for q in ("Ts", "Sws")
            },
        }
    return arrays


def to_yaml(arrays):
    """The soil_arrays section as YAML text, one line per array."""
    lines = ["soil_arrays:"]
    for key, a in arrays.items():
        notes = [f"no {q} sensor found" for q in ("Ts", "Sws") if not a[q]]
        notes += [
            f"{a[q][0]} is below the plate"
            for q in ("Ts", "Sws")
            if a[q] and _depth_of(a[q][0]) > _depth_of(a["Fg"]) + REVIEW_BELOW
        ]
        note = f"  # REVIEW: {'; '.join(notes)}" if notes else ""
        lines.append(
            f"  {key}: {{Fg: {a['Fg']}, Ts: [{', '.join(a['Ts'])}], "
            f"Sws: [{', '.join(a['Sws'])}]}}{note}"
        )
    return "\n".join(lines) + "\n"


HEADER = """\
# L3 config for {site}: deltas over fluxcore's configs/l3/_l3_defaults.yml (DRAFT).
#
# soil_arrays drafted by tools/draft_l3_soil_arrays.py from the L2 store's
# variable names ({date}): review against the site's installation.

site: {site}
"""


def write(site, block, date):
    """Add the soil_arrays block to the site's L3 config; False if it has one."""
    path = L3_CONFIG_DIR / f"{site}.yml"
    text = path.read_text() if path.exists() else HEADER.format(site=site, date=date)
    if "\nsoil_arrays:" in text:
        return False
    if "\nseries:" in text:
        head, tail = text.split("\nseries:", 1)
        text = f"{head}\n{block}\nseries:{tail}"
    else:
        text = f"{text.rstrip()}\n\n{block}"
    path.write_text(text)
    return True


def main():
    """Print or write the drafts."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("sites", nargs="*")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()

    from datetime import date

    stores = sorted(homogenised_zarr_dir("L2").glob("*_L2.zarr"))
    for store in stores:
        site = store.name.removesuffix("_L2.zarr")
        if args.sites and site not in args.sites:
            continue
        arrays = draft_site(xr.open_zarr(store).data_vars)
        if not arrays:
            print(f"# {site}: no heat flux plates\n")
            continue
        block = to_yaml(arrays)
        if args.write:
            done = write(site, block, date.today().isoformat())
            print(f"{site}: {'written' if done else 'has soil_arrays, skipped'}")
        else:
            print(f"# {site}\n{block}")


if __name__ == "__main__":
    main()
