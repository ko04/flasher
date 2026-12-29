import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from flasher.pipeline import Pipeline
from flasher.scanner import Entry
from flasher.scheduler import schedule
from flasher.transports.smb import SMB


def entry(name, size=-1):
    return Entry(name, size, 0, 0)


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_overlap(self):
        # Block a sibling directory until the first subtree is already hashed.
        finished = asyncio.Event()
        created = set()
        hashed = set()
        listed = set()
        entries = [entry("a"), entry("b"), entry("a/data", 2), entry("b/empty")]

        async def send(remote, root, group, retry):
            item = group[0]
            if item.path == "b":
                await asyncio.wait_for(finished.wait(), 2)
            parent = item.path.rpartition("/")[0]
            if parent:
                self.assertIn(parent, created)
            created.add(item.path)

        async def check(remote, fn, kind, item, expected, resumed):
            if kind == "hash":
                self.assertIn(item.path, created)
                self.assertNotIn("b", created)
                hashed.add(item.path)
                finished.set()
            elif kind == "list":
                self.assertTrue(all(e.path in created for e in expected.values()))
                listed.add(item.path)

        remote = Mock(configure_workers=AsyncMock(return_value=3))
        with (
            patch("flasher.scheduler.smb.send", send),
            patch("flasher.scheduler.smb.execute", check),
        ):
            result = await schedule(
                remote,
                None,
                entries,
                {"smb"},
                {},
                3,
                Mock(),
                Mock(start=0.0),
                fixed=True,
                sha=True,
            )
        self.assertEqual(hashed, {"a/data"})
        self.assertEqual(listed, {"", "a", "b", "b/empty"})
        self.assertLessEqual(result["peak_in_flight"], 3)
        self.assertLess(result["first_check_seconds"], result["last_write_seconds"])

    def test_resume(self):
        p = Pipeline([entry("a"), entry("a/data", 1)], {"a", "a/data"}, True)
        kind, d = p.pop()
        self.assertEqual(kind, "dirs")
        self.assertFalse(p)
        p.finish(kind, d)
        while p:
            kind, e = p.pop()
            self.assertIn(kind, {"hash", "list"})
            p.finish(kind, e)
        p.check_complete()
        self.assertEqual(p.counts["hash"], 1)

    def test_empty_and_extra(self):
        p = Pipeline([], set(), False)
        kind, root = p.pop()
        self.assertEqual((kind, root.path), ("list", ""))
        with self.assertRaises(RuntimeError):
            p.check_complete()
        p.finish(kind, root)
        p.check_complete()
        with patch("smbclient.scandir") as ls:
            ls.return_value.__enter__.return_value = [Mock(name="extra")]
            ls.return_value.__enter__.return_value[0].name = "extra"
            with self.assertRaisesRegex(ValueError, "Unexpected"):
                SMB.check_listing("stage", {}, {})

    async def test_failed_digest_stops_pipeline(self):
        remote = Mock(configure_workers=AsyncMock(return_value=2))

        async def check(remote, fn, kind, *args):
            if kind == "hash":
                raise ValueError("SHA-256 mismatch")

        with (
            patch("flasher.scheduler.smb.send", AsyncMock()),
            patch("flasher.scheduler.smb.execute", check),
            self.assertRaisesRegex(ValueError, "SHA-256 mismatch"),
        ):
            await schedule(
                remote,
                None,
                [entry("file", 1)],
                {"smb"},
                {},
                2,
                Mock(),
                Mock(start=0.0),
                sha=True,
            )
