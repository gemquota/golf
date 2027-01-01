import csv
import tempfile
import unittest
from pathlib import Path

from filter_bonuses import filter_csv, keep_row

CASES = [
    ({"name": "Tiny", "amount": "0.39", "minwithdraw": "10"}, False),
    ({"name": "Edge", "amount": "0.4", "minwithdraw": "10"}, True),
    ({"name": "Plain", "amount": "10", "minwithdraw": "10"}, True),   # ratio=1 strict
    ({"name": "Plain", "amount": "10", "minwithdraw": "50"}, True),   # ratio=5 strict
    ({"name": "Plain", "amount": "10", "minwithdraw": "11"}, False),  # ratio=1.1
    ({"name": "Plain", "amount": "10", "minwithdraw": "49"}, False),  # ratio=4.9
    ({"name": "Daily Commission", "amount": "10", "minwithdraw": "30"}, True),
    ({"name": "Downline Bonus", "amount": "10", "minwithdraw": "30"}, True),
    ({"name": "COMMISSION X", "amount": "10", "minwithdraw": "30"}, True),
    ({"name": "Plain", "amount": "10", "minwithdraw": "60"}, True),
    ({"name": "Plain", "amount": "10", "minwithdraw": "300"}, True),  # ratio=30
    ({"name": "Plain", "amount": "10", "minwithdraw": "301"}, False),
    ({"name": "Commission", "amount": "10", "minwithdraw": "400"}, False),
    ({"name": "NoMin", "amount": "10", "minwithdraw": ""}, True),
    ({"name": "NoAmt", "amount": "", "minwithdraw": "10"}, True),
    ({"name": "Eff", "amount": "10", "minwithdraw": "1000",
      "effective_minwithdraw": "30"}, False),
    ({"name": "Site", "amount": "10", "site_minwithdraw": "400"}, False),
]


class FilterBonusesTests(unittest.TestCase):
    def test_keep_row_cases(self):
        for row, expected in CASES:
            with self.subTest(row=row):
                self.assertEqual(keep_row(row)[0], expected)

    def test_filter_csv_writes_filtered_beside_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "Dayne_Bonuses.csv"
            dst = Path(tmp) / "Dayne_Bonuses_Filtered.csv"
            with src.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=["name", "amount", "minwithdraw"])
                writer.writeheader()
                writer.writerow({"name": "Keep", "amount": "10", "minwithdraw": "60"})
                writer.writerow({"name": "Drop", "amount": "10", "minwithdraw": "30"})
            counts = filter_csv(src, dst)
            self.assertEqual((counts["total"], counts["kept"]), (2, 1))
            with dst.open(newline="", encoding="utf-8") as handle:
                self.assertEqual([r["name"] for r in csv.DictReader(handle)], ["Keep"])


if __name__ == "__main__":
    unittest.main()
