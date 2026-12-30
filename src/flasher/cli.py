import argparse
import asyncio
import json
import os
import resource
import sqlite3
import statistics
import sys
import time
import uuid
from collections import Counter
from contextlib import nullcontext
from pathlib import Path

from rich.console import Console

from .checkpoint import Store
from .monitor import Monitor, emit
from .probe import probe
from .scanner import M, scan
from .scheduler import Queue, schedule
from .transports import rsync, smb, tar_ssh
from .transports.base import Remote, destination, run


def summary(entries, skipped):
    return {
        "files": sum(e.size >= 0 for e in entries),
        "bytes": sum(max(0, e.size) for e in entries),
        "distribution": dict(Counter(e.kind for e in entries)),
        "skipped": skipped,
    }


def methods_for(strategy, available):
    if strategy == "auto":
        return available
    if strategy not in available:
        raise ValueError(f"{strategy} unavailable")
    return {strategy}


async def upload(opts, quiet, task=None, mode=None):
    start = time.monotonic()
    resume = bool(task)
    task = task or uuid.uuid4().hex
    store = None
    try:
        if resume:
            store = Store(task)
            opts, saved = store.load()
        root = Path(opts["source"]).resolve(strict=True)
        opts["source"] = str(root)
        is_smb = opts["dest"].startswith("smb://")
        opts["jobs"] = opts.get("jobs") if is_smb else (opts.get("jobs") or 8)
        if opts.get("fixed_jobs"):
            if not is_smb:
                raise ValueError("--fixed-jobs requires an SMB destination")
            opts["jobs"] = opts["fixed_jobs"]
            mode = "fixed-smb"
        if is_smb:
            if mode in ("fixed-smb", "single-smb") and not 1 <= opts["jobs"] <= 512:
                raise ValueError("Fixed SMB jobs must be between 1 and 512")
            if smb.parse(opts["dest"])[3] < 2:
                raise ValueError("Specify a new directory beneath the SMB share")
            methods_for(opts["strategy"], {"smb"})
        else:
            destination(opts["dest"])
        if (
            Path(os.getenv("FLASHER_HOME", Path.home() / ".flasher"))
            .resolve()
            .is_relative_to(root)
        ):
            raise ValueError("Set FLASHER_HOME outside the source tree")
        emit(phase="扫描本地目录")
        entries, skipped = await asyncio.to_thread(scan, root, opts["sha256"])
        if is_smb:
            smb.validate(entries)
        info = summary(entries, skipped)
        if resume and entries != saved:
            raise ValueError("Source changed since checkpoint")
        if opts.get("dry_run"):
            batches = Counter()
            if is_smb:
                batches["smb"] = len(entries)
            else:
                queue = Queue(
                    entries, methods_for(opts["strategy"], {"tar", "rsync"}), {}
                )
                while queue:
                    batches[queue.pop()[1]] += 1
            return dict(
                **info,
                estimated_batches=batches,
                offline=True,
                job_limit=opts["jobs"],
                fixed=mode == "fixed-smb",
            )
        emit(phase="连接目标", total_files=info["files"], total=info["bytes"])
        async with (smb.SMB if is_smb else Remote)(opts["dest"]) as remote:
            methods = methods_for(opts["strategy"], remote.methods)
            if (
                not is_smb
                and opts["sha256"]
                and not remote.tools.intersection({"sha256sum", "shasum"})
            ):
                raise ValueError("Remote SHA-256 tool missing")
            if not resume:
                store = Store(task, True)
                store.save(opts, entries)
            emit(task=task, phase="准备暂存目录")
            await remote.prepare(task, resume)
            if not quiet:
                print("Task", task, file=sys.stderr, flush=True)
            net = {}
            if (
                info["bytes"] >= 256 * M
                and opts["strategy"] == "auto"
                and mode != "fixed-smb"
            ):
                emit(phase="探测带宽")
                budget = min(32, info["bytes"] // (32 * M))
                net = (
                    await remote.probe(budget, staged=True)
                    if is_smb
                    else await probe(remote, budget)
                )
            store.start()
            done = store.done()
            pending = [e for e in entries if e.path not in done]
            monitor = Monitor(opts, entries, done, net, quiet)
            with monitor.live or nullcontext():
                if mode in ("single-rsync", "single-tar") and pending:
                    method = opts["strategy"]
                    await (rsync if method == "rsync" else tar_ssh).send(
                        remote, root, pending
                    )
                    store.mark(pending)
                    monitor.record(pending, info["bytes"], method)
                    stats = {}
                else:
                    stats = await schedule(
                        remote,
                        root,
                        entries if is_smb else pending,
                        methods,
                        net,
                        opts["jobs"],
                        store,
                        monitor,
                        mode in ("fixed-rsync", "fixed-smb", "single-smb"),
                        resume,
                        done=done,
                        sha=opts["sha256"],
                    )
                monitor.refresh(0)
            transfer_seconds = time.monotonic() - monitor.start
            if is_smb:
                stats["pipeline_seconds"] = transfer_seconds
                transfer_seconds = stats["last_write_seconds"]
            else:
                await remote.verify(entries, opts["sha256"])
            if (entries, skipped) != await asyncio.to_thread(
                scan, root, opts["sha256"]
            ):
                raise RuntimeError(
                    "Source changed during transfer, publication aborted"
                )
            emit(phase="发布文件", workers=0)
            await remote.publish()
            seconds = time.monotonic() - start
            return dict(
                **info,
                task=task,
                dest=opts["dest"],
                seconds=seconds,
                transfer_seconds=transfer_seconds,
                bytes_per_second=monitor.size / seconds,
                files_per_second=monitor.n / seconds,
                batches=monitor.batches,
                network=net,
                resumed=len(done),
                verification="sha256" if opts["sha256"] else "size",
                **stats,
            )
    except (Exception, KeyboardInterrupt, asyncio.CancelledError) as exc:
        if store and not isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError)):
            raise RuntimeError(f"Task {task}: {exc or type(exc).__name__}") from exc
        raise
    finally:
        if store:
            store.close()


