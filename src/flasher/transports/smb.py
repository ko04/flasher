"""Direct SMB2/3 transport. All blocking network calls run off the event loop."""

import asyncio
import getpass
import hashlib
import ntpath
import os
import re
import shutil
import stat
import sys
import time
import unicodedata
import uuid
from urllib.parse import unquote, urlsplit

import smbclient
from smbprotocol.exceptions import SMBException

from ..scanner import M


def component(value):
    if (
        not value
        or value.endswith((" ", "."))
        or re.search(r'[\x00-\x1f<>:"/\\|?*]', value)
    ):
        raise ValueError(f"Unsupported SMB path component: {value!r}")
    return value


def parse(spec):
    url = urlsplit(spec)
    if (
        url.scheme != "smb"
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or not re.fullmatch(r"[\w.-]+", url.hostname)
        or url.port == 0
        or any(ord(c) < 32 for c in spec)
    ):
        raise ValueError("Use smb://server[:port]/share/path without credentials")
    parts = [
        component(unquote(s, errors="strict")) for s in url.path.strip("/").split("/")
    ]
    return (
        url.hostname,
        url.port or 445,
        "\\\\" + url.hostname + "\\" + "\\".join(parts),
        len(parts),
    )


def validate(entries):
    seen = set()
    for entry in entries:
        for part in entry.path.split("/"):
            component(part)
        key = unicodedata.normalize("NFC", entry.path).casefold()
        if key in seen:
            raise ValueError(f"SMB name collision: {entry.path!r}")
        seen.add(key)


def credentials():
    user = os.environ.get("FLASHER_SMB_USER")
    password = os.environ.get("FLASHER_SMB_PASSWORD")
    if not user and sys.stdin.isatty():
        print("SMB username: ", file=sys.stderr, end="", flush=True)
        user = input().strip()
    if not password and sys.stdin.isatty():
        password = getpass.getpass("SMB password: ")
    if not user or not password:
        raise ValueError(
            "Set FLASHER_SMB_USER and FLASHER_SMB_PASSWORD or use an interactive terminal"
        )
    return user, password


def plain_dir(path, kw):
    st = smbclient.lstat(path, **kw)
    if not stat.S_ISDIR(st.st_mode) or st.st_file_attributes & 0x400:
        raise ValueError("Expected a regular SMB directory, not a reparse point")


