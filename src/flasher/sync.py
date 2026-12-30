"""Add missing files to an existing SMB tree without replacing destination data."""

import asyncio
import hashlib
import ntpath
import sys
import time
import unicodedata
import uuid
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path

import smbclient
from smbclient._io import SMBDirectoryIO
from smbprotocol.file_info import FileInformationClass

from .monitor import Monitor, emit
from .scanner import scan
from .scheduler import schedule
from .transports import smb


def key(name):
    return unicodedata.normalize("NFC", name).casefold()


def listing(path, kw):
    result = {}
    # Read all SMB result pages without constructing an SMB file handle per item.
    with SMBDirectoryIO(path, share_access="rwd", **kw) as directory:
        for row in directory.query_directory(
            "*", FileInformationClass.FILE_ID_FULL_DIRECTORY_INFORMATION
        ):
            actual = row["file_name"].get_value().decode("utf-16-le")
            if actual in (".", ".."):
                continue
            name = key(actual)
            if name in result:
                raise ValueError("Ambiguous remote directory entries")
            attrs = row["file_attributes"].get_value()
            size = -1 if attrs & 16 else row["end_of_file"].get_value()
            result[name] = (
                actual,
                size,
                row["last_write_time"].get_value(),
                bool(attrs & 0x400),
            )
    return result


@dataclass
class Delta:
    missing: list = field(default_factory=list)
    frontier: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)
    uncertain: list = field(default_factory=list)
    matched: int = 0
    extra: int = 0
    listings: int = 0


def compare(remote, entries, jobs=None, sha=False):
    children = defaultdict(list)
    for e in entries:
        children[e.path.rpartition("/")[0]].append(e)
    delta = Delta()
    pending = [""]
    workers = min(jobs or 48, 48)
    with ThreadPoolExecutor(workers) as pool:
        active = {}
        while pending or active:
            while pending and len(active) < workers * 2:
                parent = pending.pop()
                path = (
                    ntpath.join(remote.path, *parent.split("/"))
                    if parent
                    else remote.path
                )
                active[pool.submit(listing, path, remote.kw)] = parent
            finished, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in finished:
                parent = active.pop(future)
                items = future.result()
                delta.listings += 1
                for e in children[parent]:
                    name = e.path.rpartition("/")[2]
                    item = items.pop(key(name), None)
                    if item is None:
                        delta.frontier.append(e)
                        stack = [e]
                        while stack:
                            child = stack.pop()
                            delta.missing.append(child)
                            if child.size < 0:
                                stack.extend(children[child.path])
                        continue
                    actual, size, stamp, unsafe = item
                    if unsafe or actual != name or size != e.size:
                        delta.conflicts.append(e.path)
                    elif size < 0:
                        pending.append(e.path)
                    elif sha or int(stamp.timestamp()) != e.mtime // 10**9:
                        delta.uncertain.append(e)
                    else:
                        delta.matched += 1
                delta.extra += len(items)
    return delta


def plan(entries, delta):
    ancestors = set()
    for e in delta.frontier:
        parent = e.path.rpartition("/")[0]
        while parent and parent not in ancestors:
            ancestors.add(parent)
            parent = parent.rpartition("/")[0]
    return delta.missing + [e for e in entries if e.path in ancestors], ancestors


def bounded_map(pool, func, entries, workers):
    # Python 3.11 map submits the full input eagerly. Bound outstanding futures.
    batch = workers * 8
    for offset in range(0, len(entries), batch):
        yield from pool.map(func, entries[offset : offset + batch])


def publish(remote, delta, ancestors, workers):
    def move(e):
        src = remote.local_to_remote(e.path)
        dst = ntpath.join(remote.path, *e.path.split("/"))
        smbclient.rename(src, dst, **remote.kw)

    def cleanup(parent):
        smbclient.rmdir(remote.local_to_remote(parent), **remote.kw)

    with ThreadPoolExecutor(workers) as pool:
        for _ in bounded_map(pool, move, delta.frontier, workers):
            pass
        levels = defaultdict(list)
        for parent in ancestors:
            levels[parent.count("/")].append(parent)
        for level in sorted(levels, reverse=True):
            list(bounded_map(pool, cleanup, levels[level], workers))
    smbclient.rmdir(remote.stage, **remote.kw)


