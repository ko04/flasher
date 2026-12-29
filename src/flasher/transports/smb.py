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
from concurrent.futures import ThreadPoolExecutor
from queue import SimpleQueue
from threading import Lock
from urllib.parse import unquote, urlsplit

import smbclient
from smbclient._io import SMBFileIO, SMBFileTransaction, set_info
from smbprotocol.exceptions import SMBException
from smbprotocol.file_info import FileBasicInformation
from smbprotocol.structure import DateTimeField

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
        self.pool = None
        self.capacity = 1
        self.kw = {"port": port, "connection_cache": {}}

        self.channels = [self.kw]
        self.slots = SimpleQueue()
        self.count_lock = Lock()
        self.running = self.peak_workers = 0

    def connect(self, kw):
        return smbclient.register_session(
            self.host,
            username=self.user,
            password=self.password,
            connection_timeout=15,
            require_signing=True,
            **kw,
        )

    async def __aenter__(self):
        self.user, self.password = credentials()
        try:
            self.session = await asyncio.to_thread(self.connect, self.kw)
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *args):
        self.password = None
        if self.pool is not None:
            await asyncio.to_thread(self.pool.shutdown, wait=True)
        for kw in self.channels:
            await asyncio.to_thread(
                smbclient.reset_connection_cache,
                fail_on_error=False,
                connection_cache=kw["connection_cache"],
            )

    def negotiate(self, session, limit):
        # A small compound write consumes four credits. Reserve 25% for metadata and credit fluctuations.
        conn = session.connection
        target = min(limit, 128) * 4
        for _ in range(8):
            window = conn.sequence_window
            available = window["high"] - window["low"]
            if available >= target:
                break
            granted = conn.echo(
                sid=session.session_id,
                timeout=15,
                credit_request=target - available + 1,
            )
            if granted <= 1:
                break
        window = conn.sequence_window
        return max(1, min(limit, 128, (window["high"] - window["low"]) * 3 // 16))

    async def configure_workers(self, limit, initial=None):
        self.capacity = 0
        self.pool = ThreadPoolExecutor(max_workers=limit, thread_name_prefix="smb-file")
        return await self.grow(initial or limit)

    async def grow(self, target):
        # Only open sessions when measured demand exceeds existing credits.
        def setup():
            while self.capacity < target:
                kw = self.kw
                session = self.session
                if self.capacity:
                    kw = {"port": self.kw["port"], "connection_cache": {}}
                    self.channels.append(kw)
                    try:
                        session = self.connect(kw)
                        plain_dir(self.stage, kw)
                    except (SMBException, OSError):
                        break
                try:
                    count = self.negotiate(session, 128)
                except (SMBException, OSError):
                    if self.capacity:
                        break
                    raise
                for _ in range(count):
                    self.slots.put(kw)
                self.capacity += count
            return self.capacity

        return await asyncio.to_thread(setup)

    def write_small(self, src, dst, entry, kw):
        # CREATE + WRITE + SET_INFO + CLOSE with one round trip.
        with src.open("rb") as f:
            data = f.read(entry.size + 1)
        if len(data) != entry.size:
            raise ValueError(f"Source changed: {entry.path!r}")
        raw = SMBFileIO(dst, mode="xb", **kw)
        txn = SMBFileTransaction(raw)
        if data:
            txn += raw.fd.write(data, send=False)
        info = FileBasicInformation()
        info["last_write_time"] = entry.mtime // 100 + DateTimeField.EPOCH_FILETIME
        set_info(txn, info)
        txn.commit()
        if data and txn.results[0] != len(data):
            raise OSError("Short SMB write")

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
        kw = self.slots.get()
        try:
            with self.count_lock:
                self.running += 1
                self.peak_workers = max(self.peak_workers, self.running)
            self.copy_on_channel(root, group, retry, kw)
        finally:
            with self.count_lock:
                self.running -= 1
            self.slots.put(kw)

    def copy_on_channel(self, root, group, retry, kw):
        for e in group:
            dst = self.local_to_remote(e.path)
            if e.size < 0:
                try:
                    smbclient.mkdir(dst, **kw)
                except OSError as exc:
                    if not retry or exc.errno != 17:
                        raise
                    plain_dir(dst, kw)
                continue
            # A retry may replace only an unfinished file in our own staging area.
            if retry:
                try:
                    st = smbclient.lstat(dst, **kw)
                except OSError as exc:
                    if exc.errno != 2:
                        raise
                else:
                    if not stat.S_ISREG(st.st_mode) or st.st_file_attributes & 0x400:
                        raise ValueError("Unexpected object in SMB staging area")
                    smbclient.remove(dst, **kw)
            if not retry and e.size <= 65536:
                self.write_small(root / e.path, dst, e, kw)
                continue
            chunk = min(192 * 1024, max(8192, e.size))
            with (
                (root / e.path).open("rb") as src,
                smbclient.open_file(dst, "xb", buffering=chunk, **kw) as out,
            ):
                shutil.copyfileobj(src, out, chunk)
            smbclient.utime(dst, ns=(e.mtime, e.mtime), **kw)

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
                            continue
                        else:
                            raise RuntimeError(f"SMB verification failed: {name!r}")
            if pending:
                raise RuntimeError(f"Missing: {next(iter(pending))!r}")

        await asyncio.to_thread(check)
        if sha:
            # Keep reads bounded even when the upload window is very large.
            files = iter(e for e in entries if e.size >= 0)

            def digest(entry):
                if 0 < entry.size <= 65536:
                    raw = SMBFileIO(
                        self.local_to_remote(entry.path), mode="rb", **self.kw
                    )
                    txn = SMBFileTransaction(raw)
                    txn += raw.fd.read(0, entry.size, send=False)
                    txn.commit()
                    if hashlib.sha256(txn.results[0]).hexdigest() != entry.digest:
                        raise RuntimeError(f"SHA-256 mismatch: {entry.path!r}")
                    return
                h = hashlib.sha256()
                with smbclient.open_file(
                    self.local_to_remote(entry.path), "rb", buffering=65536, **self.kw
                ) as f:
                    while block := f.read(65536):
                        h.update(block)
                if h.hexdigest() != entry.digest:
                    raise RuntimeError(f"SHA-256 mismatch: {entry.path!r}")

            async def reader():
                for entry in files:
                    await asyncio.get_running_loop().run_in_executor(
                        self.pool, digest, entry
                    )

            tasks = [
                asyncio.create_task(reader()) for _ in range(min(32, self.capacity))
            ]
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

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
    job = asyncio.get_running_loop().run_in_executor(
        remote.pool, remote.copy, root, entries, retry
    )
    try:
        await asyncio.shield(job)
    except asyncio.CancelledError:
        await asyncio.gather(job, return_exceptions=True)
        raise
    except SMBException as exc:
        raise RuntimeError(str(exc)) from exc
