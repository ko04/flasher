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
            remote.slots.put(remote.kw)
            remote.check("dirs", directory, {}, True)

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
            self.assertEqual(result["estimated_batches"], {"smb": 70})
            self.assertIsNone(result["job_limit"])
            opts["jobs"] = 4096
            self.assertEqual((await upload(opts, True))["job_limit"], 4096)
            opts["fixed_jobs"] = 513
            with self.assertRaises(ValueError):
                await upload(opts, True)
            opts["fixed_jobs"] = 32
            self.assertTrue((await upload(opts, True))["fixed"])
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


class FileWindowTests(unittest.IsolatedAsyncioTestCase):
    def test_grow_and_backoff(self):
        from flasher.optimizer import SMBControl

        control = SMBControl(4096)
        for rate in (100, 190, 310, 420, 650, 900):
            control.sample(rate)
        self.assertEqual(control.history, [32, 64, 128, 256, 512, 1024, 2048])
        control.sample(200)
        self.assertEqual(control.jobs, 2048)
        control.sample(200)
        self.assertEqual(control.jobs, 1024)
        control.fail()
        self.assertEqual(control.jobs, 512)
        with self.assertRaises(ValueError):
            SMBControl(0)
        with self.assertRaises(ValueError):
            SMBControl(513, fixed=True)

    async def test_pool_can_expand_beyond_four_connections(self):
        from unittest.mock import Mock

        remote = SMB("smb://nas/share/out")
        remote.session = Mock()
        remote.stage = "stage"
        with (
            patch.object(remote, "negotiate", return_value=96),
            patch.object(remote, "connect"),
            patch("flasher.transports.smb.plain_dir"),
        ):
            self.assertEqual(await remote.configure_workers(1500, 32), 96)
            self.assertEqual(len(remote.channels), 1)
            self.assertGreaterEqual(await remote.grow(800), 800)
            self.assertGreater(len(remote.channels), 4)
        remote.pool.shutdown()

    def test_credit_budget(self):
        from unittest.mock import Mock

        session = Mock()
        session.connection.sequence_window = {"low": 100, "high": 612}
        remote = SMB("smb://nas/share/out")
        self.assertEqual(remote.negotiate(session, 512), 96)
        session.connection.sequence_window["high"] = 164
        session.connection.echo.return_value = 1
        self.assertEqual(remote.negotiate(session, 512), 12)

    async def test_real_file_slots(self):
        import asyncio
        from unittest.mock import AsyncMock, Mock

        from flasher.scheduler import schedule

        files = [Entry(str(i), 4096, 0, 0) for i in range(525)]
        remote = Mock()
        remote.configure_workers = AsyncMock(return_value=512)
        store = Mock()
        monitor = Mock(start=0.0)
        running = peak = 0

        async def send(remote, root, group, retry):
            nonlocal running, peak
            self.assertEqual(len(group), 1)
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0)
            running -= 1

        with (
            patch("flasher.scheduler.smb.send", send),
            patch("flasher.scheduler.smb.execute", AsyncMock()),
            patch("flasher.scheduler.resource.getrlimit", return_value=(4096, 4096)),
        ):
            report = await schedule(
                remote, None, files, {"smb"}, {}, 512, store, monitor, fixed=True
            )
        self.assertEqual(peak, 512)
        self.assertEqual(report["peak_in_flight"], 512)
        self.assertEqual(report["best_jobs"], 512)
        self.assertEqual(sum(len(c.args[0]) for c in store.mark.call_args_list), 525)