async def benchmark(opts):
    is_smb = opts["dest"].startswith("smb://")
    env = None
    if is_smb:
        smb.parse(opts["dest"])
        parent = opts["dest"].rstrip("/")
        user, password = smb.credentials()
        env = {**os.environ, "FLASHER_SMB_USER": user, "FLASHER_SMB_PASSWORD": password}
        modes = ("single-smb", "fixed-smb", "adaptive")
    else:
        host, path = destination(opts["dest"])
        parent = f"{host}:{path}"
        modes = ("single-rsync", "fixed-rsync", "single-tar", "adaptive")
    token = uuid.uuid4().hex[:10]
    results = {}
    for mode in modes:
        rows = []
        for i in range(opts["runs"]):
            target = f"{parent}/flasher-{token}-{mode}-{i}"
            args = [
                sys.executable,
                "-m",
                "flasher.cli",
                "upload",
                opts["source"],
                target,
                "--strategy",
                "auto" if mode == "adaptive" else mode.split("-")[1],
                "--json",
                "--_bench",
                mode,
            ]
            jobs = opts.get("jobs")
            if mode == "single-smb":
                jobs = 1
            elif mode == "fixed-smb":
                jobs = min(512, jobs or 512)
            if jobs is not None:
                args.extend(["--jobs", str(jobs)])
            if opts["sha256"]:
                args.append("--sha256")
            row = json.loads(await run(args, timeout=86400, env=env))
            rows.append(row)
        results[mode] = {
            "runs": rows,
            "median": {
                k: statistics.median(r[k] for r in rows)
                for k in (
                    "seconds",
                    "transfer_seconds",
                    "bytes_per_second",
                    "files_per_second",
                    "cpu_seconds",
                    "peak_rss_bytes",
                )
            },
        }
    return results


def positive(s):
    n = int(s)
    if n < 1:
        raise argparse.ArgumentTypeError("Must be positive")
    return n


async def dispatch(opts):
    quiet = opts.pop("json")
    command = opts.pop("command")
    if command == "sync":
        from .sync import sync

        return await sync(opts, quiet)
    if command == "probe":
        if opts["dest"].startswith("smb://"):
            async with smb.SMB(opts["dest"]) as remote:
                return await remote.probe()
        async with Remote(opts["dest"]) as remote:
            return await probe(remote)
    if command == "resume":
        return await upload({}, quiet, opts["task"])
    if command == "benchmark":
        if not opts["dest"].startswith("smb://"):
            opts["jobs"] = opts["jobs"] or 8
        return await benchmark(opts)
    mode = opts.pop("_bench")
    result = await upload(opts, quiet, mode=mode)
    if mode:
        stats = [
            resource.getrusage(who)
            for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)
        ]
        result.update(
            cpu_seconds=sum(r.ru_utime + r.ru_stime for r in stats),
            peak_rss_bytes=max(r.ru_maxrss for r in stats)
            * (1 if sys.platform == "darwin" else 1024),
        )
    return result


def main():
    parser = argparse.ArgumentParser(prog="flasher")
    parser.add_argument("--version", action="version", version="%(prog)s 0.11.0")
    subs = parser.add_subparsers(dest="command", required=True)
    web = subs.add_parser("web", help="Open the local Flasher dashboard")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--no-open", action="store_true")
    for name in ("upload", "sync", "probe", "resume", "benchmark"):
        p = subs.add_parser(name)
        if name in ("upload", "sync", "benchmark"):
            p.add_argument("source")
            concurrency = p.add_mutually_exclusive_group()
            if name == "upload":
                concurrency.add_argument(
                    "--fixed-jobs",
                    type=positive,
                    help="use fixed SMB file concurrency (1-512)",
                )
            concurrency.add_argument(
                "--jobs",
                type=positive,
                help="maximum concurrent files (SMB automatic unless specified, SSH default 8)",
            )
            p.add_argument("--sha256", action="store_true")
        p.add_argument(
            "task" if name == "resume" else "dest",
            help="task ID"
            if name == "resume"
            else "host:/path or smb://host/share/path",
        )
        p.add_argument("--json", action="store_true")
        if name in ("upload", "sync"):
            p.add_argument("--dry-run", action="store_true")
        if name == "upload":
            p.add_argument(
                "--strategy", choices=["auto", "tar", "rsync", "smb"], default="auto"
            )
            p.add_argument("--_bench", help=argparse.SUPPRESS)
        if name == "benchmark":
            p.add_argument("--runs", type=positive, default=3)
    args = parser.parse_args()
    try:
        if args.command == "web":
            from .web import serve

            return serve(args.port, args.no_open)
        data = asyncio.run(dispatch(vars(args).copy()))
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (
        RuntimeError,
        ValueError,
        OSError,
        sqlite3.Error,
        smb.SMBException,
        EOFError,
    ) as e:
        error = str(e) or type(e).__name__
        print(
            json.dumps({"error": error}) if getattr(args, "json", False) else error,
            file=sys.stderr,
        )
        raise SystemExit(1)
    if args.json:
        print(json.dumps(data, ensure_ascii=False))
    else:
        Console().print_json(data=data)


if __name__ == "__main__":
    main()
