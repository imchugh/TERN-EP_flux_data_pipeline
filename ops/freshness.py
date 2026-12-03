"""Freshness audit (sync audit phase 2): how far behind each copy of each dataset is.

For every dataset in the inventory (``configs/data_inventory.yml``) that is
still being collected, this finds the newest record in each copy:

- **logger**: the newest record of the table on the datalogger, via its HTTP
  API (``LoggerClient``), for tables collected from a logger;
- **local**: the newest record in the copy on this VM;
- **UQRDM**: the newest record in the copy on UQRDM, where the dataset has one.

and compares each hop with the dataset's ``max_lag``. Information only: it
changes nothing. Tables come from each dataset's ``audit`` list; datasets of
dated files (fast data, TLS) are audited whole, by their newest file.

Timestamps are compared on the logger's own clock (site standard time): the
logger -> local hop compares two logger timestamps, and the local copy's age is
taken against the site's current standard time.

Run ``python -m ops.freshness`` for a report; ``--json`` writes the state file.
"""

import argparse
import csv
import datetime as dt
import fnmatch
import io
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

import pandas as pd

from fluxtools import record_index
from fluxtools.datetime_utils import get_UTC_offset
from infrastructure import config_loader, credentials, paths, rclone_transfer
from infrastructure.external_io import HTTPRequestError
from infrastructure.logger_functions import LoggerClient
from infrastructure.site_aliases import SITE_ALIASES
from ops.devices import NetworkDevices, load_devices
from ops.inventory import DatasetEntry, Inventory, Route, load_inventory

logger = logging.getLogger(__name__)

# Where each table-based dataset sits under a site's raw-data folder, and the
# paths.yml stream holding its UQRDM copy (None: no UQRDM copy).
TABLE_DIRS = {
    "flux_slow": ("Flux/Slow", "flux_slow"),
    "flux_slow_aux": ("Flux_aux/Slow", None),
    "profile": ("Profile", "profile"),
    "cosmoz": ("Ancillary", None),
}
# Datasets of dated files: their paths.yml resource and stream.
FILE_STREAMS = {
    "flux_fast": ("raw_data", "flux_fast"),
    "flux_fast_aux": ("raw_data", "flux_fast_aux"),
    "tls": ("raw_data_tls", "tls"),
}

# Raw data reaches UQRDM by a nightly push (02:00), so a UQRDM copy may run a
# day behind before it's late, whatever the dataset's own max_lag.
REMOTE_ALLOWANCE = pd.Timedelta("2D")

# Bytes read from a file's end to find its newest record: several long
# records even for wide tables.
TAIL_BYTES = 65536
HEAD_BYTES = 16384

# A dated file holds its day's records, so its newest record is the day's end.
DAY = pd.Timedelta("1D")

STATE_FILE = "freshness.json"
REPORT_FILE = "freshness_report.md"
CSV_FILE = "freshness_report.csv"
HISTORY_DIR = "freshness_history"

OK, LATE, UNKNOWN = "ok", "late", "unknown"


@dataclass
class Copy:
    """The newest record found in one copy, or why it couldn't be found."""

    newest: str | None = None  # ISO timestamp (logger clock)
    source: str | None = None  # file, remote path or logger address read
    error: str | None = None
    note: str | None = None  # something worth knowing that isn't an error


@dataclass
class Result:
    """Freshness of one table or one dated-file dataset at one site."""

    site: str
    dataset: str
    name: str  # table (file stem) or the dataset's file pattern
    max_lag: str | None
    logger: Copy | None = None
    local: Copy = field(default_factory=Copy)
    remote: Copy | None = None
    status: dict[str, str] = field(default_factory=dict)
    lag: dict[str, str] = field(default_factory=dict)
    lag_hours: dict[str, float] = field(default_factory=dict)

    @property
    def worst(self) -> str:
        """The worst hop status: late > unknown > ok."""
        values = set(self.status.values())
        return LATE if LATE in values else UNKNOWN if UNKNOWN in values else OK


