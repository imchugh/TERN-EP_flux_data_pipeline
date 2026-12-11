"""configs/data_inventory.yml against everything it must agree with."""

import csv
import datetime as dt
import unittest
from pathlib import Path

from pydantic import ValidationError

from infrastructure import config_loader, paths
from ops.inventory import DatasetEntry, load_inventory
from services.metadata.site_registry import SITE_ALIASES
from tasks.transfer_tasks import REMOTE_COLLECTED_SITES

RAW = Path("/store/Raw_data")
RAW_TLS = Path("/store/Raw_data_TLS")

# Which dataset each tasks.csv column needs. A new column must be added here,
# so a task can never be switched on for a site without the data it acts on.
TASK_DATASET = {
    "construct_L1_nc": "flux_slow",
    "construct_toa5_from_nc": "flux_slow",
    "construct_L1_zarr": "flux_slow",
    "rebuild_L1_zarr": "flux_slow",
    "rebuild_L1_nc": "flux_slow",
    "rebuild_L2_zarr": "flux_slow",
    "rebuild_L3_zarr": "flux_slow",
    "push_slow_flux": "flux_slow",
    "pull_slow_flux": "flux_slow",
    "update_EddyPro_master": "flux_slow",
    "parse_main_fast_data": "flux_fast",
    "push_main_fast_flux": "flux_fast",
    "push_cosmoz": "cosmoz",
    "pull_profile_raw": "profile",
    "process_profile_data": "profile",
    "push_profile_processed": "profile",
    "push_profile_raw": "profile",
    "push_tls_raw": "tls",
}


class InventoryConsistencyTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inv = load_inventory()
        cls.meta = config_loader.load_config_file_from_name("site_metadata")
        with open(paths.CONFIG_PATH / "tasks.csv", newline="") as fh:
            cls.tasks = list(csv.DictReader(fh))

    def test_every_site_is_in_site_metadata(self):
        missing = [
            s for s in self.inv.sites() if SITE_ALIASES.get(s, s) not in self.meta
        ]
        self.assertEqual(missing, [])

    def test_every_l1_config_site_has_flux_slow(self):
        config_dir = paths.get_local_stream_path("configs", "site_config_files")
        sites = sorted(p.stem for p in Path(config_dir).glob("*.yml"))
        self.assertTrue(sites)
        missing = [s for s in sites if not self.inv.has(s, "flux_slow")]
        self.assertEqual(missing, [])

    def test_enabled_tasks_need_their_dataset(self):
        columns = [c for c in self.tasks[0] if c != "Site"]
        self.assertEqual(
            sorted(set(columns) - set(TASK_DATASET)),
            [],
            "tasks.csv has a column TASK_DATASET doesn't map to a dataset",
        )
        bad = [
            f"{row['Site']}: {col} needs {TASK_DATASET[col]}"
            for row in self.tasks
            for col in columns
            if row[col] == "TRUE" and not self.inv.has(row["Site"], TASK_DATASET[col])
        ]
        self.assertEqual(bad, [])

    def test_remote_collected_sites_are_operator_uploads(self):
        uploads = {
            site
            for site in self.inv.sites()
            if self.inv.datasets(site).get("flux_slow")
            and self.inv.datasets(site)["flux_slow"].route == "operator_upload"
        }
        self.assertEqual(uploads, set(REMOTE_COLLECTED_SITES))

    @unittest.skipUnless(RAW.is_dir(), "no raw-data store on this machine")
    def test_every_raw_data_folder_is_inventoried(self):
        missing = [
            p.name for p in RAW.iterdir() if p.is_dir() and p.name not in self.inv.root
        ]
        self.assertEqual(sorted(missing), [])

    @unittest.skipUnless(RAW_TLS.is_dir(), "no TLS store on this machine")
    def test_every_tls_folder_belongs_to_a_site_with_tls(self):
        by_code = {}
        for meta_site, m in self.meta.items():
            code = (m.get("fluxnet_id") or "").replace("-", "_")
            by_code.setdefault(code, set()).add(meta_site)
        pipeline = {v: k for k, v in SITE_ALIASES.items()}
        bad = []
        for code_dir in (p for p in RAW_TLS.iterdir() if p.is_dir()):
            sites = {pipeline.get(s, s) for s in by_code.get(code_dir.name, ())}
            if not any(self.inv.has(s, "tls") for s in sites):
                bad.append(code_dir.name)
        self.assertEqual(sorted(bad), [])


class DatasetEntryTestCase(unittest.TestCase):
    def test_operator_upload_means_remote_original(self):
        DatasetEntry(route="operator_upload", canonical="remote")
        with self.assertRaises(ValidationError):
            DatasetEntry(route="operator_upload", canonical="local")
        with self.assertRaises(ValidationError):
            DatasetEntry(route="loggernet_pull", canonical="remote")

    def test_end_not_before_start_and_no_unknown_fields(self):
        with self.assertRaises(ValidationError):
            DatasetEntry(
                route="loggernet_pull",
                start=dt.date(2025, 1, 2),
                end=dt.date(2025, 1, 1),
            )
        with self.assertRaises(ValidationError):
            DatasetEntry(route="loggernet_pull", colour="blue")


if __name__ == "__main__":
    unittest.main()
