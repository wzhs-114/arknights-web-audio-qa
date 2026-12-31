"""Verify the checks can distinguish silence, absent data and inconsistent counts."""
import unittest
from unittest.mock import patch

from tools.check_evidence import DATA, read_csv, validate


class PublishedData(unittest.TestCase):
    def test_bundled_data(self):
        rows, n = validate()
        self.assertEqual((len(rows), n), (17, 809))
        self.assertIn("E4  game 0/136  web 81/136", rows)
        self.assertIn("E5  game 0/251  web 0/251", rows)

    def test_reject_invalid_exports(self):
        for role, value, reason in (
            ("web_n", "1", "missing peak"),
            ("game_peak", "0", "peak disagrees"),
            ("bin", "2", "discontinuous"),
        ):
            with self.subTest(field=role):
                rows = read_csv(DATA, "bins.csv")
                rows[0][role] = value
                with patch("tools.check_evidence.read_csv",
                           side_effect=[read_csv(DATA, "windows.csv"), rows]):
                    with self.assertRaisesRegex(ValueError, reason):
                        validate()
