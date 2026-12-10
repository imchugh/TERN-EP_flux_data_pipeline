"""Site-level TOB file processing: unpack and partition fast-flux data files.

TERN data movement: site-name-driven, resolving a site's raw-data landing
directory via infrastructure.paths and its metadata via SiteRegistry. The
format work itself is generic: decoding in infrastructure/tob_codec.py,
writing in fluxtools/toa5_writer.py.
"""

import datetime as dt
import itertools
import logging
from collections.abc import Callable
from pathlib import Path

import pandas as pd

from fluxtools.file_io import file_sha256
from fluxtools.toa5_writer import write_toa5
from infrastructure import paths
from infrastructure import tob_codec as tob
from services.metadata.site_registry import SiteRegistry

logger = logging.getLogger(__name__)

SITE_REGISTRY = SiteRegistry()


# Public API


def process_daily_tob_files(site: str, is_aux: bool = False) -> list[Path]:
    """Process all daily TOB3 files waiting in a site's TMP directory.

    For each eligible file (TOB3 format, creation date before today):
    - reads the full file
    - waits (leaves it in TMP) while its day is incomplete and could still
      grow: LoggerNet collects the open daily file and re-collects it as it
      grows, so a partial copy can be waiting here. After a day's grace an
      incomplete day is processed as it is.
    - splits into interval-length blocks matched to the site's averaging period
    - writes each block as a TOA5 file under a date-structured output directory
    - archives the original TOB3 file, replacing an archived partial copy of
      the same day that it supersedes

    Output naming: ``TOA5_{site}_{freq_str}_{YYYY_MM_DD_HH_MM}.dat``
    Archive naming: ``TOB3_{site}_{freq_str}_{YYYY_MM_DD}.dat``

    Args:
        site: pipeline site name.
        is_aux: if True, processes the auxiliary fast-flux stream.

    Returns:
        Paths of all TOA5 files written during this call.
    """
    stream = "flux_fast_aux" if is_aux else "flux_fast"
    src_dir = paths.get_local_stream_path("raw_data", stream, site=site) / "TMP"
    out_base = src_dir.parent

    site_meta = SITE_REGISTRY.get_context(site=site).metadata
    time_step = int(site_meta.time_step)
    freq_hz = int(site_meta.freq_hz)
    freq_str = _freq_str(freq_hz)
    today = dt.date.today()

    written = []

    for file in sorted(src_dir.rglob("*.dat")):
        # A truncated or corrupt header must skip only this file, not abort
        # the loop and block every file sorted after it.
        try:
            info = tob.get_file_info(file)
        except Exception as exc:
            logger.error("bad_header", extra={"file": file.name, "error": str(exc)})
            continue

        if info["format"] != "TOB3":
            logger.error("not_tob3", extra={"file": file.name})
            continue

        if info["station_name"] != f"{site}_EC":
            logger.warning(
                "station_name_mismatch",
                extra={"file": file.name, "station": info["station_name"]},
            )

        try:
            creation_date = _parse_date(info["creation_date"])
        except (KeyError, ValueError) as exc:
            logger.error("bad_header", extra={"file": file.name, "error": str(exc)})
            continue
        if creation_date >= today:
            continue

        try:
            df, metadata = tob.read_tob(file)
        except Exception as exc:
            logger.error("read_failed", extra={"file": file.name, "error": str(exc)})
            continue

        # LoggerNet's file retrieval also collects the file still being
        # written; it re-collects it as it grows. Process a day only once its
        # file is complete, or once it can no longer grow.
        if not df.empty:
            day, complete = _day_complete(df, time_step)
            if not _ready(day, complete, today):
                logger.info(
                    "waiting_for_complete_file",
                    extra={"file": file.name, "last_record": str(df.index.max())},
                )
                continue
            if not complete:
                logger.warning(
                    "processing_incomplete_day",
                    extra={"file": file.name, "last_record": str(df.index.max())},
                )

        for end_dt, subset in tob.split_by_interval(df, time_step, freq_hz):
            filename = f"TOA5_{site}_{freq_str}_{end_dt.strftime('%Y_%m_%d_%H_%M')}.dat"
            out_file = _toa5_dir(out_base, end_dt, time_step) / filename
            try:
                write_toa5(
                    data=subset,
                    headers=metadata["headers"],
                    file_path=out_file,
                    info=metadata["toa5_info"],
                )
                written.append(out_file)
                logger.info("wrote_toa5", extra={"file": filename})
            except Exception as exc:
                logger.error(
                    "write_failed", extra={"file": filename, "error": str(exc)}
                )

        # Archive under the day the data covers: a ring file's header
        # creation date can predate its records by weeks.
        _archive_tob3(
            site=site,
            file=file,
            freq_str=freq_str,
            day=tob.data_day(df) if not df.empty else creation_date,
            out_base=out_base,
            supersedes=lambda archived, df=df: _covers(df, archived),
        )

    return written