async def sync(opts, quiet):
    start = time.monotonic()
    root = Path(opts["source"]).resolve(strict=True)
    sha = opts["sha256"]
    jobs = opts["jobs"]

    def status(message):
        if not quiet:
            print(message, file=sys.stderr, flush=True)

    status("Scanning local files and comparing SMB directories…")
    async with smb.SMB(opts["dest"]) as remote:
        if remote.depth < 2:
            raise ValueError("Choose an existing directory beneath the SMB share")
        await asyncio.to_thread(smb.plain_dir, remote.path, remote.kw)
        slots = await asyncio.to_thread(remote.negotiate, remote.session, 128)
        workers = min(jobs or 48, slots, 48)
        emit(phase="扫描本地目录")
        entries, skipped = await asyncio.to_thread(scan, root, sha)
        smb.validate(entries)
        emit(phase="比对远端目录")
        delta = await asyncio.to_thread(compare, remote, entries, workers, sha)
        emit(phase="核对文件内容", matched=delta.matched)
        await asyncio.to_thread(resolve, remote, root, delta, workers)
        report = {
            "matched": delta.matched,
            "conflicts": sorted(delta.conflicts),
            "skipped": skipped,
            "extra_entries": delta.extra,
            "directories_read": delta.listings,
            "missing_files": sum(e.size >= 0 for e in delta.missing),
            "missing_dirs": sum(e.size < 0 for e in delta.missing),
            "missing_bytes": sum(max(0, e.size) for e in delta.missing),
            "compare_seconds": time.monotonic() - start,
            "uploaded": 0,
            "dry_run": opts["dry_run"],
        }
        status(
            f"Matched {delta.matched}, missing {report['missing_files']} files, conflicts {len(delta.conflicts)} in {report['compare_seconds']:.2f}s"
        )
        emit(
            matched=delta.matched,
            total_files=report["missing_files"],
            total=report["missing_bytes"],
        )
        if opts["dry_run"] or not delta.missing:
            return report
        staged, ancestors = plan(entries, delta)
        remote.stage = ntpath.join(
            ntpath.dirname(remote.path), ".flasher-sync-" + uuid.uuid4().hex
        )
        await asyncio.to_thread(smbclient.mkdir, remote.stage, **remote.kw)
        monitor = Monitor(dict(opts, strategy="SMB sync"), staged, set(), {}, quiet)
        try:
            with monitor.live or nullcontext():
                stats = await schedule(
                    remote,
                    root,
                    staged,
                    remote.methods,
                    {},
                    jobs,
                    None,
                    monitor,
                    sha=sha,
                )
            monitor.refresh(0)
            if (entries, skipped) != await asyncio.to_thread(scan, root, sha):
                raise RuntimeError("Source changed during sync")
            status(f"Publishing {len(delta.frontier)} verified files and subtrees…")
            emit(phase="发布文件", workers=0)
            await asyncio.to_thread(publish, remote, delta, ancestors, workers)
        except Exception as exc:
            raise RuntimeError(
                f"Sync interrupted, inspect staging directory {ntpath.basename(remote.stage)}: {exc}"
            ) from exc
        report.update(uploaded=monitor.n, seconds=time.monotonic() - start, **stats)
        return report


def resolve(remote, root, delta, workers):
    def matches(e):
        if not e.digest:
            with (root / e.path).open("rb") as f:
                e = replace(e, digest=hashlib.file_digest(f, "sha256").hexdigest())
        try:
            remote.check_hash(
                ntpath.join(remote.path, *e.path.split("/")), e, remote.kw
            )
        except smb.HashMismatch:
            return False
        return True

    with ThreadPoolExecutor(workers) as pool:
        for e, same in zip(
            delta.uncertain, bounded_map(pool, matches, delta.uncertain, workers)
        ):
            if same:
                delta.matched += 1
            else:
                delta.conflicts.append(e.path)
