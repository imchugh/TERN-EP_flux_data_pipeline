"""ops/freshness.py: newest-record reading, hop judgement and logger identity."""

import unittest
from unittest import mock

import pandas as pd
from pydantic import ValidationError

from infrastructure.external_io import HTTPRequestError
from ops import freshness
from ops.freshness import LATE, OK, UNKNOWN, Copy, Result
from ops.inventory import DatasetEntry

HEADER = (
    b'"TOA5","Site_EC","CR1000X","1234","CR1000X.Std.07","CPU:x.CR1X","1","flux"\r\n'
    b'"TIMESTAMP","RECORD","Ta"\r\n'
    b'"TS","RN","C"\r\n'
    b'"","","Avg"\r\n'
)


def _rows(start: str, n: int) -> bytes:
    times = pd.date_range(start, periods=n, freq="30min")
    return b"".join(
        f'"{t:%Y-%m-%d %H:%M:%S}",{i},20.5\r\n'.encode() for i, t in enumerate(times)
    )


class NewestRecordTestCase(unittest.TestCase):
    def test_whole_file(self):
        content = HEADER + _rows("2026-12-01 00:30", 10)
        self.assertEqual(
            freshness._toa5_newest(content, content, "x"),
            pd.Timestamp("2026-12-01 05:00"),
        )

    def test_tail_starting_mid_line(self):
        body = _rows("2026-01-01 00:30", 4000)
        content = HEADER + body
        tail = content[-freshness.TAIL_BYTES :]
        self.assertEqual(len(tail), freshness.TAIL_BYTES)
        self.assertEqual(
            freshness._toa5_newest(content[:500], tail, "x"),
            pd.Timestamp("2026-01-01 00:30") + pd.Timedelta(minutes=30 * 3999),
        )


class FileDateTestCase(unittest.TestCase):
    PATTERN = "TOB3/%Y_%m/TOB3_Site_100ms_%Y_%m_%d.dat"

    def test_date_from_file_name(self):
        self.assertEqual(
            freshness._file_date(
                "TOB3/2026_12/TOB3_Site_100ms_2026_12_02.dat", self.PATTERN
            ),
            pd.Timestamp("2026-12-02"),
        )

    def test_undated_name(self):
        self.assertIsNone(
            freshness._file_date("TOB3/2026_12/card_990.dat", self.PATTERN)
        )
        self.assertIsNone(freshness._file_date("x.gz", "AU_X/TLS/*/data/*.gz"))

    def test_month_folder_filter(self):
        self.assertTrue(freshness._matches_strftime("2026_12", "%Y_%m"))
        self.assertFalse(freshness._matches_strftime("old_system_data", "%Y_%m"))
        self.assertFalse(freshness._matches_strftime("TOB3", "%Y_%m"))


class JudgeTestCase(unittest.TestCase):
    NOW = pd.Timestamp("2026-12-03 12:00")

    def _result(self, local, logger=None, remote=None):
        r = Result("Site", "flux_slow", "Site_EC_flux", "2h")
        r.local = Copy(newest=local)
        r.logger = None if logger is False else Copy(newest=logger)
        r.remote = None if remote is False else Copy(newest=remote)
        return r

    def test_all_fresh(self):
        entry = DatasetEntry(route="loggernet_pull", max_lag="2h")
        r = freshness._judge(
            self._result("2026-12-03 11:30", "2026-12-03 12:00", "2026-12-02 12:00"),
            entry,
            self.NOW,
        )
        self.assertEqual(
            r.status, {"local_age": OK, "logger_to_local": OK, "local_to_uqrdm": OK}
        )
        self.assertEqual(r.worst, OK)

    def test_collection_behind(self):
        entry = DatasetEntry(route="loggernet_pull", max_lag="2h")
        r = freshness._judge(
            self._result("2026-12-03 06:00", "2026-12-03 12:00", False), entry, self.NOW
        )
        self.assertEqual(r.status["logger_to_local"], LATE)
        self.assertEqual(r.lag["logger_to_local"], "6 h")
        self.assertNotIn("local_to_uqrdm", r.status)

    def test_remote_allowance_covers_nightly_push(self):
        entry = DatasetEntry(route="loggernet_pull", max_lag="2h")
        fresh = self._result("2026-12-03 11:30", False, "2026-12-02 01:00")
        stale = self._result("2026-12-03 11:30", False, "2026-11-30 01:00")
        self.assertEqual(
            freshness._judge(fresh, entry, self.NOW).status["local_to_uqrdm"], OK
        )
        self.assertEqual(
            freshness._judge(stale, entry, self.NOW).status["local_to_uqrdm"], LATE
        )

    def test_operator_upload_is_judged_from_uqrdm(self):
        entry = DatasetEntry(route="operator_upload", canonical="remote", max_lag="3d")
        r = freshness._judge(
            self._result("2026-11-25 00:00", False, "2026-12-03 00:00"), entry, self.NOW
        )
        self.assertEqual(r.status["uqrdm_to_local"], LATE)
        self.assertNotIn("local_to_uqrdm", r.status)

    def test_missing_copy_is_unknown(self):
        entry = DatasetEntry(route="loggernet_pull", max_lag="2h")
        r = self._result("2026-12-03 11:30", None, False)
        r.logger.error = "logger unreachable"
        r = freshness._judge(r, entry, self.NOW)
        self.assertEqual(r.status["logger_to_local"], UNKNOWN)
        self.assertEqual(r.worst, UNKNOWN)
        self.assertIn("logger unreachable", freshness.render_report([r]))


