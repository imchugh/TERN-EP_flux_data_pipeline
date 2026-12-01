"""configs/network_devices.yml: valid, and consistent with the dataset inventory."""

import unittest

from pydantic import ValidationError

from ops.devices import DEFAULT_LOGGER_HOST, SiteDevices, load_devices
from ops.inventory import load_inventory
from services.network import connectivity


class DeviceRegistryTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.devices = load_devices()
        cls.inv = load_inventory()

    def test_every_inventory_logger_exists_or_has_a_default(self):
        bad = []
        for site in self.inv.sites():
            for dataset, entry in self.inv.datasets(site).items():
                if entry.logger is None:
                    continue
                known = self.devices.root.get(site)
                if not known or (
                    entry.logger not in known.loggers
                    and entry.logger not in DEFAULT_LOGGER_HOST
                ):
                    bad.append(f"{site}/{dataset} -> {entry.logger}")
        self.assertEqual(bad, [])

    def test_sites_logged_over_the_vpn_have_a_modem(self):
        missing = [
            s
            for s in self.inv.sites()
            if any(e.logger for e in self.inv.datasets(s).values())
            and s not in self.devices.sites()
        ]
        self.assertEqual(missing, [])

    def test_connectivity_scans_only_inventoried_sites(self):
        self.assertTrue(set(connectivity.connectivity_sites()) <= set(self.inv.sites()))

    def test_registry_address_wins_over_the_convention(self):
        ip, port = self.devices.logger_endpoint("Litchfield", "ec")
        self.assertEqual(ip, "192.168.7.104")
        self.assertEqual(self.devices.logger_endpoint("Gingin", "soil")[1], 26785)

    def test_convention_where_the_registry_has_no_address(self):
        site = next(
            s for s in self.devices.sites() if "ec" not in self.devices.root[s].loggers
        )
        octet = str(self.devices.modem(site).vpn_ip).split(".")[-1]
        self.assertEqual(
            self.devices.logger_endpoint(site, "ec"), (f"192.168.{octet}.100", 6785)
        )


class SiteDevicesTestCase(unittest.TestCase):
    def test_logger_off_the_modem_subnet_is_rejected(self):
        modem = {"vpn_ip": "10.8.1.59", "subnet": "192.168.59.0/24"}
        SiteDevices(modem=modem, loggers={"ec": {"ip": "192.168.59.100"}})
        with self.assertRaises(ValidationError):
            SiteDevices(modem=modem, loggers={"ec": {"ip": "192.168.54.100"}})


if __name__ == "__main__":
    unittest.main()
