"""Tests for infrastructure.credentials (secrets-file login lookup)."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from infrastructure import credentials

SECRETS_YML = """\
SITE_DETAILS: {USERNAME: sparql_user, PASSWORD: sparql_pw}
MODEMS:
  Calperum: {USERNAME: root, PASSWORD: modem_pw}
  Bad: "bare"
LOGGERS:
  Whroo:
    ec: {PAKBUS_ENCRYPTION_KEY: pakbus_key, WEB_PASSWORD: web_pw}
  Dookie3:
    ec: {PAKBUS_ENCRYPTION_KEY: "4321"}
  CowBay:
    ec: {TCP_PASSWORD: tcp_pw}
  Bad:
    ec: bare_value
    soil: {PASSWORD: old_shape}
"""


class TestGetLogin(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "logins.yml"
        path.write_text(SECRETS_YML, encoding="utf-8")
        patcher = mock.patch.object(credentials, "secrets_path", return_value=path)
        patcher.start()
        self.addCleanup(patcher.stop)
        credentials.load_secrets.cache_clear()
        self.addCleanup(credentials.load_secrets.cache_clear)

    def test_single_login_section(self):
        self.assertEqual(
            credentials.get_login("SITE_DETAILS"), ("sparql_user", "sparql_pw")
        )

    def test_named_entry_in_section(self):
        self.assertEqual(
            credentials.get_login("MODEMS", "Calperum"), ("root", "modem_pw")
        )

    def test_missing_entry_optional_returns_none(self):
        self.assertIsNone(credentials.get_login("MODEMS", "Yanco", required=False))
        self.assertIsNone(credentials.get_login("NOPE", "Yanco", required=False))

    def test_missing_required_raises(self):
        with self.assertRaises(KeyError):
            credentials.get_login("MODEMS", "Yanco")
        with self.assertRaises(KeyError):
            credentials.get_login("NOPE")

    def test_malformed_entry_raises_even_if_optional(self):
        with self.assertRaisesRegex(ValueError, "MODEMS.Bad"):
            credentials.get_login("MODEMS", "Bad", required=False)

    def test_logger_secrets(self):
        self.assertEqual(
            credentials.get_logger_secrets("CowBay", "ec"), {"TCP_PASSWORD": "tcp_pw"}
        )
        self.assertEqual(credentials.get_logger_secrets("Yanco", "ec"), {})

    def test_logger_login_web_password_wins_over_pakbus_key(self):
        self.assertEqual(
            credentials.get_logger_login("Whroo", "ec"), ("admin", "web_pw")
        )

    def test_logger_login_falls_back_to_pakbus_key(self):
        # A numeric-looking UID must come back as given (quoted in YAML).
        self.assertEqual(
            credentials.get_logger_login("Dookie3", "ec"), ("admin", "4321")
        )

    def test_logger_login_none_without_key(self):
        # A TCP password alone is not a web login; no entry at all -> None.
        self.assertIsNone(credentials.get_logger_login("CowBay", "ec"))
        self.assertIsNone(credentials.get_logger_login("Yanco", "ec"))
        self.assertIsNone(credentials.get_logger_login("Dookie3", "soil"))

    def test_logger_entry_malformed_raises(self):
        with self.assertRaisesRegex(ValueError, "LOGGERS.Bad.ec"):
            credentials.get_logger_login("Bad", "ec")
        # The pre-2026-12-08 USERNAME/PASSWORD shape is rejected, not ignored.
        with self.assertRaisesRegex(ValueError, "LOGGERS.Bad.soil"):
            credentials.get_logger_secrets("Bad", "soil")


if __name__ == "__main__":
    unittest.main()
