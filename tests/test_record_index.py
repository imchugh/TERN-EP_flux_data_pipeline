"""fluxtools.record_index: synthetic files per behaviour, real files for agreement."""

import struct
import tempfile
import unittest
from pathlib import Path

import numpy as np

from fluxtools import record_index as ri

STORE = Path("/store/Raw_data")


def _toa5(rows, header=True):
    lines = []
    if header:
        lines += [
            b'"TOA5","Site_EC","CR1000X","123","OS","CPU:prog.CR1X","1","flux"\n',
            b'"TIMESTAMP","RECORD","Fc"\n',
            b'"TS","RN","umol"\n',
            b'"","","Avg"\n',
        ]
    lines += [f'"{t}",{r},1.0\n'.encode() for t, r in rows]
    return lines


def _tob3(path, frames, framesize=64, step="100 MSEC", stamp=1000, n_records=1000):
    """Write a TOB3 file: 2 IEEE4B fields per record (8 bytes).

    Each frame is either (t0, rec0), a full frame, or a list of minor
    frames [(t0, rec0, n_records), ...] laid out as loggers write them:
    each minor frame is [header][records][footer] with its byte size in
    the footer (M flag), and empty filler (M|E flags) closes the frame.
    Every record's fields hold its record number, so values can be checked.
    """
    recsize = 8
    per = (framesize - 16) // recsize
    head = [
        '"TOB3","Site_EC","CR1000X","123","OS","CPU:p","1","2026-01-01 00:00:00"',
        f'"ts_data","{step}","{framesize}","{n_records}","{stamp}","Sec100Usec","0","0","1"',
        '"Ux","Uy"',
        '"m/s","m/s"',
        '"Smp","Smp"',
        '"IEEE4B","IEEE4B"',
    ]
    epoch = np.datetime64("1990-01-01T00:00:00", "ms")

    def block(t0, rec0, n):
        ms = int((np.datetime64(t0, "ms") - epoch) / np.timedelta64(1, "ms"))
        sec, sub = divmod(ms, 1000)
        body = b"".join(struct.pack(">ff", r, -r) for r in range(rec0, rec0 + n))
        return struct.pack("<III", sec, sub * 10, rec0) + body

    with open(path, "wb") as fh:
        fh.write(("\r\n".join(head) + "\r\n").encode())
        for frame in frames:
            if isinstance(frame, tuple):
                fh.write(block(*frame, per) + struct.pack("<HH", 0, stamp))
                continue
            raw = b""
            for t0, rec0, n in frame:
                size = 16 + n * recsize
                raw += block(t0, rec0, n) + struct.pack("<HH", 0x8000 | size, stamp)
            fill = framesize - len(raw)
            raw += b"\0" * (fill - 4) + struct.pack("<HH", 0xC000 | fill, stamp)
            fh.write(raw)
        fh.write(b"\xff" * framesize)  # erased card space after the data
    return per


MINOR_FRAMES = [
    ("2026-01-01T00:00:00.1", 1),
    ("2026-01-01T00:00:00.7", 7),
    [("2026-01-01T00:00:01.3", 13, 2), ("2026-01-01T00:00:01.6", 15, 1)],
]


