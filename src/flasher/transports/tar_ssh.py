import asyncio
import os
import shlex


async def send(remote, root, entries, retry=False):
    read, write = os.pipe()
    try:
        tar = await asyncio.create_subprocess_exec(
            "tar",
            "-cf",
            "-",
            "--no-recursion",
            "--null",
            "-T",
            "-",
            cwd=root,
            env={**os.environ, "COPYFILE_DISABLE": "1"},
            stdin=asyncio.subprocess.PIPE,
            stdout=write,
            stderr=asyncio.subprocess.PIPE,
        )
    except BaseException:
        os.close(read)
        raise
    finally:
        os.close(write)

    async def produce():
        _, err = await tar.communicate(
            b"".join(os.fsencode("./" + e.path) + b"\0" for e in entries)
        )
        if tar.returncode:
            raise RuntimeError(err.decode(errors="replace") or "tar failed")

    try:
        producer = asyncio.create_task(produce())
        await remote.cmd(
            "cd " + shlex.quote(str(remote.stage)) + " && tar -xf -", stdin=read
        )
        await producer
    finally:
        os.close(read)
        if tar.returncode is None:
            tar.kill()
        await asyncio.gather(producer, return_exceptions=True)
        await tar.wait()