# Newest record in a copy -------------------------------------------------------------


def _toa5_newest(head: bytes, tail: bytes, source: str) -> pd.Timestamp | None:
    """Newest timestamp in a TOA5 file from its first and last bytes."""
    lines = tail.splitlines(keepends=True)
    if len(tail) < TAIL_BYTES:  # the whole file, header included
        idx = record_index.index_toa5_lines(lines, source=source)
    else:  # starts mid-file: the header comes from the head
        header = record_index.read_toa5_header(head.splitlines(keepends=True))
        idx = record_index.index_toa5_lines(lines, source=source, header=header)
    last = idx.last
    return None if last is None else pd.Timestamp(last)


def _is_toa5(head: bytes) -> bool:
    return head.startswith(b'"TOA5"')


def _local_table_newest(path: Path) -> pd.Timestamp | None:
    """Newest record in a local TOA5 or EddyPro file."""
    with open(path, "rb") as fh:
        head = fh.read(HEAD_BYTES)
        if not _is_toa5(head):
            return _eddypro_newest(path.read_bytes(), str(path))
        size = path.stat().st_size
        fh.seek(max(0, size - TAIL_BYTES))
        tail = fh.read()
    return _toa5_newest(head, tail, str(path))


def _eddypro_newest(content: bytes, source: str) -> pd.Timestamp | None:
    idx = record_index.index_eddypro_lines(content.splitlines(keepends=True), source)
    return None if idx.last is None else pd.Timestamp(idx.last)


def _remote_table_newest(remote_file: str) -> pd.Timestamp | None:
    """Newest record in a remote TOA5 file, from its head and tail only."""
    head = rclone_transfer.cat_remote(remote_file, head=HEAD_BYTES)
    if not _is_toa5(head):
        return _eddypro_newest(rclone_transfer.cat_remote(remote_file), remote_file)
    tail = rclone_transfer.cat_remote(remote_file, tail=TAIL_BYTES)
    return _toa5_newest(head, tail, remote_file)


def _find_local_table(directory: Path, stem: str) -> Path | None:
    """The local file holding a table.

    ``<stem>.dat`` or ``.txt``, else the newest-named file of its family
    (operator uploads name files by date, e.g.
    ``2026-12-01_AIU-2095_EP-Summary.txt``).
    """
    for suffix in (".dat", ".txt"):
        if (directory / f"{stem}{suffix}").is_file():
            return directory / f"{stem}{suffix}"
    family = sorted(p for p in directory.glob(f"*{stem}*") if p.is_file())
    return family[-1] if family else None


def _remote_family_file(remote_dir: str, stem: str) -> str | None:
    """The remote counterpart of a table: same naming rule as locally."""
    names = sorted(e["Name"] for e in rclone_transfer.list_remote(remote_dir))
    for suffix in (".dat", ".txt"):
        if f"{stem}{suffix}" in names:
            return f"{remote_dir}/{stem}{suffix}"
    family = [n for n in names if stem in n and not n.startswith(".~lock")]
    return f"{remote_dir}/{family[-1]}" if family else None


# Logger hop ---------------------------------------------------------------------------


def _toa5_station_and_table(path: Path) -> tuple[str, str, str] | None:
    """(station name, serial, table name) from a TOA5 file's first header line."""
    with open(path, "rb") as fh:
        first = fh.readline()
    if not _is_toa5(first):
        return None
    fields = record_index.read_toa5_header([first, b"", b"", b""])[0]
    return fields[1], fields[3], fields[7]


def _logger_name(
    site: str, station: str, serial: str, devices: NetworkDevices
) -> str | None:
    """The registry logger a file came from: by station-name suffix, else serial."""
    loggers = devices.root[site].loggers if site in devices.root else {}
    suffix = station.split("_", 1)[1].lower() if "_" in station else station.lower()
    if suffix in loggers:
        return suffix
    for name, lg in loggers.items():
        if lg.serial and lg.serial == serial:
            return name
    return None