class Toa5TestCase(unittest.TestCase):
    def test_gaps_and_breaks(self):
        rows = [
            ("2026-01-01 00:30:00", 1),
            ("2026-01-01 01:00:00", 2),
            ("2026-01-01 02:30:00", 6),  # 01:30, 02:00 missing; records 3-5 lost
            ("2026-01-01 03:00:00", 0),  # logger restart
        ]
        idx = ri.index_toa5_lines(_toa5(rows))
        self.assertEqual(len(idx), 4)
        self.assertEqual(idx.header["station"], "Site_EC")
        (gap,) = idx.gaps("30min")
        self.assertEqual(gap.n_missing, 2)
        self.assertEqual(str(gap.first_missing), "2026-01-01T01:30:00.000")
        jump, restart = idx.record_breaks()
        self.assertEqual((jump.kind, jump.n_lost), ("jump", 3))
        self.assertEqual(restart.kind, "restart")

    def test_subsecond_timestamps_and_stream_edges(self):
        rows = [("2026-01-01 00:00:00.1", 1), ("2026-01-01 00:00:00.2", 2)]
        lines = _toa5(rows) + [b'"2026-01-01 00:00:00.3",3,1.0']  # cut mid-line
        idx = ri.index_toa5_lines(lines)
        self.assertEqual(len(idx), 2)
        self.assertEqual(idx.dropped, 1)
        self.assertEqual(idx.gaps("100ms"), [])

    def test_tail_of_a_stream_with_a_separate_header(self):
        full = _toa5([(f"2026-01-01 0{h}:00:00", h) for h in range(5)])
        header = ri.read_toa5_header(full)
        tail = [b'0:00",1,1.0\n'] + full[
            6:
        ]  # starts mid-line, as rclone cat --tail does
        idx = ri.index_toa5_lines(tail, header=header)
        self.assertEqual(idx.records.tolist(), [2, 3, 4])

    def test_fingerprints_ignore_formatting_and_order(self):
        a = ri.index_toa5_lines(
            _toa5([("2026-01-31 23:30:00", 1), ("2026-02-01 00:00:00", 2)])
        )
        b = ri.index_toa5_lines(
            _toa5([("2026-02-01 00:00:00.0", 2), ("2026-01-31 23:30:00.000", 1)])
        )
        self.assertEqual(a.monthly_fingerprints(), b.monthly_fingerprints())
        self.assertEqual(sorted(a.monthly_fingerprints()), ["2026-01", "2026-02"])
        c = ri.index_toa5_lines(
            _toa5([("2026-01-31 23:30:00", 9), ("2026-02-01 00:00:00", 2)])
        )
        self.assertNotEqual(
            a.monthly_fingerprints()["2026-01"], c.monthly_fingerprints()["2026-01"]
        )
        self.assertEqual(
            a.monthly_fingerprints()["2026-02"], c.monthly_fingerprints()["2026-02"]
        )


class Tob3TestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "x.dat"

    def test_full_and_part_filled_frames(self):
        # 64-byte frames hold 6 records of 8 bytes. The third frame holds two
        # minor frames (2 records, then 1 after a skipped scan) and filler.
        per = _tob3(self.path, MINOR_FRAMES)
        idx = ri.index_tob3_file(self.path)
        self.assertEqual(per, 6)
        self.assertEqual(len(idx), 15)
        self.assertEqual(idx.records.tolist(), list(range(1, 16)))
        self.assertEqual(str(idx.timestamps[13]), "2026-01-01T00:00:01.400")
        self.assertEqual(str(idx.last), "2026-01-01T00:00:01.600")
        (gap,) = idx.gaps("100ms")
        self.assertEqual(str(gap.first_missing), "2026-01-01T00:00:01.500")
        self.assertEqual(idx.header["table"], "ts_data")

    def test_decoder_agrees_with_the_index(self):
        # infrastructure/read_cs_files reads the same frames, values aligned.
        from infrastructure import read_cs_files as rcf

        _tob3(self.path, MINOR_FRAMES)
        idx = ri.index_tob3_file(self.path)
        data, _ = rcf.read_cs_files(str(self.path))
        self.assertEqual(list(data[1]), idx.records.tolist())
        self.assertEqual(
            [np.datetime64(str(t), "ms") for t in data[0]], idx.timestamps.tolist()
        )
        self.assertEqual(list(data[2]), [float(r) for r in data[1]])
        self.assertEqual(list(data[3]), [-float(r) for r in data[1]])

    def test_junk_frame_is_dropped(self):
        _tob3(
            self.path,
            [
                ("2026-01-01T00:00:00.1", 1),
                ("2026-01-01T00:00:00.7", 7),
                ("2045-01-01T00:00:00.0", 99),
            ],
        )
        idx = ri.index_tob3_file(self.path)
        self.assertEqual(idx.dropped, 1)
        self.assertEqual(len(idx), 12)

    def test_card_ring_file_keeps_its_whole_span(self):
        # A 30-min card table of 2016 records spans 42 days: frames weeks
        # from the median are genuine and kept; a frame years off is not.
        start = np.datetime64("2026-10-01T00:00:00", "s")
        frames = [
            (str(start + np.timedelta64(3 * 3600 * i, "s")), 1 + 6 * i)
            for i in range(320)  # 6 half-hours a frame: 40 days
        ]
        frames.append(("2045-01-01T00:00:00.0", 9999))
        _tob3(self.path, frames, step="30 MIN", n_records=2016)
        idx = ri.index_tob3_file(self.path)
        self.assertEqual(idx.dropped, 1)
        self.assertEqual(len(idx), 320 * 6)
        self.assertEqual(idx.gaps("30min"), [])

    def test_index_file_dispatches_on_format(self):
        _tob3(self.path, [("2026-01-01T00:00:00.1", 1)])
        self.assertEqual(ri.index_file(self.path).format, "TOB3")


