"""Record index: the identity of every record in a raw logger file.

Reads only each record's timestamp and (where the format has one) record
number, from TOA5, TOB3 and EddyPro files, and answers the questions the
sync audit asks of a copy of a dataset:

* which expected timestamps are missing (``RecordIndex.gaps``),
* where the logger's record numbers jump or restart (``record_breaks``),
* a per-month fingerprint (record count + hash of the canonical
  timestamp/record values) so two copies can be compared cheaply, record
  by record only where months differ (``monthly_fingerprints``).

TOA5 and EddyPro are read from any iterable of lines, so a local file and
an ``rclone cat`` stream share one parser; a stream that starts or ends
mid-line just drops that line. TOB3 is read from a file through its frame
headers only (numpy view, no data decoding), a few seconds and ~150 MB for
a day of 10 Hz data, where a full decode takes ~2 GB.

No fluxcore import: this is generic raw-file tooling (see fluxtools in
CLAUDE.md); tests check it agrees with fluxcore's loader and with
infrastructure.tob_codec on real files.
"""

import hashlib
import struct
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

MS = np.timedelta64(1, "ms")
TOB3_EPOCH = np.datetime64("1990-01-01T00:00:00", "ms")


@dataclass(frozen=True)
class Gap:
    """A run of expected timestamps with no record."""

    first_missing: np.datetime64
    last_missing: np.datetime64
    n_missing: int


@dataclass(frozen=True)
class RecordBreak:
    """Consecutive records (in time order) whose record numbers don't follow."""

    at: np.datetime64  # timestamp of the record after the break
    previous: int
    record: int
    kind: str  # "jump" (records lost) or "restart" (numbering went back)

    @property
    def n_lost(self) -> int:
        """Records lost in a jump (0 for a restart)."""
        return self.record - self.previous - 1 if self.kind == "jump" else 0


@dataclass(frozen=True)
class Fingerprint:
    """One calendar month of a copy: record count + hash of its record identities."""

    count: int
    digest: str


