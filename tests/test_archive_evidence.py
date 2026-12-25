"""Sanitized archive records from the two upstream log formats."""

import tempfile
import unittest
from pathlib import Path

from prbench import cache_stats, evidence
from prbench.config import SERIES_X

METAL4 = "winmac_metal: shader cache /example/archive (compiler=metal4, 9 shards read, req_tpg=1)"
METAL3 = "winmac_metal: shader cache /example/archive (compiler=metal3, 16 pipeline archives read)"
COMMAND4 = "winmac_metal: Metal 4 command path active"
SERIALIZATION = "winmac_metal: binary archive serialization failed for shard-0.tmp (Failed to generate machO)"


class ArchiveEvidenceTests(unittest.TestCase):
    def test_compiler_and_commands_are_independent(self):
        self.assertEqual(SERIES_X["WINMAC_METAL_MTL4_COMPILER"], "1")
        for command, compiler, line, expected in (
            ("1", "0", METAL3, 16),
            ("0", "1", METAL4, 9),
            ("1", "1", METAL4, 9),
            ("1", None, METAL3, 16),
        ):
            with self.subTest(command=command, compiler=compiler):
                env = {"WINMAC_METAL4_CMD": command}
                if compiler is not None:
                    env["WINMAC_METAL_MTL4_COMPILER"] = compiler
                log = line + ("\n" + COMMAND4 if command == "1" else "")
                self.assertEqual(evidence.metal_cache(log, env, "validation", {})["shards_read"], expected)

    def test_distinct_protocol_failures(self):
        for log, env, error in (
            (COMMAND4, {}, "missing Metal archive read evidence"),
            (METAL3 + "\n" + COMMAND4, SERIES_X, "Metal compiler mismatch"),
            (METAL4, SERIES_X, "Metal command backend mismatch"),
            (METAL3 + "\n" + COMMAND4, {"WINMAC_METAL4_CMD": "0"}, "Metal command backend mismatch"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                evidence.metal_cache(log, env, "validation", {})

    def test_eight_failures_invalidate_readable_archives(self):
        log = "\n".join([METAL3, COMMAND4, *([SERIALIZATION] * 8), "metal_archive failures=8"])
        report = {}
        with self.assertRaisesRegex(ValueError, r"serialization failed \(8 failures\)"):
            evidence.metal_cache(log, {"WINMAC_METAL4_CMD": "1"}, "validation", report)
        self.assertEqual(report["archive_serialization_failures"], {"validation": 8})
        with tempfile.TemporaryDirectory() as temp:
            offline = Path(temp) / "prewarm-only.log"
            offline.write_text(log)
            with self.assertRaisesRegex(
                ValueError, r"offline only Metal archive serialization failed \(8 failures\)"
            ):
                cache_stats.validate({"only": cache_stats.offline(offline), "recent": {}})
