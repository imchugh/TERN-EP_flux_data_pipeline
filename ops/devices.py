"""The network device registry: each site's modem and dataloggers.

``configs/network_devices.yml`` holds the non-secret facts (modem type and
addresses, SIM supplier, logger model, serial, addresses, PakBus address,
tables). Secrets for the same devices live in the secrets file
(``infrastructure.credentials``), keyed by the same site and logger names:

    MODEMS:  {<site>: {USERNAME, PASSWORD[, ALT]}}     modem web logins
    LOGGERS: {<site>: {<logger>: {PAKBUS_ENCRYPTION_KEY, TCP_PASSWORD,
                                  WEB_PASSWORD}}}   all optional; see credentials
    SIMS:    {<site>: {NUMBER}}

File shape::

    <Site>:
      modem: {type, vpn_ip, subnet, web_port, routable, sim_supplier, sim_provider}
      loggers:
        ec: {model, serial, mac, ip, tcp_port, pakbus_addr, tables}
        soil: {...}

Replaces ``configs/vpn_ip.yml`` (VPN gateway address and web port only).
``tests/test_devices.py`` checks it against the dataset inventory.
"""

import ipaddress

from pydantic import BaseModel, ConfigDict, RootModel, model_validator

from infrastructure.config_loader import load_config_file_from_name

DEVICES_NAME = "network_devices"

# Address convention on a site's subnet (192.168.<last octet of the VPN IP>.x):
# EC logger .100, soil .101, profile .103, any other logger a free address in
# .100-.109. Used as the fallback when the registry gives a logger no address;
# a few sites don't follow it, so the registry's own address always wins.
DEFAULT_LOGGER_HOST = {"ec": 100, "soil": 101, "profile": 103}
DEFAULT_LOGGER_PORT = 6785


class Modem(BaseModel):
    """A site's modem / VPN gateway."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: str | None = None
    vpn_ip: ipaddress.IPv4Address
    subnet: ipaddress.IPv4Network
    web_port: int = 80
    routable: bool | None = None
    sim_supplier: str | None = None
    sim_provider: str | None = None
    note: str | None = None


class Logger(BaseModel):
    """A datalogger at a site."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str | None = None
    serial: str | None = None
    mac: str | None = None
    ip: ipaddress.IPv4Address | None = None
    tcp_port: int | None = None
    pakbus_addr: int | None = None
    tables: list[str] = []
    note: str | None = None


class SiteDevices(BaseModel):
    """A site's modem and loggers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    modem: Modem | None = None
    loggers: dict[str, Logger] = {}

    @model_validator(mode="after")
    def _loggers_on_subnet(self) -> "SiteDevices":
        if self.modem:
            off = [
                n
                for n, lg in self.loggers.items()
                if lg.ip and lg.ip not in self.modem.subnet
            ]
            if off:
                raise ValueError(
                    f"logger(s) {off} not on the modem subnet {self.modem.subnet}"
                )
        return self


class NetworkDevices(RootModel[dict[str, SiteDevices]]):
    """The whole registry: site -> devices."""

    def sites(self) -> list[str]:
        """Sites with a modem (reachable over the VPN), sorted."""
        return sorted(s for s, d in self.root.items() if d.modem)

    def modem(self, site: str) -> Modem:
        """A site's modem; KeyError if the site has none."""
        modem = self.root[site].modem if site in self.root else None
        if modem is None:
            raise KeyError(f"No modem for site {site!r} in {DEVICES_NAME}.yml")
        return modem

    def logger_endpoint(self, site: str, logger: str = "ec") -> tuple[str, int]:
        """(ip, tcp port) of a site's logger.

        The registry's address where it has one; otherwise the subnet
        convention (192.168.<VPN last octet>.<100 ec | 101 soil | 103 profile>,
        port 6785).
        """
        lg = self.root[site].loggers.get(logger) if site in self.root else None
        if lg and lg.ip:
            return str(lg.ip), lg.tcp_port or DEFAULT_LOGGER_PORT
        if logger not in DEFAULT_LOGGER_HOST:
            raise ValueError(
                f"No address for logger {logger!r} at {site!r}, and no default "
                f"for it (defaults: {sorted(DEFAULT_LOGGER_HOST)})"
            )
        octet = str(self.modem(site).vpn_ip).split(".")[-1]
        return f"192.168.{octet}.{DEFAULT_LOGGER_HOST[logger]}", DEFAULT_LOGGER_PORT


def load_devices(name: str = DEVICES_NAME) -> NetworkDevices:
    """Load and validate ``configs/<name>.yml``."""
    return NetworkDevices.model_validate(load_config_file_from_name(name) or {})