@dataclass(frozen=True)
class RecordIndex:
    """Timestamps (and record numbers, where the format has them) of one file."""

    source: str
    format: str  # "TOA5", "TOB3" or "EddyPro"
    header: dict = field(default_factory=dict)
    timestamps: np.ndarray = field(
        default_factory=lambda: np.array([], "datetime64[ms]")
    )
    records: np.ndarray | None = None
    dropped: int = 0  # unparseable lines, or junk TOB3 frames

    def __len__(self) -> int:
        """Number of records indexed."""
        return len(self.timestamps)

    @property
    def first(self) -> np.datetime64 | None:
        """Earliest timestamp."""
        return self.timestamps.min() if len(self) else None

    @property
    def last(self) -> np.datetime64 | None:
        """Latest timestamp."""
        return self.timestamps.max() if len(self) else None

    def _time_order(self) -> np.ndarray:
        if self.records is None:
            return np.argsort(self.timestamps, kind="stable")
        return np.lexsort((self.records, self.timestamps))

    def duplicates(self) -> int:
        """Records sharing a timestamp with an earlier one."""
        return len(self) - len(np.unique(self.timestamps))

    def gaps(self, step: str | np.timedelta64) -> list[Gap]:
        """Missing timestamps on a regular grid of ``step`` between first and last.

        ``step`` like "30min", "100ms", "1h", or a numpy timedelta. Only
        meaningful for tables written at a fixed interval.
        """
        step = _as_step(step)
        t = np.unique(self.timestamps)
        if len(t) < 2:
            return []
        d = np.diff(t)
        idx = np.nonzero(d > step)[0]
        return [
            Gap(t[i] + step, t[i + 1] - step, int(d[i] // step) - 1)
            for i in idx
            if int(d[i] // step) > 1
        ]

    def record_breaks(self) -> list[RecordBreak]:
        """Where record numbers (in time order) don't increase by one."""
        if self.records is None or len(self) < 2:
            return []
        order = self._time_order()
        r, t = self.records[order], self.timestamps[order]
        keep = np.concatenate(
            ([True], (np.diff(t) != np.timedelta64(0)) | (np.diff(r) != 0))
        )
        r, t = r[keep], t[keep]
        d = np.diff(r)
        out = []
        for i in np.nonzero(d != 1)[0]:
            kind = "jump" if d[i] > 1 else "restart"
            out.append(RecordBreak(t[i + 1], int(r[i]), int(r[i + 1]), kind))
        return out

    def monthly_fingerprints(self) -> dict[str, Fingerprint]:
        """Per calendar month: count and SHA-256 of sorted (timestamp, record) values.

        Built from parsed values, so two copies with the same records match
        whatever their file layout, number formatting or order.
        """
        if not len(self):
            return {}
        order = self._time_order()
        t = self.timestamps[order].astype("int64")
        r = (
            self.records[order] if self.records is not None else np.full(len(t), -1)
        ).astype("int64")
        months = self.timestamps[order].astype("datetime64[M]")
        out = {}
        for m in np.unique(months):
            sel = months == m
            h = hashlib.sha256(
                np.stack([t[sel], r[sel]], axis=1).astype("<i8").tobytes()
            )
            out[str(m)] = Fingerprint(int(sel.sum()), h.hexdigest())
        return out


def _as_step(step) -> np.timedelta64:
    if isinstance(step, np.timedelta64):
        return step.astype("timedelta64[ms]")
    s = str(step).strip().lower()
    for unit, ms in (
        ("ms", 1),
        ("min", 60_000),
        ("s", 1_000),
        ("h", 3_600_000),
        ("d", 86_400_000),
    ):
        if s.endswith(unit):
            return np.timedelta64(int(float(s[: -len(unit)]) * ms), "ms")
    raise ValueError(f"step {step!r}: use e.g. '30min', '100ms', '1h'")


def _fields(line: bytes) -> list[str]:
    return [
        f.strip().strip('"') for f in line.decode("latin-1").rstrip("\r\n").split(",")
    ]


# TOA5 ---------------------------------------------------------------------------------

TOA5_INFO = (
    "format",
    "station",
    "model",
    "serial",
    "os",
    "program",
    "signature",
    "table",
)


def index_toa5_lines(
    lines: Iterable[bytes], source: str = "", header: list[list[str]] | None = None
) -> RecordIndex:
    """Index TOA5 records from an iterable of byte lines.

    With ``header`` None the iterable must start with the 4 TOA5 header
    lines. For a stream that starts mid-file (``rclone cat --tail``) pass
    the file's 4 header rows as ``header``; its first, possibly partial,
    line is then dropped. A last line without a newline is dropped too.
    """
    it = iter(lines)
    skip_first = header is not None
    if header is None:
        header = []
        for raw in it:
            header.append(_fields(raw))
            if len(header) == 4:
                break
    if len(header) < 2 or header[0][:1] != ["TOA5"]:
        raise ValueError(f"{source or 'stream'}: not TOA5")
    names = header[1]
    ts_col = names.index("TIMESTAMP") if "TIMESTAMP" in names else 0
    rec_col = names.index("RECORD") if "RECORD" in names else None
    ts, rec, dropped = [], [], 0
    for raw in it:
        if skip_first:
            skip_first = False
            dropped += 1
            continue
        if not raw.endswith(b"\n"):
            dropped += 1
            continue
        f = raw.split(b",")
        try:
            ts.append(f[ts_col].strip().strip(b'"').decode())
            if rec_col is not None:
                rec.append(int(f[rec_col]))
        except (IndexError, ValueError):
            dropped += 1
            if len(ts) > len(rec) and rec_col is not None:
                ts.pop()
    try:
        t = np.array(ts, dtype="datetime64[ms]")
    except ValueError:  # a malformed timestamp: parse one by one, dropping bad ones
        good = []
        for i, s in enumerate(ts):
            try:
                good.append((np.datetime64(s, "ms"), i))
            except ValueError:
                dropped += 1
        t = np.array([g[0] for g in good], dtype="datetime64[ms]")
        rec = [rec[g[1]] for g in good] if rec_col is not None else rec
    info = dict(zip(TOA5_INFO, header[0], strict=False))
    return RecordIndex(
        source,
        "TOA5",
        info,
        t,
        np.array(rec, dtype="int64") if rec_col is not None else None,
        dropped,
    )


def index_toa5_file(path: str | Path) -> RecordIndex:
    """Index a TOA5 file."""
    with open(path, "rb") as fh:
        return index_toa5_lines(fh, source=str(path))


def read_toa5_header(lines: Iterable[bytes]) -> list[list[str]]:
    """The 4 header rows of a TOA5 file or stream (for indexing its tail separately)."""
    out = []
    for raw in lines:
        out.append(_fields(raw))
        if len(out) == 4:
            break
    return out


# EddyPro ------------------------------------------------------------------------------


def index_eddypro_lines(lines: Iterable[bytes], source: str = "") -> RecordIndex:
    """Index EddyPro output (full_output CSV or SmartFlux summary) by date and time.

    The header row is the first containing both "date" and "time" columns;
    comma- or tab-separated. EddyPro has no record numbers.
    """
    it = iter(lines)
    sep = date_col = time_col = ncols = None
    for raw in it:
        text = raw.decode("latin-1").rstrip("\r\n")
        for s in ("\t", ","):
            cols = [c.strip().strip('"') for c in text.split(s)]
            if "date" in cols and "time" in cols:
                sep, date_col, time_col, ncols = (
                    s.encode(),
                    cols.index("date"),
                    cols.index("time"),
                    len(cols),
                )
                break
        if sep:
            break
    if sep is None:
        raise ValueError(f"{source or 'stream'}: no EddyPro date/time header")
    ts, dropped = [], 0
    for raw in it:
        f = raw.rstrip(b"\r\n").split(sep)
        if len(f) != ncols:
            dropped += 1
            continue
        d, t = f[date_col].strip().decode(), f[time_col].strip().decode()
        if len(d) == 10 and d[4] == "-":
            ts.append(f"{d}T{t}")
        else:
            dropped += 1  # a units or file-info row
    good, bad = [], 0
    for s in ts:
        try:
            good.append(np.datetime64(s, "ms"))
        except ValueError:
            bad += 1
    return RecordIndex(
        source,
        "EddyPro",
        {},
        np.array(good, dtype="datetime64[ms]"),
        None,
        dropped + bad,
    )


def index_eddypro_file(path: str | Path) -> RecordIndex:
    """Index an EddyPro output file."""
    with open(path, "rb") as fh:
        return index_eddypro_lines(fh, source=str(path))


# TOB3 ---------------------------------------------------------------------------------

_TOB3_SIZES = {
    "IEEE4": 4,
    "IEEE4B": 4,
    "IEEE4L": 4,
    "FP2": 2,
    "UINT4": 4,
    "INT4": 4,
    "UINT2": 2,
    "INT2": 2,
    "LONG": 4,
    "ULONG": 4,
    "BOOL": 1,
    "BOOL2": 2,
    "BOOL4": 4,
    "SecNano": 8,
    "NSec": 8,
    "UINT1": 1,
}
_TOB3_RES = {
    "SecMsec": 1e-3,
    "Sec100Usec": 1e-4,
    "Sec10Usec": 1e-5,
    "SecUSec": 1e-6,
    "SecNSec": 1e-9,
}
_TOB3_UNIT = {"MSEC": 1e-3, "USEC": 1e-6, "NSEC": 1e-9, "SEC": 1, "MIN": 60, "HR": 3600}


def _tob3_field_size(fmt: str) -> int:
    if fmt.startswith("ASCII("):
        return int(fmt[6:].rstrip(")"))
    return _TOB3_SIZES[fmt]


def _table_span_ms(tbl: list[str], step_ms: float) -> float:
    """Time a TOB3 table can hold: declared size in records × interval (ms).

    0 when the header's size field isn't a positive number.
    """
    try:
        n_records = int(tbl[3])
    except (IndexError, ValueError):
        return 0.0
    return max(n_records, 0) * step_ms


def index_tob3_file(path: str | Path, max_skew_days: float = 2.0) -> RecordIndex:
    """Index a TOB3 file from its frame headers and footers, without decoding data.

    Frames whose validation stamp doesn't match (unwritten or stale space)
    are skipped; so are frames timestamped further from the file's median
    than the larger of ``max_skew_days`` and the span the table can hold
    (its declared size in records × its interval), counted in ``dropped``:
    corrupt frames that pass the stamp check by chance. The table span
    matters for a card ring file (e.g. a 30-min table of 2016 records holds
    42 days), where a fixed window would discard genuine records; a daily
    fast-data file keeps the ``max_skew_days`` window. Minor (part-filled)
    frames contribute only the records they hold.
    """
    path = Path(path)
    with open(path, "rb") as fh:
        head = [fh.readline().decode("latin-1").strip() for _ in range(6)]
        offset = fh.tell()
    rows = [[c.strip().strip('"') for c in h.split(",")] for h in head]
    if rows[0][:1] != ["TOB3"]:
        raise ValueError(f"{path}: not TOB3")
    tbl = rows[1]
    n, unit = tbl[1].split()
    step_ms = float(n) * _TOB3_UNIT[unit.upper()] * 1000
    framesize, stamp = int(tbl[2]), int(tbl[4])
    res = _TOB3_RES[tbl[5]]
    recsize = sum(_tob3_field_size(f) for f in rows[5])
    per_frame = (framesize - 16) // recsize
    dtype = np.dtype(
        [
            ("sec", "<u4"),
            ("sub", "<u4"),
            ("rec", "<u4"),
            ("data", f"V{framesize - 16}"),
            ("foot", "<u2"),
            ("valid", "<u2"),
        ]
    )
    frames = np.memmap(
        path,
        dtype=dtype,
        mode="r",
        offset=offset,
        shape=((path.stat().st_size - offset) // framesize,),
    )
    valid = (frames["valid"] == stamp) | (frames["valid"] == 0xFFFF - stamp)
    f = frames[valid]
    t0 = (
        TOB3_EPOCH
        + f["sec"].astype("int64") * 1000 * MS
        + (f["sub"].astype("float64") * res * 1000).astype("int64") * MS
    )
    dropped = 0
    if len(f):
        med = np.sort(t0)[len(t0) // 2]
        window_ms = max(max_skew_days * 86_400_000, _table_span_ms(tbl, step_ms))
        near = np.abs(t0 - med) <= np.timedelta64(int(window_ms), "ms")
        dropped = int((~near).sum())
        f, t0 = f[near], t0[near]
    # Blocks of records: (start time, first record, count). A frame whose
    # footer lacks the M flag (0x8000) is one full block under the frame
    # header. With M set, the frame holds minor frames, each [header]
    # [records][footer] with its size in the footer's low 11 bits, found by
    # walking back from the frame's end; E-flagged (0x4000) ones are empty
    # filler. Each minor frame's header has its own timestamp and record
    # number. Checked on CR1000X, CR6 and CR3000 files.
    full = (f["foot"] & 0x8000) == 0
    b_t0 = [t0[full]]
    b_rec = [f["rec"][full].astype("int64")]
    b_n = [np.full(int(full.sum()), per_frame, dtype="int64")]
    b_pos = [np.flatnonzero(full).astype("float64")]
    for i in np.flatnonzero(~full):
        raw = f[i].tobytes()
        stamps = (stamp, 0xFFFF - stamp)
        end, parts = framesize, []
        while end > 0:
            foot, val = struct.unpack_from("<HH", raw, end - 4)
            size = foot & 0x07FF
            if val not in stamps or not foot & 0x8000 or not size or size > end:
                break
            if not foot & 0x4000:
                sec, sub, rec0 = struct.unpack_from("<3I", raw, end - size)
                n_part = min((size - 16) // recsize, per_frame)
                if n_part > 0:
                    t = TOB3_EPOCH + np.int64(sec) * 1000 * MS
                    t += np.int64(int(sub * res * 1000)) * MS
                    parts.append((t, rec0, n_part))
            end -= size
        for j, (t, rec0, n_part) in enumerate(reversed(parts)):
            b_pos.append(np.array([i + j / (len(parts) + 1)]))
            b_t0.append(np.array([t]))
            b_rec.append(np.array([rec0], dtype="int64"))
            b_n.append(np.array([n_part], dtype="int64"))
    blk_t0 = np.concatenate(b_t0)
    blk_rec = np.concatenate(b_rec)
    n_rec = np.concatenate(b_n)
    order = np.argsort(np.concatenate(b_pos), kind="stable")  # file order
    blk_t0, blk_rec, n_rec = blk_t0[order], blk_rec[order], n_rec[order]
    frame_of = np.repeat(np.arange(len(n_rec)), n_rec)
    k = np.arange(len(frame_of)) - np.repeat(np.cumsum(n_rec) - n_rec, n_rec)
    ts = blk_t0[frame_of] + (k * step_ms).astype("int64") * MS
    rec = blk_rec[frame_of] + k
    del frames
    info = dict(
        zip(
            (
                "format",
                "station",
                "model",
                "serial",
                "os",
                "program",
                "signature",
                "created",
            ),
            rows[0],
            strict=False,
        )
    )
    info["table"] = tbl[0]
    return RecordIndex(
        str(path), "TOB3", info, ts.astype("datetime64[ms]"), rec, dropped
    )


def index_file(path: str | Path) -> RecordIndex:
    """Index a TOA5, TOB3 or EddyPro file, chosen by its first bytes."""
    with open(path, "rb") as fh:
        start = fh.read(16)
    if start.startswith(b'"TOB3"'):
        return index_tob3_file(path)
    if start.startswith(b'"TOA5"'):
        return index_toa5_file(path)
    return index_eddypro_file(path)
