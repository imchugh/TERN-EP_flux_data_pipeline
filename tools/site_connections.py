"""Show a site's modem and loggers (for logging into modems, LoggerNet setup etc.).

    python -m tools.site_connections Calperum              # device facts
    python -m tools.site_connections Calperum --secrets    # plus logins, keys, SIM
    python -m tools.site_connections --list                # sites in the registry

Facts come from configs/network_devices.yml, secrets from the secrets file
(MODEMS, LOGGERS.<site>.<logger>, SIMS; the HTTP login is admin + the web
password or else the PakBus key, see credentials.get_logger_login).
Secrets are printed to this terminal only: never pipe them into logs or
tickets.
"""

import argparse
import sys

from infrastructure import credentials
from ops.devices import load_devices


def _line(label: str, value) -> str:
    return f"  {label:<14} {value}"


def _scheme(port: int) -> str:
    return "https" if port in (443, 9443) else "http"


def show(site: str, with_secrets: bool = False) -> str:
    """Return the site's device summary as text."""
    devices = load_devices()
    if site not in devices.root:
        raise KeyError(f"{site!r} not in the device registry; try --list")
    entry = devices.root[site]
    secrets = credentials.load_secrets() if with_secrets else {}
    out = [site]
    if entry.modem:
        m = entry.modem
        out.append("modem")
        for label, value in (
            ("type", m.type),
            (
                "VPN IP",
                f"{m.vpn_ip}  (web: {_scheme(m.web_port)}://{m.vpn_ip}:{m.web_port})",
            ),
            ("subnet", m.subnet),
            ("routable", m.routable),
            (
                "SIM",
                " / ".join(x for x in (m.sim_supplier, m.sim_provider) if x) or None,
            ),
            ("note", m.note),
        ):
            if value is not None:
                out.append(_line(label, value))
        if with_secrets:
            login = secrets.get("MODEMS", {}).get(site)
            if login:
                out.append(
                    _line("login", f"{login.get('USERNAME')} / {login.get('PASSWORD')}")
                )
                if alt := login.get("ALT"):
                    out.append(
                        _line(
                            "login (alt)",
                            f"{alt.get('USERNAME')} / {alt.get('PASSWORD')}"
                            f"  [{alt.get('SOURCE', '')}; sheets disagreed]",
                        )
                    )
            if sim := secrets.get("SIMS", {}).get(site):
                out.append(_line("SIM number", sim.get("NUMBER")))
    for name, lg in entry.loggers.items():
        out.append(f"logger {name}")
        ip, port = (
            devices.logger_endpoint(site, name)
            if entry.modem or lg.ip
            else (None, None)
        )
        for label, value in (
            ("model", lg.model),
            ("serial", lg.serial),
            ("IP:port", f"{ip}:{port}" if ip else None),
            ("PakBus addr", lg.pakbus_addr),
            ("MAC", lg.mac),
            ("tables", ", ".join(lg.tables) or None),
            ("note", lg.note),
        ):
            if value is not None:
                out.append(_line(label, value))
        if with_secrets:
            pk = credentials.get_logger_secrets(site, name)
            for key, label in (
                ("TCP_PASSWORD", "TCP password"),
                ("PAKBUS_ENCRYPTION_KEY", "PakBus key"),
            ):
                if pk.get(key):
                    out.append(_line(label, pk[key]))
            if http := credentials.get_logger_login(site, name):
                source = "web password" if pk.get("WEB_PASSWORD") else "PakBus key"
                out.append(_line("HTTP login", f"{http[0]} / {http[1]}  [{source}]"))
    return "\n".join(out)


def main(argv=None) -> int:
    """Command-line entry point."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("site", nargs="?")
    ap.add_argument(
        "--secrets", action="store_true", help="include logins, keys and SIM number"
    )
    ap.add_argument(
        "--list", action="store_true", help="list the sites in the registry"
    )
    args = ap.parse_args(argv)
    if args.list or not args.site:
        print("\n".join(sorted(load_devices().root)))
        return 0
    try:
        print(show(args.site, args.secrets))
    except KeyError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
