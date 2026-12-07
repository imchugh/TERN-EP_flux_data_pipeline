"""Read service logins from the local secrets file.

The file is the ``configs``/``secrets`` stream in ``paths.yml``
(``/opt/TERN_EP/secrets/logins.yml``), kept outside every git repo and
readable only by the pipeline user. It is a YAML mapping of one section per
service. A section is either a single login::

    SITE_DETAILS: {USERNAME: ..., PASSWORD: ...}

or a mapping of named logins, nested as deep as needed, e.g. one per
modem: ``MODEMS: {Calperum: {USERNAME: ..., PASSWORD: ...}}``.

``LOGGERS`` is different: every secret of one logger, per site and logger
name (as in configs/network_devices.yml), each field optional::

    LOGGERS:
      Gingin:
        ec:
          PAKBUS_ENCRYPTION_KEY: <logger UID>
          TCP_PASSWORD: ...
          WEB_PASSWORD: ...   # only if it differs from the PakBus key

Campbell loggers default both the web password and the PakBus key to the
logger's UID, so ``get_logger_login`` uses ``admin`` + ``WEB_PASSWORD``,
else ``admin`` + ``PAKBUS_ENCRYPTION_KEY``.

Never log the values returned here.
"""

import pathlib
from functools import cache

from infrastructure import config_loader, paths

Login = tuple[str, str]


def secrets_path() -> pathlib.Path:
    """Return the path of the secrets file."""
    return paths.get_local_stream_path(resource="configs", stream="secrets")


@cache
def load_secrets() -> dict:
    """Return the whole secrets file (read once per process)."""
    return config_loader.load_config_file(file=secrets_path()) or {}


def get_login(section: str, *entries: str, required: bool = True) -> Login | None:
    """Return a ``(USERNAME, PASSWORD)`` login from the secrets file.

    Args:
        section: Top-level section name (e.g. ``'SITE_DETAILS'``).
        *entries: Path to a named login within the section, e.g. a site and
            a logger name (``'Gingin', 'ancillary'``). None for a
            single-login section.
        required: If True, a missing section or entry raises; if False it
            returns None (for services where only some targets need a login).

    Returns:
        ``(username, password)``, or None when not found and not ``required``.

    Raises:
        KeyError: if the login is missing and ``required`` is True.
        ValueError: if the login is present but not a USERNAME/PASSWORD
            mapping (raised even when not ``required``).
    """
    where = ".".join((section, *entries))
    login = load_secrets().get(section)
    for entry in entries:
        login = login.get(entry) if isinstance(login, dict) else None
    if login is None:
        if required:
            raise KeyError(f"No login {where!r} in {secrets_path()}")
        return None
    if not isinstance(login, dict) or not {"USERNAME", "PASSWORD"} <= login.keys():
        raise ValueError(
            f"Login {where!r} in {secrets_path()} must be a mapping with "
            "USERNAME and PASSWORD"
        )
    return str(login["USERNAME"]), str(login["PASSWORD"])


LOGGER_USERNAME = "admin"


def get_logger_login(site: str, logger: str) -> Login | None:
    """Return the HTTP login for one logger, or None if it needs none on file.

    ``admin`` + ``LOGGERS.<site>.<logger>.WEB_PASSWORD`` if filed, else
    ``admin`` + its ``PAKBUS_ENCRYPTION_KEY`` (both default to the logger's
    UID), else None. Send a login only where one is returned: a logger
    without a password refuses any login.

    Raises:
        ValueError: if the logger's entry is present but malformed.
    """
    entry = get_logger_secrets(site, logger)
    password = entry.get("WEB_PASSWORD") or entry.get("PAKBUS_ENCRYPTION_KEY")
    return (LOGGER_USERNAME, str(password)) if password else None


LOGGER_FIELDS = frozenset({"PAKBUS_ENCRYPTION_KEY", "TCP_PASSWORD", "WEB_PASSWORD"})


def get_logger_secrets(site: str, logger: str) -> dict[str, str]:
    """Return one logger's secrets (any of ``LOGGER_FIELDS``); {} if none.

    Raises:
        ValueError: if the entry is not a mapping of known fields.
    """
    site_entry = (load_secrets().get("LOGGERS") or {}).get(site) or {}
    entry = site_entry.get(logger) if isinstance(site_entry, dict) else None
    if entry is None:
        return {}
    if not isinstance(entry, dict) or not entry.keys() <= LOGGER_FIELDS:
        raise ValueError(
            f"LOGGERS.{site}.{logger} in {secrets_path()} must be a mapping of "
            f"{', '.join(sorted(LOGGER_FIELDS))}"
        )
    return {k: str(v) for k, v in entry.items() if v is not None}
