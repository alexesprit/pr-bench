import unittest

from prbench.report import attempt_lines
from prbench.sizes import format_size


class Sizes(unittest.TestCase):
    def test_units(self):
        for size, expected in (
            (0, "0 B"),
            (1023, "1023 B"),
            (1024, "1 KiB"),
            (1536, "1.50 KiB"),
            (512 * 1024, "512 KiB"),
            (1024**2, "1.00 MiB"),
            (15360 * 1024, "15.00 MiB"),
            (1024**3, "1.00 GiB"),
            (2621440 * 1024, "2.50 GiB"),
            (1024**4, "1.00 TiB"),
        ):
            self.assertEqual(format_size(size), expected)
        self.assertEqual(format_size(2048, signed=True), "+2 KiB")
        self.assertEqual(format_size(-(1024**3), signed=True), "-1.00 GiB")

    def test_report_sums_before_formatting(self):
        records = [
            {
                "action": "removed",
                "resource": "cache",
                "KiB": 512,
                "logical_bytes": 1024**3,
                "free_bytes_delta": -1024,
            },
            {
                "action": "removed",
                "resource": "cache",
                "KiB": 512,
                "logical_bytes": 1024**3,
                "free_bytes_delta": -1024,
            },
        ]
        line = attempt_lines({"runs": [], "cleanup": records}, 1, "example")[-1]
        self.assertIn("cache 1.00 MiB", line)
        self.assertIn("cache logical 2.00 GiB", line)
        self.assertIn("observed free-space change -2 KiB", line)
