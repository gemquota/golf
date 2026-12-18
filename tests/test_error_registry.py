"""Registry coverage and legacy namespace normalization."""
import unittest
from http.client import responses
from errors import ERRORS, classify_exception, get_error, normalize_error_code


class ErrorRegistryTests(unittest.TestCase):
    def test_all_http_statuses_are_registered(self):
        for status in responses:
            if 300 <= status <= 599:
                self.assertIn(str(status), ERRORS)

    def test_legacy_values_normalize_without_http_auth_collision(self):
        expected = {
            101: "N01", 102: "N02", 103: "N03", 104: "N04", 105: "N05",
            201: "P01", 202: "P02", 301: "S01", 302: "S02",
            304: "S03", 1304: "304", 200: "200",
        }
        for old, new in expected.items():
            self.assertEqual(normalize_error_code(old), new)
        self.assertEqual(normalize_error_code("304"), "304")

    def test_auth_and_http_304_are_distinct(self):
        class AuthenticationError(Exception):
            pass
        class HTTPNotModifiedError(Exception):
            pass
        self.assertEqual(classify_exception(AuthenticationError("login rejected")), "S03")
        self.assertEqual(classify_exception(HTTPNotModifiedError("not modified")), "304")
        self.assertEqual(get_error("N01").family, "network")


if __name__ == "__main__":
    unittest.main()