class LoggerIdentityTestCase(unittest.TestCase):
    def _devices(self, registry_serial="1234"):
        devices = mock.MagicMock()
        devices.logger_endpoint.return_value = ("192.168.1.100", None)
        devices.root = {
            "Site": mock.Mock(loggers={"ec": mock.Mock(serial=registry_serial)})
        }
        return devices

    def _query(self, reply, registry_serial="1234", side_effect=None):
        client = mock.MagicMock()
        client.__enter__.return_value = client
        client.request.side_effect = side_effect or (lambda *a, **k: reply)
        with (
            mock.patch.object(freshness, "LoggerClient", return_value=client),
            mock.patch.object(
                freshness.credentials, "get_logger_login", return_value=None
            ),
        ):
            return freshness._logger_newest(
                "Site",
                "ec",
                [("flux", "Site_EC", "1234"), ("diag", "Site_EC", "1234")],
                self._devices(registry_serial),
            )

    @staticmethod
    def _reply(station, serial, time="2026-12-03T12:00:00"):
        return {
            "head": {"environment": {"station_name": station, "serial_no": serial}},
            "data": [{"time": time}],
        }

    def test_serial_match_despite_logger_station_name(self):
        out = self._query(self._reply("18731", "1234"))
        self.assertEqual(out["flux"].newest, "2026-12-03 12:00:00")
        self.assertIsNone(out["flux"].note)

    def test_replaced_logger_matched_by_registry_serial_is_noted(self):
        out = self._query(self._reply("other", "9999"), registry_serial="9999")
        self.assertIsNotNone(out["flux"].newest)
        self.assertIn("logger replaced", out["flux"].note)

    def test_another_logger_answering_is_an_error(self):
        out = self._query(self._reply("Boyagin", "5555"))
        self.assertIsNone(out["flux"].newest)
        self.assertIn("answers as Boyagin", out["flux"].error)

    def test_unreachable_logger_fails_all_its_tables(self):
        out = self._query(None, side_effect=HTTPRequestError("timed out"))
        self.assertEqual(set(out), {"flux", "diag"})
        self.assertEqual(out["diag"].error, "logger timed out")


class CsvTestCase(unittest.TestCase):
    def test_one_row_per_table_with_numeric_lags(self):
        import csv
        import io

        entry = DatasetEntry(route="loggernet_pull", max_lag="2h")
        r = Result("Site", "flux_slow", "Site_EC_flux", "2h")
        r.local = Copy(newest="2026-12-03 06:00")
        r.logger = Copy(error="logger timed out")
        r = freshness._judge(r, entry, pd.Timestamp("2026-12-03 12:00"))
        rows = list(csv.DictReader(io.StringIO(freshness.render_csv([r]))))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["local_age_status"], LATE)
        self.assertEqual(float(rows[0]["local_age_lag_h"]), 6.0)
        self.assertEqual(rows[0]["logger_to_local_reason"], "logger timed out")
        self.assertEqual(rows[0]["local_to_uqrdm_status"], "")


class StateFileTestCase(unittest.TestCase):
    def test_state_and_dated_history(self):
        import json
        import tempfile
        from pathlib import Path

        r = Result("Site", "flux_slow", "Site_EC_flux", "2h")
        with tempfile.TemporaryDirectory() as tmp:
            path = freshness.write_state([r], Path(tmp), keep_history=True)
            history = list((Path(tmp) / freshness.HISTORY_DIR).glob("freshness_*.json"))
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0].read_text(), path.read_text())
            self.assertEqual(json.loads(path.read_text())["results"][0]["worst"], OK)


class AuditFieldTestCase(unittest.TestCase):
    def test_audit_must_name_listed_files(self):
        DatasetEntry(route="loggernet_pull", files=["a", "b"], audit=["a"])
        with self.assertRaises(ValidationError):
            DatasetEntry(route="loggernet_pull", files=["a"], audit=["c"])


if __name__ == "__main__":
    unittest.main()