def _logger_newest(
    site: str,
    logger_name: str,
    tables: list[tuple[str, str, str]],
    devices: NetworkDevices,
) -> dict[str, Copy]:
    """Newest record of each table on one logger: {table: Copy}.

    The logger that answers must be the one the file came from: its serial
    must match the file header's or the device registry's, or its station
    name the header's. (A logger's own station name is set in its program
    and often differs from the LoggerNet name in the header, so the serial
    comes first.) An address that reaches another logger, e.g. through a
    shared PakBus connection point, is reported rather than trusted.
    """
    out = {}
    try:
        ip, _ = devices.logger_endpoint(site, logger_name)
    except (KeyError, ValueError) as exc:
        return {t: Copy(error=f"no address: {exc}") for t, _, _ in tables}
    registry_serial = devices.root[site].loggers[logger_name].serial
    auth = credentials.get_login("LOGGERS", site, logger_name, required=False)
    with LoggerClient(ip_addr=ip, auth=auth) as client:
        for table, station, serial in tables:
            try:
                reply = client.request(
                    "dataquery", uri=f"dl:{table}", mode="most-recent", p1=1
                )
                env = reply.get("head", {}).get("environment", {})
                answer_serial = str(env.get("serial_no", ""))
                answer_station = str(env.get("station_name", ""))
                serials = {serial, str(registry_serial or "")} - {""}
                if not (
                    answer_serial in serials
                    or answer_station.lower() == station.lower()
                ):
                    out[table] = Copy(
                        source=ip,
                        error=f"{ip} answers as {answer_station} (serial "
                        f"{answer_serial}), not {station} ({serial})",
                    )
                    continue
                note = None
                if answer_serial != serial:
                    note = (
                        f"logger serial {answer_serial}; the file header says "
                        f"{serial} (logger replaced?)"
                    )
                data = reply.get("data") or []
                newest = pd.Timestamp(data[-1]["time"]) if data else None
                out[table] = Copy(newest=_iso(newest), source=ip, note=note)
            except HTTPRequestError as exc:  # unreachable, refused, timed out
                # the rest of this logger's tables would fail the same way
                for rest, _, _ in tables:
                    out.setdefault(rest, Copy(source=ip, error=_short(exc)))
                break
            except Exception as exc:  # e.g. an unexpected reply for one table
                out[table] = Copy(source=ip, error=_short(exc))
    return out


# Dated-file datasets ------------------------------------------------------------------


def _pattern_glob(pattern: str) -> str:
    """A strftime file pattern as a glob (``%Y_%m`` -> ``*_*``)."""
    return re.sub(r"%[A-Za-z]", "*", pattern)


def _matches_strftime(name: str, pattern: str) -> bool:
    """Whether a name parses with a strftime pattern."""
    try:
        dt.datetime.strptime(name, pattern)
    except ValueError:
        return False
    return True


def _file_date(name: str, pattern: str) -> pd.Timestamp | None:
    """Date encoded in a file name by a strftime pattern, if it has one."""
    if "%" not in pattern:
        return None
    # The file name alone: folder levels repeat the date fields (TOB3/%Y_%m/...),
    # which strptime refuses.
    try:
        return pd.Timestamp(
            dt.datetime.strptime(name.rsplit("/", 1)[-1], pattern.rsplit("/", 1)[-1])
        )
    except ValueError:
        return None


def _local_files_newest(
    root: Path, pattern: str
) -> tuple[pd.Timestamp | None, str | None]:
    """Newest file of a dated-file dataset: by the date in its name, else mtime."""
    files = [p for p in root.glob(_pattern_glob(pattern)) if p.is_file()]
    if not files:
        return None, None
    dated = [
        (d, p) for p in files if (d := _file_date(str(p.relative_to(root)), pattern))
    ]
    if dated:
        d, p = max(dated)
        return d + DAY, str(p)
    p = max(files, key=lambda f: f.stat().st_mtime)
    return pd.Timestamp(p.stat().st_mtime, unit="s"), str(p)


