import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from flasher.cli import benchmark, upload
from flasher.scanner import Entry, M
from flasher.transports.smb import SMB, parse, validate


class SMBTests(unittest.IsolatedAsyncioTestCase):
    def test_address(self):
        self.assertEqual(
            parse("smb://nas:1445/share/中文%20文件"),
            ("nas", 1445, r"\\nas\share\中文 文件", 2),
        )
        for url in (
            "smb://user:secret@nas/share",
            "smb://nas/share/%2e%2e",
            "smb://nas/share/a%5Cb",
            "smb://nas/share/x%2Fy",
            "smb://nas",
            "smb://nas/share/abc:stream",
        ):
            with self.assertRaises(ValueError):
                parse(url)

    def test_collision(self):
        for names in (["a", "A"], ["a:b"], ["a\\b"], ["foo."], ["é", "e\u0301"]):
            with self.assertRaises(ValueError):
                validate([Entry(n, 1, 1, 1) for n in names])

    async def test_resume_reparse_point(self):
        from types import SimpleNamespace

        remote = SMB("smb://nas/share/out")
        remote.stage = r"\\nas\share\stage"
        directory = Entry("sub", -1, 0, 0)
        junction = SimpleNamespace(st_mode=0o040755, st_file_attributes=0x400)
        with (
            patch("smbclient.lstat", return_value=junction),
            self.assertRaisesRegex(ValueError, "reparse point"),
        ):
            await remote.check_resume([directory], {"sub"})

    async def test_offline(self):
        with tempfile.TemporaryDirectory() as td:
            for i in range(70):
                (Path(td) / str(i)).touch()
            opts = {
                "source": td,
                "dest": "smb://nas/share/new",
                "dry_run": True,
                "strategy": "auto",
                "sha256": False,
            }
            with patch.object(SMB, "__aenter__", side_effect=AssertionError):
                result = await upload(opts, True)
            self.assertEqual(result["estimated_batches"], {"smb": 3})
            opts["strategy"] = "tar"
            with self.assertRaises(ValueError):
                await upload(opts, True)

    @unittest.skipUnless(
        os.getenv("FLASHER_TEST_SMB"), "requires a disposable Samba share"
    )
    async def test_samba(self):
        parent = os.environ["FLASHER_TEST_SMB"]
        with (
            tempfile.TemporaryDirectory() as td,
            patch.dict(os.environ, FLASHER_HOME=td + "/state"),
        ):
            src = Path(td) / "src"
            src.mkdir()
            (src / "空 目录").mkdir()
            (src / "dir").mkdir()
            for i in range(68):
                (src / "dir" / str(i)).write_bytes(os.urandom(64))
            (src / "空").touch()
            (src / "big").write_bytes(os.urandom(2 * M + 17))
            dest = parent + "/" + uuid.uuid4().hex
            opts = {
                "source": str(src),
                "dest": dest,
                "strategy": "auto",
                "jobs": 4,
                "sha256": True,
            }
            async with SMB(parent) as client:
                self.assertEqual((await client.probe(1))["probe_bytes"], M)
            with (
                patch.object(SMB, "publish", side_effect=RuntimeError("stop")),
                self.assertRaisesRegex(RuntimeError, "stop"),
            ):
                await upload(opts, True, mode="fixed-smb")
            db = next((Path(td) / "state").glob("*.sqlite"))
            self.assertNotIn(
                os.environ["FLASHER_SMB_PASSWORD"].encode(), db.read_bytes()
            )
            result = await upload({}, True, db.stem)
            self.assertEqual(result["resumed"], 72)
            with self.assertRaisesRegex(RuntimeError, "Destination exists"):
                await upload(opts, True)
            results = await benchmark({**opts, "dest": parent, "runs": 1})
            self.assertEqual(set(results), {"single-smb", "fixed-smb", "adaptive"})
