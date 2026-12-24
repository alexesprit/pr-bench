"""No WinMac processes. Real file operations are confined to temporary directories."""

import errno
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from prbench import cache_stats, snapshots
from prbench.failures import Halt


class Copies(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.folder("source")
        self.rel = Path("shaders/namespace/01/entry")
        file = self.source / self.rel
        file.parent.mkdir(parents=True)
        file.write_bytes(b"seed" * 16384)
        (file.parent.parent / "warm-old.done").write_text("ok")
        (self.source / ".bench-warm.json").write_text("old")
        (self.source / ".pr-bench-owner").write_text("foreign")

    def folder(self, name):
        path = self.root / name
        path.mkdir()
        return path

    @unittest.skipUnless(sys.platform == "darwin", "requires Apple clonefile")
    def test_real_clonefile(self):
        a, b = self.folder("A"), self.folder("B")
        log = {}
        expected = snapshots.duplicate(self.source, a, False, log)
        self.assertEqual((log["cloned"], log["copied"]), (1, 0))
        snapshots.duplicate(self.source, b, False, {})
        self.assertEqual(len({(p / self.rel).stat().st_ino for p in (a, b, self.source)}), 3)
        (a / self.rel).write_bytes(b"changed")
        self.assertEqual(snapshots.inventory(snapshots.artifacts(b, strict=True)), expected)
        self.assertEqual((self.source / self.rel).read_bytes(), (b / self.rel).read_bytes())
        self.assertFalse((b / ".bench-warm.json").exists())
        self.assertFalse((b / ".pr-bench-owner").exists())
        self.assertFalse((b / "shaders/namespace/warm-old.done").exists())

    def test_copy_policy(self):
        with patch.object(snapshots, "clonefile", side_effect=OSError(errno.EXDEV, "other volume")):
            with self.assertRaisesRegex(ValueError, "allow_copy_fallback"):
                snapshots.duplicate(self.source, self.folder("rejected"), False, {})
            info = {}
            dest = self.folder("copy")
            snapshots.duplicate(self.source, dest, True, info)
            self.assertEqual(info["status"], "copied")
            (dest / self.rel).write_text("changed")
            self.assertEqual((self.source / self.rel).stat().st_size, 65536)
        with (
            patch.object(snapshots, "clonefile", side_effect=OSError(errno.EIO, "broken")),
            self.assertRaises(OSError),
        ):
            snapshots.duplicate(self.source, self.folder("fail"), True, {})

    def test_unsafe_paths(self):
        with self.assertRaises(Halt):
            snapshots.duplicate(self.source, self.source, True, {})
        (self.source / "shaders" / "bad").symlink_to(self.root)
        with self.assertRaises(Halt):
            snapshots.duplicate(self.source, self.folder("dest"), True, {})
        link = self.root / "link"
        link.symlink_to(self.source)
        with self.assertRaises(Halt):
            snapshots.duplicate(link, self.folder("dest2"), True, {})

    def test_preparation_gates(self):
        only = {"distinct": 3, "processed": 4, "total": 4, "cached": 2, "translated": 1, "refused": 0}
        cache_stats.validate({"only": only, "recent": {}})
        for extra in ({"skipped_scan": True}, {"processed": 3}, {"compute_failed": 1}):
            with self.assertRaises(ValueError):
                cache_stats.validate({"only": only | extra, "recent": {}})
        with self.assertRaisesRegex(ValueError, "unfinished"):
            cache_stats.validate({"only": only, "recent": {"resolved": 3, "requested": 4}})
