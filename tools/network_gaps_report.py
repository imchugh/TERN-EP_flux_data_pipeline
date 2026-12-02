"""Write a Markdown report of gaps and inconsistencies in the network device registry.

    python -m tools.network_gaps_report                 # registry + secrets only
    python -m tools.network_gaps_report --probe         # also ask each logger over HTTP
    python -m tools.network_gaps_report --out FILE      # default under
                                                        # /mnt/Network/Documents/

Sources: configs/network_devices.yml; the secrets file (which logins exist,
never their values); with --probe, each logger's HTTP API (whether it
answers, refuses a login or is unreachable, and its station name).
Regenerate after updating the registry; the report is not edited by hand.
"""

import argparse
import datetime as dt
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from infrastructure import credentials, logger_functions
from ops.devices import DEFAULT_LOGGER_PORT, load_devices

OUT = Path("/mnt/Network/Documents/network_device_gaps.md")
CONVENTION = {
    "ec": 100,
    "soil": 101,
    "profile": 103,
}  # others: a free address in .100-.109
# Markers of an open to-do in a registry note (so "confirmed" doesn't match).
FLAGS = (
    "PROVISIONAL",
    "TEMPORARY",
    "- confirm",
    "- check",
    "check which",
    "fix on the logger",
)


def _host(ip) -> int:
    return int(str(ip).split(".")[-1])


def _probe(site, name, ip, auth):
    try:
        with logger_functions.LoggerClient(ip_addr=ip, auth=auth, timeout=20) as client:
            env, status = client.get_logger_status()
        return (
            site,
            name,
            "answers",
            env.get("station_name"),
            status.get("SerialNumber"),
            env.get("model"),
        )
    except Exception as exc:  # classify only; details don't belong in the report
        text = str(exc)
        kind = (
            "login refused"
            if (" 401 " in text or " 403 " in text)
            else "HTTP off (connection refused)"
            if "refused" in text
            else "unreachable"
        )
        return site, name, kind, None, None, None


