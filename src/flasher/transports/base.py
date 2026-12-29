import asyncio
import os
import re
import shlex
import shutil
import tempfile
from pathlib import Path, PurePosixPath
from shlex import quote as q


def destination(spec):
    host, sep, path = spec.partition(":")
    if (
        not sep
        or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", host)
        or not path.startswith("/")
        or ".." in path.split("/")
        or "\x00" in path
    ):
        raise ValueError("Expected [user@]host:/absolute/path without '..'")
    return host, PurePosixPath("/" + path.lstrip("/"))


async def run(args, data=b"", timeout=3600, cwd=None, stdin=None, env=None):
    p = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE if stdin is None else stdin,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(
            p.communicate(data if stdin is None else None), timeout
        )
    finally:
        if p.returncode is None:
            p.kill()
            await p.wait()
    if p.returncode:
        raise RuntimeError(
            f"{args[0]} exited {p.returncode}: {err.decode(errors='replace')[-1200:]}"
        )
    return out


class Remote:
    def __init__(self, spec):
        self.host, self.path = destination(spec)
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.ssh = [
            "ssh",
            "-oBatchMode=yes",
            "-oConnectTimeout=10",
            "-oServerAliveInterval=15",
            "-oServerAliveCountMax=3",
            "-oControlMaster=auto",
            "-oControlPersist=30",
            "-S",
            self.tmp.name + "/s",
        ]

    def cmd(self, script, **kw):
        return run([*self.ssh, self.host, script], **kw)

    async def __aenter__(self):
        try:
            out = await self.cmd(
                "for t in tar rsync sha256sum shasum; do if command -v $t >/dev/null; then echo $t; fi; done",
                timeout=20,
            )
            self.tools = set(out.decode().split())
            self.methods = {
                t for t in ("tar", "rsync") if t in self.tools and shutil.which(t)
            }
            if "rsync" in self.methods:
                try:
                    await run(["rsync", "-0dtR", "--files-from=-", "--version"])
                except RuntimeError:
                    self.methods.remove("rsync")
            if not self.methods:
                raise RuntimeError("No compatible tar or rsync on both ends")
            return self
        except BaseException:
            await self.__aexit__()
            raise

    async def __aexit__(self, *args):
        try:
            await run([*self.ssh, "-O", "exit", self.host], timeout=5)
        except (OSError, RuntimeError, TimeoutError):
            pass
        self.tmp.cleanup()

    async def prepare(self, task, resume):
        if self.path == PurePosixPath("/"):
            raise ValueError("Refusing root destination")
        self.stage = self.path.parent / (".flasher-" + task)
        # openrsync splits --rsync-path differently from GNU rsync. Keep paths
        # out of its argument parser and use a private, per-connection wrapper.
        self.wrapper = Path(self.tmp.name) / "transport"
        prefix = "cd " + q(str(self.stage)) + " && "
        self.wrapper.write_text(
            "shift\nexec " + shlex.join([*self.ssh, self.host, prefix]) + ' "$@"\n'
        )
        dst = q(str(self.path))
        tmp = q(str(self.stage))
        self.guard = f"if test -e {dst} || test -L {dst}; then echo 'Destination exists' >&2; exit 1; fi"
        action = (
            f"test -d {tmp} && test ! -L {tmp}" if resume else f"umask 077; mkdir {tmp}"
        )
        await self.cmd(f"{self.guard}; {action}")

    async def publish(self):
        src, dst = (q(str(p)) for p in (self.stage, self.path))
        await self.cmd(
            f"{self.guard}; if mv --help 2>&1 | grep -q -- '-T'; then mv -nT {src} {dst}; else mv -n {src} {dst}; fi && test ! -e {src} && test -d {dst}"
        )

    async def verify(self, entries, sha=False):
        # GNU find provides a single pass. BSD and BusyBox use a portable fallback.
        script = r"""set -e
if find . -maxdepth 0 -printf '' 2>/dev/null; then
  find . -mindepth 1 -printf '%y %s %P\0'
else
  find . ! -name . -exec sh -c '
    for f do
      if test -L "$f"; then exit 1
      elif test -d "$f"; then printf "d 0 %s\000" "${f#./}"
      elif test -f "$f"; then printf "f %d %s\000" "$(wc -c < "$f")" "${f#./}"
      else exit 1; fi
    done' sh {} +
fi"""
        cd = "cd " + q(str(self.stage)) + " && "
        out = await self.cmd(cd + "(\n" + script + "\n)")
        expected = {e.path: e for e in entries}
        for row in out.split(b"\0"):
            if not row:
                continue
            typ, size, name = row.split(b" ", 2)
            e = expected.pop(os.fsdecode(name), None)
            if (
                not e
                or typ != (b"d" if e.size < 0 else b"f")
                or (e.size >= 0 and int(size) != e.size)
            ):
                raise RuntimeError(f"Verification failed: {name!r}")
        if expected:
            raise RuntimeError(f"Missing: {next(iter(expected))!r}")
        if sha:
            tool = "sha256sum" if "sha256sum" in self.tools else "shasum -a 256"
            files = [e for e in entries if e.size >= 0]
            for i in range(0, len(files), 2000):
                group = files[i : i + 2000]
                commands = "set -e\n" + "".join(
                    f"{tool} < {q('./' + e.path)}\n" for e in group
                )
                hashes = await self.cmd(cd + "sh", data=commands.encode())
                if [line.split()[0].decode() for line in hashes.splitlines()] != [
                    e.digest for e in group
                ]:
                    raise RuntimeError("SHA-256 mismatch")
