import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flasher.cli import benchmark, methods_for, upload
from flasher.optimizer import Control
from flasher.probe import probe
from flasher.scanner import Entry, M, scan
from flasher.scheduler import Queue
from flasher.transports.base import Remote, destination


class Logic(unittest.TestCase):
    def test_control(self):
        c = Control(3)
        for r in (100, 150, 200):
            c.sample(r)
        self.assertEqual(c.jobs, 3)
        c.sample(20)
        c.sample(10)
        self.assertEqual(c.jobs, 1)

    def test_queue(self):
        files = [Entry(str(i), 1024, 0, 0) for i in range(2001)] + [
            Entry("big", 500 * M, 0, 0)
        ]
        queue = Queue(files, {"rsync", "tar"}, {})
        self.assertEqual(queue.pop()[0], "large")
        self.assertEqual(len(queue.pop()[2]), 2000)
        self.assertEqual(len(queue.pop()[2]), 1)
        self.assertFalse(queue)
        self.assertEqual(methods_for("auto", {"tar"}), {"tar"})
        with self.assertRaises(ValueError):
            methods_for("rsync", {"tar"})

    def test_paths(self):
        for spec in ("-option:/a", "host:relative", "host:/a/../b"):
            with self.assertRaises(ValueError):
                destination(spec)


class Transfer(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        shim = self.base / "ssh"
        shim.write_text("""#!/bin/sh
while [ "$#" -gt 0 ]; do
  case "$1" in
    -O) exit 0 ;;
    stub) shift; exec /bin/sh -c "$*" ;;
    *) shift ;;
  esac
done
exit 1
""")
        shim.chmod(0o700)
        env = patch.dict(
            os.environ,
            PATH=str(self.base) + ":" + os.environ["PATH"],
            FLASHER_HOME=str(self.base / "state"),
        )
        env.start()
        self.addCleanup(env.stop)
        self.src = self.base / "src"
        self.src.mkdir()
        (self.src / "空 目录").mkdir()
        (self.src / "sub").mkdir()
        (self.src / "sub" / "a\n'中文 *").write_bytes(b"hi")
        (self.src / "-name").write_bytes(b"")
        (self.src / "skip").symlink_to("sub")
        (self.src / "medium").write_bytes(b"x" * (M + 1))
        self.parent = self.base / "out ' folder"
        self.parent.mkdir()
        self.dst = self.parent / "result"
        self.opts = {
            "source": str(self.src),
            "dest": "stub:" + str(self.dst),
            "jobs": 3,
            "sha256": True,
            "strategy": "auto",
        }

    def test_dashboard_upload(self):
        from flasher.web import Dashboard

        board = Dashboard()
        board.start({**self.opts, "command": "upload", "strategy": "tar"})
        board.worker.join(30)
        cur = board.snapshot()["current"]
        self.assertEqual(cur["phase"], "已完成", cur)
        self.assertEqual(cur["files"], 3)
        self.assertEqual(cur["used"], cur["total"])
        self.assertEqual(
            (self.dst / "medium").read_bytes(), (self.src / "medium").read_bytes()
        )

    async def test_tar(self):
        self.opts["strategy"] = "tar"
        await self.check_upload()

    @unittest.skipUnless(shutil.which("rsync"), "rsync required")
    async def test_rsync(self):
        self.opts["strategy"] = "rsync"
        await self.check_upload()

    async def test_auto(self):
        await self.check_upload()

    async def check_upload(self):
        result = await upload(self.opts, True)
        self.assertEqual(result["skipped"], ["skip"])
        self.assertEqual(result["files"], 3)
        self.assertTrue((self.dst / "空 目录").is_dir())
        self.assertFalse((self.dst / "skip").is_symlink())
        self.assertEqual(
            int((self.dst / "medium").stat().st_mtime),
            int((self.src / "medium").stat().st_mtime),
        )
        with self.assertRaisesRegex(RuntimeError, "Destination exists"):
            await upload(self.opts, True)

    async def test_resume(self):
        with (
            patch.object(Remote, "publish", side_effect=RuntimeError("interrupted")),
            self.assertRaisesRegex(RuntimeError, "interrupted"),
        ):
            await upload(self.opts, True)
        task = next((self.base / "state").glob("*.sqlite")).stem
        self.assertFalse(self.dst.exists())
        result = await upload({}, True, task)
        self.assertFalse(result["batches"])
        self.assertTrue(self.dst.exists())

    async def test_changed(self):
        with (
            patch.object(Remote, "publish", side_effect=RuntimeError("interrupted")),
            self.assertRaises(RuntimeError),
        ):
            await upload(self.opts, True)
        task = next((self.base / "state").glob("*.sqlite")).stem
        (self.src / "new").touch()
        with self.assertRaisesRegex(RuntimeError, "Source changed"):
            await upload({}, True, task)

    async def test_probe(self):
        async with Remote(self.opts["dest"]) as remote:
            data = await probe(remote)
            self.assertLessEqual(data["probe_bytes"], 32 * M)
            self.assertGreater(data["bytes_per_second"], 0)

    async def test_corruption(self):
        async with Remote(self.opts["dest"]) as remote:
            remote.stage = self.src
            (self.src / "skip").unlink()
            entries, _ = scan(self.src, True)
            (self.src / "sub" / "a\n'中文 *").write_bytes(b"no")
            with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                await remote.verify(entries, True)

    @unittest.skipUnless(shutil.which("rsync"), "rsync required")
    async def test_benchmark(self):
        self.opts.update(dest="stub:" + str(self.parent), runs=1)
        results = await benchmark(self.opts)
        self.assertEqual(len(results), 4)

    async def test_probe_budget(self):
        async with Remote(self.opts["dest"]) as remote:
            report = await probe(remote, 8)
            self.assertLessEqual(report["probe_bytes"], 8 * M)

    async def test_partial_resume(self):
        from flasher.transports import tar_ssh

        self.opts["strategy"] = "tar"
        original = tar_ssh.send
        calls = 0

        async def interrupt(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ValueError("stopped")
            await original(*args)

        with (
            patch.object(tar_ssh, "send", interrupt),
            self.assertRaisesRegex(RuntimeError, "stopped"),
        ):
            await upload(self.opts, True)
        task = next((self.base / "state").glob("*.sqlite")).stem
        result = await upload({}, True, task)
        self.assertGreater(result["resumed"], 0)
        self.assertTrue(result["batches"])
        self.assertEqual(result["files"], 3)

    async def test_disjoint_pilots(self):
        files = [Entry(str(i), 4096, 0, 0) for i in range(5000)]
        queue = Queue(files, {"tar", "rsync"}, {})
        first, second = queue.pop(), queue.pop()
        self.assertEqual((first[1], second[1]), ("tar", "rsync"))
        self.assertFalse(set(first[2]).intersection(second[2]))
        self.assertEqual(len(first[2]), 512)

    async def test_empty_tree(self):
        root = self.base / "empty"
        root.mkdir()
        self.opts["source"] = str(root)
        result = await upload(self.opts, True)
        self.assertEqual(result["files"], 0)
        self.assertTrue(self.dst.is_dir())