class EddyProTestCase(unittest.TestCase):
    def test_summary_file(self):
        lines = [
            b"DATAH\tfilename\tdate\ttime\tDOY\tTau\n",
            b"DATA\tf1\t2026-11-30\t00:00\t334.0\t0.1\n",
            b"DATA\tf2\t2026-11-30\t00:30\t334.0\t0.2\n",
            b"DATA\tf3\t2026-11-30\t01:30\t334.0\t0.2\n",
        ]
        idx = ri.index_eddypro_lines(lines)
        self.assertEqual((len(idx), idx.records), (3, None))
        self.assertEqual(idx.gaps("30min")[0].n_missing, 1)

    def test_full_output_csv_skips_units_row(self):
        lines = [
            b"file_info,,,\n",
            b"filename,date,time,Tau\n",
            b"[#],[yyyy-mm-dd],[HH:MM],[kg+1m-1s-2]\n",
            b"f1,2026-11-30,00:00,0.1\n",
        ]
        idx = ri.index_eddypro_lines(lines)
        self.assertEqual(len(idx), 1)
        self.assertEqual(idx.dropped, 1)


@unittest.skipUnless(STORE.is_dir(), "no raw-data store on this machine")
class RealFileAgreementTestCase(unittest.TestCase):
    """The index must find every record the established readers find."""

    def test_toa5_matches_fluxcore(self):
        from fluxcore import load_raw_data

        f = next(iter(sorted(STORE.glob("*/Flux/Slow/*_EC_TERNflux.dat"))), None)
        if f is None:
            self.skipTest("no status file")
        idx = ri.index_toa5_file(f)
        df = load_raw_data(file_path=f, file_format="TOA5")
        self.assertTrue(
            np.array_equal(
                np.unique(idx.timestamps),
                np.unique(df.index.values.astype("datetime64[ms]")),
            )
        )

    def test_tob3_matches_the_decoder(self):
        # A day whose first two frames hold minor frames (CR1000X).
        from infrastructure import tob_codec

        f = STORE / (
            "HowardSprings/Flux/Fast/TOB3/2025_09/TOB3_HowardSprings_100ms_2025_09_06.dat"
        )
        if not f.exists():
            self.skipTest("no TOB3 file")
        idx = ri.index_tob3_file(f)
        df, _ = tob_codec.read_tob(f)
        mine = set(
            zip(
                idx.timestamps.astype("int64").tolist(),
                idx.records.tolist(),
                strict=True,
            )
        )
        dec = set(
            zip(
                df.index.values.astype("datetime64[ms]").astype("int64").tolist(),
                df["RECORD"].values.astype("int64").tolist(),
                strict=True,
            )
        )
        self.assertEqual(dec, mine)
        self.assertEqual(len(df), 863_987)


if __name__ == "__main__":
    unittest.main()