class SMB:
    methods = frozenset({"smb"})

    def __init__(self, spec):
        self.host, port, self.path, self.depth = parse(spec)
        self.kw = {"port": port, "connection_cache": {}}

    async def __aenter__(self):
        user, password = credentials()
        try:
            await asyncio.to_thread(
                smbclient.register_session,
                self.host,
                username=user,
                password=password,
                connection_timeout=15,
                require_signing=True,
                **self.kw,
            )
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *args):
        await asyncio.to_thread(
            smbclient.reset_connection_cache,
            fail_on_error=False,
            connection_cache=self.kw["connection_cache"],
        )

    async def prepare(self, task, resume):
        if self.depth < 2:
            raise ValueError("Choose a new directory beneath the SMB share")
        self.stage = ntpath.join(ntpath.dirname(self.path), ".flasher-" + task)

        def create():
            try:
                smbclient.lstat(self.path, **self.kw)
            except FileNotFoundError:
                pass
            except OSError as exc:
                if exc.errno != 2:
                    raise
            else:
                raise FileExistsError("Destination exists")
            if resume:
                plain_dir(self.stage, self.kw)
            else:
                smbclient.mkdir(self.stage, **self.kw)

        await asyncio.to_thread(create)

    def local_to_remote(self, name):
        return ntpath.join(self.stage, *name.split("/"))

    async def check_resume(self, entries, done):
        # Validate parent directories in order before retrying any file writes.
        def check():
            for entry in entries:
                if entry.size < 0 and entry.path in done:
                    plain_dir(self.local_to_remote(entry.path), self.kw)

        await asyncio.to_thread(check)

    def copy(self, root, group, retry):
        for e in group:
            dst = self.local_to_remote(e.path)
            if e.size < 0:
                try:
                    smbclient.mkdir(dst, **self.kw)
                except OSError as exc:
                    if not retry or exc.errno != 17:
                        raise
                    plain_dir(dst, self.kw)
                continue
            # A retry may replace only an unfinished file in our own staging area.
            if retry:
                try:
                    st = smbclient.lstat(dst, **self.kw)
                except OSError as exc:
                    if exc.errno != 2:
                        raise
                else:
                    if not stat.S_ISREG(st.st_mode) or st.st_file_attributes & 0x400:
                        raise ValueError("Unexpected object in SMB staging area")
                    smbclient.remove(dst, **self.kw)
            with (
                (root / e.path).open("rb") as src,
                smbclient.open_file(dst, "xb", buffering=M, **self.kw) as out,
            ):
                shutil.copyfileobj(src, out, M)
            smbclient.utime(dst, ns=(e.mtime, e.mtime), **self.kw)

    async def publish(self):
        await asyncio.to_thread(smbclient.rename, self.stage, self.path, **self.kw)

    async def verify(self, entries, sha=False):
        def check():
            pending = {e.path: e for e in entries}
            stack = [("", self.stage)]
            while stack:
                prefix, folder = stack.pop()
                with smbclient.scandir(folder, **self.kw) as it:
                    for obj in it:
                        name = prefix + component(obj.name)
                        e = pending.pop(name, None)
                        if (
                            e is None
                            or obj.smb_info.file_attributes & 0x400
                            or obj.is_symlink()
                        ):
                            raise RuntimeError(f"Unexpected SMB entry: {name!r}")
                        path = self.local_to_remote(name)
                        if e.size < 0 and obj.is_dir(follow_symlinks=False):
                            stack.append((name + "/", path))
                        elif (
                            e.size >= 0
                            and obj.is_file(follow_symlinks=False)
                            and obj.smb_info.end_of_file == e.size
                        ):
                            if sha:
                                with smbclient.open_file(path, "rb", **self.kw) as f:
                                    if (
                                        hashlib.file_digest(f, "sha256").hexdigest()
                                        != e.digest
                                    ):
                                        raise RuntimeError(
                                            f"SHA-256 mismatch: {name!r}"
                                        )
                        else:
                            raise RuntimeError(f"SMB verification failed: {name!r}")
            if pending:
                raise RuntimeError(f"Missing: {next(iter(pending))!r}")

        await asyncio.to_thread(check)

    async def probe(self, budget=32, staged=False):
        def measure():
            folder = self.stage if staged else self.path
            start = time.monotonic()
            plain_dir(folder, self.kw)
            latency = time.monotonic() - start
            path = ntpath.join(folder, ".flasher-probe-" + uuid.uuid4().hex)
            sent = 0
            f = smbclient.open_file(path, "xb", buffering=M, **self.kw)
            try:
                start = time.monotonic()
                with f:
                    for _ in range(budget):
                        f.write(os.urandom(M))
                        sent += M
                        if time.monotonic() - start >= 3:
                            break
                elapsed = time.monotonic() - start
            finally:
                smbclient.remove(path, **self.kw)
            return {
                "methods": ["smb"],
                "latency_ms": latency * 1000,
                "probe_bytes": sent,
                "bytes_per_second": sent / elapsed,
            }

        return await asyncio.to_thread(measure)


async def send(remote, root, entries, retry=False):
    job = asyncio.create_task(asyncio.to_thread(remote.copy, root, entries, retry))
    try:
        await asyncio.shield(job)
    except asyncio.CancelledError:
        await asyncio.gather(job, return_exceptions=True)
        raise
    except SMBException as exc:
        raise RuntimeError(str(exc)) from exc
