import sys
import time
from collections import Counter
from contextvars import ContextVar

from rich.console import Console
from rich.live import Live
from rich.text import Text

listener = ContextVar("listener", default=None)


def emit(**data):
    if callback := listener.get():
        callback(data)


class Monitor:
    def __init__(self, opts, entries, done, net, quiet):
        self.opts = opts
        self.stages = Counter()
        self.dirs = sum(e.size < 0 for e in entries)
        self.total = sum(max(e.size, 0) for e in entries)
        self.count = sum(e.size >= 0 for e in entries)
        self.base = sum(max(e.size, 0) for e in entries if e.path in done)
        self.previous = sum(e.size >= 0 and e.path in done for e in entries)
        self.n = self.size = 0
        self.batches = Counter()
        self.kinds = Counter()
        self.start = time.monotonic()
        self.cap = net.get("bytes_per_second", 0)
        self.live = (
            Live(console=Console(stderr=True), auto_refresh=False)
            if not quiet and sys.stderr.isatty()
            else None
        )

    def record(self, group, size, method):
        self.size += size
        self.n += sum(e.size >= 0 for e in group)
        self.kinds.update(e.kind for e in group)
        self.batches[method] += 1

    def refresh(self, jobs):
        if listener.get():
            emit(
                phase="传输中" if self.previous + self.n < self.count else "校验中",
                workers=jobs,
                files=self.previous + self.n,
                total_files=self.count,
                used=self.size + self.base,
                total=self.total,
                sent=self.size,
                written=self.n,
                capacity=self.cap,
                stages=dict(self.stages),
            )
        if not self.live:
            return
        elapsed = max(0.001, time.monotonic() - self.start)
        rate = self.size / elapsed
        progress = (self.previous + self.n) / max(1, self.count)
        used = self.size + self.base
        pct = f"{rate / self.cap:.1%}" if self.cap else "—"
        eta = f"{(self.total - used) / rate:.0f}s" if rate else "—"
        detail = str(dict(self.kinds))
        if self.opts["dest"].startswith("smb://"):
            detail = f"Directories {self.stages['dirs']}/{self.dirs}   Listings {self.stages['list']}/{self.dirs + 1}"
            if self.opts["sha256"]:
                detail += f"   SHA-256 {self.stages['hash']}/{self.count}"
            if self.n + self.previous == self.count:
                eta = "—"
        self.live.update(
            Text(
                f"Flasher  {self.opts['source']} → {self.opts['dest']}\n{self.opts['strategy']}   workers {jobs}/{self.opts['jobs'] or 'auto'}   network {self.cap / 1e6:.1f} MB/s\n{'━' * int(progress * 30)}{'·' * (30 - int(progress * 30))} {progress:.1%} files {self.previous + self.n}/{self.count}\n{used / 1e6:.1f}/{self.total / 1e6:.1f} MB   {rate / 1e6:.1f} MB/s   {self.n / elapsed:.0f} files/s   {pct}   ETA {eta}\n{detail}"
            ),
            refresh=True,
        )
