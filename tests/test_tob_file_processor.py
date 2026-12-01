"""Tests for tob_file_processor._archive_tob3 archive naming.

Several different TOB3 files can cover the same day (a logger restart,
or a partial re-collection); each must be archived under its own name
rather than blocking in TMP.
"""

import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

from services.network import tob_file_processor as tfp

SITE = "AliceSpringsMulga"
FREQ_STR = "100ms"
DATE = dt.date(2025, 11, 30)
STEM = "TOB3_AliceSpringsMulga_100ms_2025_11_30"


class TestArchiveTob3(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.tmp_dir = self.base / "TMP"
        self.tmp_dir.mkdir()
        self.archive_dir = self.base / "TOB3" / "2025_11"

    def tearDown(self):
        self._tmp.cleanup()

    def _archive(self, name: str, content: bytes) -> Path:
        src = self.tmp_dir / name
        src.write_bytes(content)
        tfp._archive_tob3(
            site=SITE,
            file=src,
            freq_str=FREQ_STR,
            day=DATE,
            out_base=self.base,
        )
        return src

    def _archived(self) -> list[str]:
        return sorted(p.name for p in self.archive_dir.iterdir())

    def test_no_collision_uses_daily_name(self):
        src = self._archive("a.dat", b"day")
        self.assertFalse(src.exists())
        self.assertEqual(self._archived(), [f"{STEM}.dat"])

    def test_identical_file_is_removed_as_duplicate(self):
        self._archive("a.dat", b"day")
        src = self._archive("b.dat", b"day")
        self.assertFalse(src.exists())
        self.assertEqual(self._archived(), [f"{STEM}.dat"])

    def test_different_files_get_numeric_suffixes(self):
        self._archive("a.dat", b"morning")
        self._archive("b.dat", b"afternoon")
        src = self._archive("c.dat", b"evening")
        self.assertFalse(src.exists())
        self.assertEqual(
            self._archived(), [f"{STEM}.dat", f"{STEM}_1.dat", f"{STEM}_2.dat"]
        )
        suffixed = self.archive_dir / f"{STEM}_1.dat"
        self.assertEqual(suffixed.read_bytes(), b"afternoon")

    def test_duplicate_of_suffixed_copy_is_removed(self):
        self._archive("a.dat", b"morning")
        self._archive("b.dat", b"afternoon")
        src = self._archive("c.dat", b"afternoon")
        self.assertFalse(src.exists())
        self.assertEqual(self._archived(), [f"{STEM}.dat", f"{STEM}_1.dat"])

    def _archive_superseding(self, name, content, superseded):
        src = self.tmp_dir / name
        src.write_bytes(content)
        tfp._archive_tob3(
            site=SITE,
            file=src,
            freq_str=FREQ_STR,
            day=DATE,
            out_base=self.base,
            supersedes=lambda archived: archived.name in superseded,
        )
        return src

    def test_complete_copy_replaces_archived_partial(self):
        self._archive("a.dat", b"partial")
        src = self._archive_superseding("b.dat", b"partial+rest", {f"{STEM}.dat"})
        self.assertFalse(src.exists())
        self.assertEqual(self._archived(), [f"{STEM}.dat"])
        self.assertEqual(
            (self.archive_dir / f"{STEM}.dat").read_bytes(), b"partial+rest"
        )

    def test_copy_superseding_nothing_still_gets_a_suffix(self):
        self._archive("a.dat", b"morning")
        self._archive_superseding("b.dat", b"afternoon", set())
        self.assertEqual(self._archived(), [f"{STEM}.dat", f"{STEM}_1.dat"])


def _frame(start: str, end: str, freq: str = "100ms") -> pd.DataFrame:
    idx = pd.date_range(start, end, freq=freq)
    return pd.DataFrame({"Ux": 0.0}, index=idx)


class TestCompleteness(unittest.TestCase):
    def test_full_day_is_complete(self):
        df = _frame("2025-11-30 00:00:00.1", "2025-12-01 00:00:00", freq="1min")
        self.assertEqual(tfp._day_complete(df, 30), (dt.date(2025, 11, 30), True))

    def test_day_ending_in_its_last_interval_is_complete(self):
        df = _frame("2025-11-30 00:00", "2025-11-30 23:45", freq="15min")
        self.assertTrue(tfp._day_complete(df, 30)[1])

    def test_open_file_stopping_short_is_incomplete(self):
        df = _frame("2025-11-30 00:00", "2025-11-30 14:10", freq="1min")
        self.assertEqual(tfp._day_complete(df, 30), (dt.date(2025, 11, 30), False))

    def test_incomplete_day_waits_a_day_then_is_processed(self):
        day = dt.date(2025, 11, 30)
        self.assertFalse(tfp._ready(day, False, dt.date(2025, 12, 1)))
        self.assertTrue(tfp._ready(day, False, dt.date(2025, 12, 2)))
        self.assertTrue(tfp._ready(day, True, dt.date(2025, 12, 1)))


class TestCovers(unittest.TestCase):
    def setUp(self):
        self.archived = Path("/archive/x.dat")

    def _covers(self, new, old):
        with mock.patch.object(tfp.tob, "read_tob", return_value=(old, {})):
            return tfp._covers(new, self.archived)

    def test_longer_copy_from_same_start_covers_partial(self):
        old = _frame("2025-11-30 00:00", "2025-11-30 14:00", freq="1min")
        new = _frame("2025-11-30 00:00", "2025-12-01 00:00", freq="1min")
        self.assertTrue(self._covers(new, old))

    def test_restart_file_does_not_cover_earlier_file(self):
        old = _frame("2025-11-30 00:00", "2025-11-30 14:00", freq="1min")
        new = _frame("2025-11-30 14:30", "2025-12-01 00:00", freq="1min")
        self.assertFalse(self._covers(new, old))

    def test_unreadable_archive_is_not_covered(self):
        new = _frame("2025-11-30 00:00", "2025-12-01 00:00", freq="1min")
        with mock.patch.object(tfp.tob, "read_tob", side_effect=ValueError):
            self.assertFalse(tfp._covers(new, self.archived))


class TestToa5Dir(unittest.TestCase):
    BASE = Path("/base")

    def test_block_filed_under_its_own_day(self):
        end = dt.datetime(2025, 12, 2, 17, 0)
        self.assertEqual(
            tfp._toa5_dir(self.BASE, end, 30), self.BASE / "TOA5/2025_12/02"
        )

    def test_midnight_block_filed_under_previous_day(self):
        end = dt.datetime(2025, 12, 3, 0, 0)
        self.assertEqual(
            tfp._toa5_dir(self.BASE, end, 30), self.BASE / "TOA5/2025_12/02"
        )

    def test_midnight_block_at_month_end(self):
        end = dt.datetime(2025, 12, 1, 0, 0)
        self.assertEqual(
            tfp._toa5_dir(self.BASE, end, 30), self.BASE / "TOA5/2025_11/30"
        )


if __name__ == "__main__":
    unittest.main()
