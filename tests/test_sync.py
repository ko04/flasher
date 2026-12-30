import os
import tempfile
import unittest
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from flasher.cli import upload
from flasher.scanner import Entry
from flasher.sync import compare, plan, publish, resolve, sync
from flasher.transports.smb import SMB, HashMismatch


class SyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.remote = SMB("smb://nas/share/existing")
        self.remote.stage = "stage"
        self.stamp = datetime.fromtimestamp(1, UTC)

    def test_skip_and_prune(self):
        entries = [
            Entry(name, size, 10**9, 1)
            for name, size in [
                ("existing", -1),
                ("existing/same", 3),
                ("existing/new", -1),
                ("existing/new/sub", -1),
                ("existing/new/sub/file", 0),
                ("empty", -1),
            ]
        ]
        with patch(
            "flasher.sync.listing",
            side_effect=[
                {
                    "existing": ("existing", -1, None, False),
                    "extra": ("extra", 2, None, False),
                },
                {"same": ("same", 3, self.stamp, False)},
            ],
        ) as ls:
            delta = compare(self.remote, entries)
        self.assertEqual(ls.call_count, 2)
        self.assertEqual((delta.matched, delta.extra), (1, 1))
        self.assertEqual([e.path for e in delta.frontier], ["empty", "existing/new"])
        staged, ancestors = plan(entries, delta)
        self.assertEqual(ancestors, {"existing"})
        self.assertEqual(set(staged), set(entries) - {entries[1]})
        with (
            patch("smbclient.rename", side_effect=FileExistsError),
            patch("smbclient.rmdir") as remove,
            self.assertRaises(FileExistsError),
        ):
            publish(self.remote, delta, ancestors, 1)
        remove.assert_not_called()

    def test_keep_conflicts_and_check_ambiguous(self):
        entries = [
            Entry(name, 3, 0, 1, "digest")
            for name in ["A", "link", "short", "diff", "equal"]
        ]
        items = {name: (name, 3, self.stamp, False) for name in ["a", "diff", "equal"]}
        items.update(
            link=("link", 3, self.stamp, True), short=("short", 1, self.stamp, False)
        )
        with patch("flasher.sync.listing", return_value=items):
            delta = compare(self.remote, entries)
        self.remote.check_hash = Mock(side_effect=[HashMismatch(), None])
        resolve(self.remote, None, delta, 1)
        self.assertEqual(delta.conflicts, ["A", "link", "short", "diff"])
        self.assertEqual(delta.matched, 1)
        self.assertFalse(delta.missing)

    @unittest.skipUnless(
        os.getenv("FLASHER_TEST_SMB"), "requires a disposable Samba share"
    )
    async def test_samba_incremental(self):
        with (
            tempfile.TemporaryDirectory() as td,
            patch.dict(os.environ, FLASHER_HOME=td + "/state"),
        ):
            src = Path(td) / "src"
            src.mkdir()
            (src / "old").write_bytes(b"abc")
            (src / "dir").mkdir()
            opts = {
                "source": str(src),
                "dest": os.environ["FLASHER_TEST_SMB"] + "/" + uuid.uuid4().hex,
                "sha256": True,
                "jobs": 4,
                "strategy": "auto",
                "dry_run": False,
            }
            await upload(opts, True)
            (src / "old").write_bytes(b"xyz")
            (src / "dir" / "new").touch()
            (src / "sub").mkdir()
            (src / "sub" / "空").mkdir()
            (src / "sub" / "file").write_bytes(b"new")
            preview = await sync(dict(opts, dry_run=True), True)
            self.assertEqual(preview["missing_files"], 2)
            self.assertEqual(preview["conflicts"], ["old"])
            self.assertEqual((await sync(opts, True))["uploaded"], 2)
            (src / "old").write_bytes(b"abc")
            result = await sync(opts, True)
            self.assertEqual(
                (result["matched"], result["uploaded"], result["conflicts"]), (3, 0, [])
            )