# Private helpers


def _parse_date(date_str: str) -> dt.date:
    return dt.datetime.strptime(date_str, tob.DATE_FORMAT).date()


def _toa5_dir(out_base: Path, end_dt: dt.datetime, time_step: int) -> Path:
    # Blocks are stamped with their period end, but filed by the day the
    # period covers: the block ending at midnight belongs to the day before.
    # Keyed on data time, not the TOB3 creation date, which a ring file can
    # carry from days earlier than its records.
    period_start = end_dt - dt.timedelta(minutes=time_step)
    return out_base / period_start.strftime("TOA5/%Y_%m/%d")


def _freq_str(freq_hz: int) -> str:
    return f"{1000 // freq_hz}ms"


def _day_complete(df: pd.DataFrame, time_step: int) -> tuple[dt.date, bool]:
    """The day a file's data covers, and whether that day is complete.

    Complete means its records reach the day's last averaging interval; a
    file still being written stops short.
    """
    day = tob.data_day(df)
    day_end = pd.Timestamp(day) + pd.Timedelta(days=1)
    return day, df.index.max() >= day_end - pd.Timedelta(minutes=time_step)


def _ready(day: dt.date, complete: bool, today: dt.date) -> bool:
    """Whether to process a day's file now.

    A complete day is processed at once. An incomplete one waits while a later
    collection could still bring the rest (its day is today or yesterday); after
    that it is processed as it is (it ended early, e.g. a logger restart).
    """
    return complete or day <= today - dt.timedelta(days=2)


def _covers(df: pd.DataFrame, archived: Path) -> bool:
    """Whether `df` supersedes an archived file: spans all of it, with more records."""
    try:
        old, _ = tob.read_tob(archived)
    except Exception:
        return False
    if old.empty:
        return not df.empty
    return (
        df.index.min() <= old.index.min()
        and df.index.max() >= old.index.max()
        and len(df) > len(old)
    )


def _archive_tob3(
    site: str,
    file: Path,
    freq_str: str,
    day: dt.date,
    out_base: Path,
    supersedes: Callable[[Path], bool] | None = None,
) -> None:
    archive_dir = out_base / day.strftime("TOB3/%Y_%m")
    archive_dir.mkdir(parents=True, exist_ok=True)

    # A logger restart, or a partial re-collection, can leave several
    # different files for the same day. An identical copy is a duplicate;
    # a copy that `supersedes` an archived one (the complete version of a
    # partial collection) replaces it; anything else is kept under the next
    # free numeric suffix (_1, _2, ...).
    stem = f"TOB3_{site}_{freq_str}_{day.strftime('%Y_%m_%d')}"
    file_hash = file_sha256(file)
    for n in itertools.count():
        dest = archive_dir / (f"{stem}.dat" if n == 0 else f"{stem}_{n}.dat")
        if not dest.exists():
            break
        if file_sha256(dest) == file_hash:
            file.unlink()
            logger.info("archive_duplicate_removed", extra={"file": file.name})
            return
        if supersedes is not None and supersedes(dest):
            file.replace(dest)
            logger.info("archive_partial_replaced", extra={"dest": dest.name})
            return

    file.rename(dest)
    logger.info("archived_tob3", extra={"dest": dest.name})