def _remote_files_newest(
    remote_root: str, pattern: str
) -> tuple[pd.Timestamp | None, str | None]:
    """Remote counterpart of ``_local_files_newest`` (mtime from rclone)."""
    glob = _pattern_glob(pattern)
    top = glob.split("/", 1)[0]
    # Dated layouts (TOB3/%Y_%m/...): list only the newest two month folders.
    if "%" in pattern and "/" in pattern:
        # only folders named by the pattern (stray folders sort after months)
        folder = pattern.split("/")[1]
        dirs = sorted(
            d
            for d in rclone_transfer.list_remote_dirs(f"{remote_root}/{top}")
            if _matches_strftime(d, folder)
        )[-2:]
        entries = []
        for d in dirs:
            entries += [
                {**e, "Path": f"{top}/{d}/{e['Path']}"}
                for e in rclone_transfer.list_remote(f"{remote_root}/{top}/{d}")
            ]
    else:
        entries = rclone_transfer.list_remote(remote_root, recursive=True)
    matched = [e for e in entries if fnmatch.fnmatch(e["Path"], glob)]
    if not matched:
        return None, None
    dated = [(d, e["Path"]) for e in matched if (d := _file_date(e["Path"], pattern))]
    if dated:
        d, p = max(dated)
        return d + DAY, f"{remote_root}/{p}"
    e = max(matched, key=lambda e: e["ModTime"])
    return pd.Timestamp(e["ModTime"]).tz_convert(None), f"{remote_root}/{e['Path']}"


# Audit --------------------------------------------------------------------------------


def _iso(ts: pd.Timestamp | None) -> str | None:
    return None if ts is None or pd.isna(ts) else ts.isoformat(sep=" ")


def _short(exc: Exception) -> str:
    """A one-line reason, classifying the usual logger and rclone failures."""
    text = str(exc)
    if isinstance(exc, HTTPRequestError):
        if "401" in text:
            return "logger login refused (401)"
        if "timed out" in text.lower() or "timeout" in text.lower():
            return "logger timed out"
        return "logger unreachable"
    lines = text.strip().splitlines()
    return f"{type(exc).__name__}: {lines[0][:160]}" if lines else type(exc).__name__


