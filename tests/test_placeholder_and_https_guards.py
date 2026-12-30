"""Local guards: placeholder credentials skipped; credential POSTs HTTPS-only.
No network, no real credentials: dependencies are stubbed, session is a mock.
"""
import configparser
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Stub third-party deps before importing network (never installed/used here).
sys.modules.setdefault("cloudscraper", types.ModuleType("cloudscraper"))
_requests = types.ModuleType("requests")
_requests.exceptions = types.SimpleNamespace(HTTPError=type("HTTPError", (Exception,), {}))
sys.modules.setdefault("requests", _requests)
sys.modules.setdefault("db", types.SimpleNamespace(get_url_scores=lambda: {}))

import config  # noqa: E402
import network  # noqa: E402


class PlaceholderTests(unittest.TestCase):
    def test_placeholders_detected(self):
        for v in ["YOUR_USERNAME", "your_password", "CHANGEME", "", "  ", None]:
            self.assertTrue(config.is_placeholder_credential(v), v)

    def test_real_looking_values_pass(self):
        for v in ["dayne.example", "s3cure-ish-value"]:
            self.assertFalse(config.is_placeholder_credential(v), v)

    def test_parse_skips_placeholder_accounts(self):
        parser = configparser.ConfigParser()
        parser.read_string(
            "[U1]\nu = YOUR_USERNAME\np = YOUR_PASSWORD\n"
            "[U2]\nu = own-account\np = own-secret-value\n")
        with tempfile.TemporaryDirectory() as td:
            urls = Path(td) / "in" / "config"
            urls.mkdir(parents=True)
            (urls / "urls.txt").write_text("https://example.invalid\n")
            cwd = os.getcwd()
            try:
                os.chdir(td)
                with mock.patch.object(config, "config_parser", parser), \
                        mock.patch.dict(os.environ, {}, clear=True):
                    _urls, accounts = config.parse_account_records(shuffle=True)
            finally:
                os.chdir(cwd)
        self.assertEqual([a[0] for a in accounts], ["U2"])


class HttpsGuardTests(unittest.TestCase):
    def test_non_https_rejected_before_post(self):
        session = mock.Mock()
        for url in ["http://example.invalid/api", "example.invalid/api", "", None]:
            with self.assertRaises(ValueError):
                network.post_json(session, url, {"password": "x"})
        session.post.assert_not_called()

    def test_https_allowed(self):
        session = mock.Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {"ok": True}
        session.post.return_value.raise_for_status.return_value = None
        self.assertEqual(
            network.post_json(session, "https://example.invalid/api", {}), {"ok": True})
        session.post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