def build(probe: bool) -> str:
    """Return the report as Markdown."""
    dev = load_devices()
    secrets = credentials.load_secrets()
    logins = secrets.get("LOGGERS") or {}
    lines = [
        "# Network device registry: gaps and inconsistencies",
        "",
        f"Generated {dt.datetime.now():%Y-%m-%d %H:%M} by `python -m "
        "tools.network_gaps_report"
        f"{' --probe' if probe else ''}` from `configs/network_devices.yml`"
        f"{' and a live HTTP probe of each logger' if probe else ''}. "
        "Do not edit by hand: fix the registry (or the logger) and regenerate.",
        "",
        "Address convention on each site's subnet (192.168.<VPN last octet>.x): EC "
        "logger .100, "
        "soil .101, profile .103, any other logger a free address in .100-.109; TCP "
        "port "
        f"{DEFAULT_LOGGER_PORT}.",
        "",
    ]

    # 1. Address convention
    off, shared = [], []
    for site in sorted(dev.root):
        loggers = dev.root[site].loggers
        by_ep = defaultdict(list)
        for name, lg in loggers.items():
            if not lg.ip:
                continue
            by_ep[(str(lg.ip), lg.tcp_port)].append(name)
            want = CONVENTION.get(name)
            host = _host(lg.ip)
            if (want is not None and host != want) or (
                want is None and not 100 <= host <= 109
            ):
                off.append(
                    f"| {site} | {name} | {lg.ip} | "
                    f"{'.' + str(want) if want else '.100-.109'} |"
                )
            if lg.tcp_port and lg.tcp_port != DEFAULT_LOGGER_PORT:
                off.append(
                    f"| {site} | {name} | port {lg.tcp_port} | port "
                    f"{DEFAULT_LOGGER_PORT} |"
                )
        for (ip, port), names in by_ep.items():
            if len(names) > 1:
                shared.append(f"| {site} | {ip}:{port} | {', '.join(sorted(names))} |")
    lines += ["## Addresses that don't follow the convention", ""]
    lines += (
        ["| Site | Logger | Has | Convention |", "|---|---|---|---|", *off]
        if off
        else ["None."]
    )
    lines += [
        "",
        "## Shared connection points (PakBus routing)",
        "",
        "Several loggers reached at one address; they are told apart by PakBus "
        "address.",
        "",
    ]
    lines += (
        ["| Site | Address | Loggers |", "|---|---|---|", *shared]
        if shared
        else ["None."]
    )

    # 2. Provisional / temporary / to-check notes
    notes = []
    for site in sorted(dev.root):
        entry = dev.root[site]
        if (
            entry.modem
            and entry.modem.note
            and any(f.lower() in entry.modem.note.lower() for f in FLAGS)
        ):
            notes.append(f"| {site} | modem | {entry.modem.note} |")
        for name, lg in entry.loggers.items():
            if lg.note and any(f.lower() in lg.note.lower() for f in FLAGS):
                notes.append(f"| {site} | {name} | {lg.note} |")
    lines += ["", "## Provisional, temporary or to-check entries", ""]
    lines += (
        ["| Site | Device | Note |", "|---|---|---|", *notes] if notes else ["None."]
    )

    # 3. Missing information
    lines += ["", "## Missing information", ""]
    no_modem = [s for s in sorted(dev.root) if not dev.root[s].modem]
    no_type = [s for s in dev.sites() if not dev.root[s].modem.type]
    if no_modem:
        lines.append(f"- **No modem recorded:** {', '.join(no_modem)}")
    if no_type:
        lines.append(f"- **Modem type unknown:** {', '.join(no_type)}")
    lines += ["", "| Site | Logger | Missing |", "|---|---|---|"]
    for site in sorted(dev.root):
        for name, lg in dev.root[site].loggers.items():
            missing = [
                f
                for f in ("model", "serial", "mac", "ip", "pakbus_addr")
                if getattr(lg, f) in (None, "")
            ]
            if missing:
                lines.append(f"| {site} | {name} | {', '.join(missing)} |")

    # 4. Live probe: reachability, logins, station names
    if probe:
        # HTTP (always port 80) reaches whatever device owns an IP, whatever the
        # PakBus port. Where loggers share an IP, only the one the address
        # convention says owns it (e.g. ec at .100) is probed; the rest sit behind
        # it (PakBus routing) and can't be identified over HTTP.
        targets, behind = [], []
        for site in dev.sites():
            by_ip = defaultdict(list)
            for name, lg in dev.root[site].loggers.items():
                if lg.ip:
                    by_ip[str(lg.ip)].append(name)
            for name, lg in dev.root[site].loggers.items():
                if not lg.ip:
                    continue
                sharers = by_ip[str(lg.ip)]
                owner = CONVENTION.get(name) == _host(lg.ip)
                if len(sharers) > 1 and not owner:
                    behind.append(f"{site}/{name}")
                else:
                    auth = credentials.get_login("LOGGERS", site, name, required=False)
                    targets.append((site, name, str(lg.ip), auth))
        with ThreadPoolExecutor(8) as ex:
            results = list(ex.map(lambda t: _probe(*t), targets))
        status = defaultdict(list)
        names_off = []
        for site, name, kind, station, serial, _model in results:
            if kind != "answers":
                has_login = bool((logins.get(site) or {}).get(name))
                status[kind].append(
                    f"{site}/{name}"
                    + (
                        " (login on file)"
                        if kind == "login refused" and has_login
                        else ""
                    )
                )
            elif station and not str(station).lower().startswith(site.lower()[:5]):
                kind2 = (
                    "serial number only"
                    if str(station) == str(serial)
                    else "different name"
                )
                names_off.append(f"| {site} | {name} | {station} | {kind2} |")
        lines += [
            "",
            "## Loggers that didn't answer the HTTP probe",
            "",
            f"{len(results) - sum(len(v) for v in status.values())} of {len(results)} "
            "answered."
            " Loggers known to be down or offline show here too.",
            "",
        ]
        if behind:
            lines.append(
                "- **behind a shared connection point (not probed):** "
                f"{', '.join(behind)}"
            )
        for kind in ("login refused", "HTTP off (connection refused)", "unreachable"):
            if status[kind]:
                lines.append(f"- **{kind}:** {', '.join(sorted(status[kind]))}")
        lines += [
            "",
            "## Station names that don't match the site",
            "",
            "The logger's own Station Name setting (LoggerNet names the data files "
            "itself, so the "
            "files are unaffected; the logger's own card files and API carry this "
            "name).",
            "",
        ]
        lines += (
            ["| Site | Logger | Reports | |", "|---|---|---|---|", *sorted(names_off)]
            if names_off
            else ["None."]
        )
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    """Command-line entry point."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--probe", action="store_true", help="ask each logger over HTTP")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args(argv)
    args.out.write_text(build(args.probe))
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