def _fmt_lag(gap: pd.Timedelta) -> str:
    """A lag as '0 min', '45 min', '14 h' or '3 d 2 h'."""
    minutes = int(gap.total_seconds() // 60)
    if minutes < 120:
        return f"{minutes} min"
    hours = minutes // 60
    return f"{hours} h" if hours < 48 else f"{hours // 24} d {hours % 24} h"


def _site_now(site: str, metadata: dict) -> pd.Timestamp:
    """The site's current standard time (loggers run on standard time)."""
    entry = metadata.get(SITE_ALIASES.get(site, site)) or {}
    offset = get_UTC_offset(entry["time_zone"], offset_as_delta=True)
    return pd.Timestamp(dt.datetime.now(dt.UTC).replace(tzinfo=None) + offset)


def _judge(result: Result, entry: DatasetEntry, now: pd.Timestamp) -> Result:
    """Set each hop's status and lag."""
    max_lag = pd.Timedelta(entry.max_lag) if entry.max_lag else None
    local = pd.Timestamp(result.local.newest) if result.local.newest else None

    def judge(hop: str, gap: pd.Timedelta | None, allowed: pd.Timedelta | None) -> None:
        if gap is None:
            result.status[hop] = UNKNOWN
            return
        result.lag[hop] = _fmt_lag(gap)
        result.lag_hours[hop] = round(gap.total_seconds() / 3600, 2)
        result.status[hop] = LATE if allowed is not None and gap > allowed else OK

    judge("local_age", None if local is None else now - local, max_lag)
    if result.logger is not None:
        newest = pd.Timestamp(result.logger.newest) if result.logger.newest else None
        judge(
            "logger_to_local",
            None
            if newest is None or local is None
            else max(newest - local, pd.Timedelta(0)),
            max_lag,
        )
    if result.remote is not None:
        remote = pd.Timestamp(result.remote.newest) if result.remote.newest else None
        allowed = max(max_lag or pd.Timedelta(0), REMOTE_ALLOWANCE)
        if remote is None or local is None:
            gap = None
        elif entry.route == Route.OPERATOR_UPLOAD:  # UQRDM is upstream
            gap = max(remote - local, pd.Timedelta(0))
        else:
            gap = max(local - remote, pd.Timedelta(0))
        hop = (
            "uqrdm_to_local"
            if entry.route == Route.OPERATOR_UPLOAD
            else "local_to_uqrdm"
        )
        judge(hop, gap, allowed)
    return result


def audit_site(
    site: str,
    inventory: Inventory,
    devices: NetworkDevices,
    metadata: dict,
    check_logger: bool = True,
    check_remote: bool = True,
) -> list[Result]:
    """Freshness of every audited table and dated-file dataset at one site."""
    now = _site_now(site, metadata)
    base = paths.get_local_stream_path("raw_data", "flux_slow", site=site).parents[1]
    results, logger_tables = [], {}

    for dataset, entry in inventory.datasets(site).items():
        if entry.end is not None:
            continue
        if dataset in TABLE_DIRS:
            subdir, stream = TABLE_DIRS[dataset]
            directory = base / subdir
            remote_dir = (
                paths.get_remote_stream_path("raw_data", stream, site=site)
                if check_remote and stream
                else None
            )
            for stem in entry.audit:
                r = Result(site, dataset, stem, entry.max_lag)
                path = _find_local_table(directory, stem)
                if path is None:
                    r.local = Copy(error=f"no file for {stem} in {directory}")
                else:
                    try:
                        r.local = Copy(
                            newest=_iso(_local_table_newest(path)), source=str(path)
                        )
                    except Exception as exc:
                        r.local = Copy(source=str(path), error=_short(exc))
                if remote_dir:
                    r.remote = Copy()
                    try:
                        remote_file = _remote_family_file(remote_dir, stem)
                        if remote_file is None:
                            r.remote.error = f"not on UQRDM ({remote_dir})"
                        else:
                            r.remote = Copy(
                                newest=_iso(_remote_table_newest(remote_file)),
                                source=remote_file,
                            )
                    except Exception as exc:
                        r.remote.error = _short(exc)
                if (
                    check_logger
                    and entry.route == Route.LOGGERNET_PULL
                    and path is not None
                ):
                    ident = _toa5_station_and_table(path)
                    name = ident and _logger_name(site, ident[0], ident[1], devices)
                    r.logger = Copy()
                    if not ident:
                        r.logger.error = "not a TOA5 file"
                    elif not name:
                        r.logger.error = (
                            f"station {ident[0]} (serial {ident[1]}) "
                            "not in the device registry"
                        )
                    else:
                        logger_tables.setdefault(name, []).append(
                            (ident[2], ident[0], ident[1], r)
                        )
                results.append(r)
        elif dataset in FILE_STREAMS and entry.pattern:
            resource, stream = FILE_STREAMS[dataset]
            local_root, remote_root, pattern = _file_roots(
                site, resource, stream, entry.pattern
            )
            r = Result(site, dataset, entry.pattern, entry.max_lag)
            try:
                newest, source = _local_files_newest(local_root, pattern)
                if newest is None and entry.start is None:
                    continue  # set up, but nothing has arrived yet
                r.local = Copy(
                    newest=_iso(newest),
                    source=source,
                    error=None if newest is not None else f"no files in {local_root}",
                )
            except Exception as exc:
                r.local = Copy(error=_short(exc))
            if check_remote and remote_root:
                try:
                    newest, source = _remote_files_newest(remote_root, pattern)
                    r.remote = Copy(
                        newest=_iso(newest),
                        source=source,
                        error=None
                        if newest is not None
                        else f"no files on UQRDM ({remote_root})",
                    )
                except Exception as exc:
                    r.remote = Copy(error=_short(exc))
            results.append(r)

    for name, tables in logger_tables.items():
        found = _logger_newest(
            site, name, [(t, st, se) for t, st, se, _ in tables], devices
        )
        for table, _, _, r in tables:
            r.logger = found.get(table, Copy(error="not queried"))

    entries = inventory.datasets(site)
    return [_judge(r, entries[r.dataset], now) for r in results]


def _file_roots(
    site: str, resource: str, stream: str, pattern: str
) -> tuple[Path, str | None, str]:
    """(local root, remote root, pattern relative to both) for a dated-file dataset.

    Fast data: the pattern is relative to the stream folder on both sides.
    TLS: the inventory pattern starts at the TLS drop (``AU_ASM/TLS/...``), whose
    ``TLS`` folder is what UQRDM mirrors.
    """
    remote = paths.get_remote_stream_path(resource, stream, site=site)
    if resource == "raw_data_tls":
        code, sub, rest = pattern.split("/", 2)
        local = paths.get_local_stream_path(resource, stream, site=code)
        return local, remote, rest
    return paths.get_local_stream_path(resource, stream, site=site), remote, pattern


def run_audit(
    sites: list[str] | None = None,
    check_logger: bool = True,
    check_remote: bool = True,
    workers: int = 8,
) -> list[Result]:
    """Audit every site (or the given ones) concurrently."""
    inventory, devices = load_inventory(), load_devices()
    metadata = config_loader.load_config_file_from_name("site_metadata")
    sites = sites or inventory.sites()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        per_site = pool.map(
            lambda s: audit_site(
                s, inventory, devices, metadata, check_logger, check_remote
            ),
            sites,
        )
        return [r for results in per_site for r in results]


# Output -------------------------------------------------------------------------------


def state_dir() -> Path:
    """The network state folder (paths.yml ``network.state``)."""
    return paths.get_local_stream_path("network", "state")


def write_state(
    results: list[Result], directory: Path | None = None, keep_history: bool = False
) -> Path:
    """Write the results as JSON (the state the status GeoJSON will read).

    With ``keep_history``, also keep a dated copy in ``freshness_history/``
    (one per day; a later run the same day replaces it), so a run of days can
    be reviewed.
    """
    directory = directory or state_dir()
    now = dt.datetime.now()
    payload = {
        "generated": now.isoformat(timespec="seconds"),
        "results": [asdict(r) | {"worst": r.worst} for r in results],
    }
    text = json.dumps(payload, indent=1)
    path = directory / STATE_FILE
    path.write_text(text)
    if keep_history:
        history = directory / HISTORY_DIR
        history.mkdir(exist_ok=True)
        (history / f"freshness_{now:%Y-%m-%d}.json").write_text(text)
    return path


HOP_LABELS = {
    "logger_to_local": "logger → VM",
    "local_age": "VM copy age",
    "local_to_uqrdm": "VM → UQRDM",
    "uqrdm_to_local": "UQRDM → VM",
}


def _reason(r: Result, hop: str) -> str:
    """Why a hop's status is unknown: the error of the copy that couldn't be read."""
    if r.status.get(hop) != UNKNOWN:
        return ""
    far = {"logger_to_local": r.logger, "local_age": None}.get(hop, r.remote)
    copy = far if far and far.error else r.local
    return copy.error or "no newest record"


def render_csv(results: list[Result]) -> str:
    """Every audited table, one row each, for a spreadsheet.

    Per hop: status, lag in hours (a number, so it sorts) and the reason
    when the status is unknown. Empty cells: the hop doesn't apply.
    """
    columns = ["site", "dataset", "table", "worst"]
    columns += ["newest_logger", "newest_vm", "newest_uqrdm"]
    for hop in HOP_LABELS:
        columns += [f"{hop}_status", f"{hop}_lag_h", f"{hop}_reason"]
    columns += ["note"]
    out = io.StringIO()
    writer = csv.DictWriter(out, columns, lineterminator="\n")
    writer.writeheader()
    for r in results:
        row = {
            "site": r.site,
            "dataset": r.dataset,
            "table": r.name,
            "worst": r.worst,
            "newest_logger": r.logger.newest if r.logger else None,
            "newest_vm": r.local.newest,
            "newest_uqrdm": r.remote.newest if r.remote else None,
            "note": r.logger.note if r.logger else None,
        }
        for hop in r.status:
            row[f"{hop}_status"] = r.status[hop]
            row[f"{hop}_lag_h"] = r.lag_hours.get(hop)
            row[f"{hop}_reason"] = _reason(r, hop)
        writer.writerow(row)
    return out.getvalue()


def render_report(results: list[Result]) -> str:
    """A markdown report of what needs attention: late and unknown hops.

    The full listing is the CSV (``render_csv``).
    """
    when = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    counts = pd.Series([r.worst for r in results]).value_counts()
    lines = [
        "# Freshness audit",
        "",
        f"Generated {when}. {len(results)} tables and file sets at "
        f"{len({r.site for r in results})} sites: "
        + ", ".join(f"{counts.get(k, 0)} {k}" for k in (OK, LATE, UNKNOWN))
        + ".",
        "",
        "Lags are measured on the logger clock. A UQRDM copy may be up to "
        f"{REMOTE_ALLOWANCE.days} days behind (nightly push) before it counts as late. "
        f"Every table, with all hops, is in {CSV_FILE}.",
        "",
    ]

    def row(r: Result) -> str | None:
        cells = []
        for hop, label in HOP_LABELS.items():
            if hop not in r.status:
                continue
            status = r.status[hop]
            if status == OK:
                continue
            detail = _reason(r, hop) or r.lag.get(hop, "")
            cells.append(f"{label}: **{status}** {detail}".strip())
        if not cells:
            return None
        newest = r.local.newest[:16] if r.local.newest else "—"
        return (
            f"| {r.site} | {r.dataset} | `{r.name}` | {newest} | "
            + "; ".join(cells)
            + " |"
        )

    header = [
        "| Site | Dataset | Table / files | Newest on VM | Hops |",
        "|---|---|---|---|---|",
    ]
    late = [x for r in results if r.worst == LATE and (x := row(r))]
    unknown = [x for r in results if r.worst == UNKNOWN and (x := row(r))]
    lines += ["## Late", ""] + (header + late if late else ["Nothing late."]) + [""]
    lines += (
        ["## Unknown", ""]
        + (header + unknown if unknown else ["Nothing unknown."])
        + [""]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    """Command line: run the audit and print or write the report."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--site", action="append", help="audit only this site (repeatable)"
    )
    parser.add_argument(
        "--no-logger", action="store_true", help="skip the logger API hop"
    )
    parser.add_argument("--no-remote", action="store_true", help="skip the UQRDM hop")
    parser.add_argument("--report", type=Path, help="write the markdown report here")
    parser.add_argument("--csv", type=Path, help="write the CSV listing here")
    parser.add_argument("--json", action="store_true", help="write the state file")
    args = parser.parse_args(argv)
    results = run_audit(args.site, not args.no_logger, not args.no_remote)
    report = render_report(results)
    if args.csv:
        args.csv.write_text(render_csv(results))
        print(f"wrote {args.csv}")
    if args.report:
        args.report.write_text(report)
        print(f"wrote {args.report}")
    else:
        print(report)
    if args.json:
        print(f"wrote {write_state(results)}")


if __name__ == "__main__":
    main()
