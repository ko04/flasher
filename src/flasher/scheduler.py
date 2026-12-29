import asyncio
import heapq
import time
from collections import deque

from .optimizer import Control, Model
from .scanner import M
from .transports import rsync, smb, tar_ssh


class Queue:
    def __init__(self, entries, methods, network):
        self.models = {m: Model(network, m) for m in methods}
        self.small = deque(e for e in entries if 0 <= e.size <= M)
        self.medium = deque(e for e in entries if M < e.size <= 64 * M)
        self.large = [(-e.size, e.path, e) for e in entries if e.size > 64 * M]
        heapq.heapify(self.large)
        self.dirs = deque(e for e in entries if e.size < 0)
        self.scale = 1
        self.heads = {}
        # Use disjoint real batches to compare methods on larger small-file sets.
        self.trials = deque(
            ["tar", "rsync"] if len(self.small) >= 4000 and len(methods) == 2 else []
        )

    def __bool__(self):
        return bool(self.small or self.medium or self.large or self.dirs or self.heads)

    def pop(self, reserve=False):
        for kind, queue in (
            ("small", self.small),
            ("medium", self.medium),
            ("dirs", self.dirs),
        ):
            if kind in self.heads or not queue:
                continue
            group = []
            size = 0
            cap = 512 if kind == "small" and self.trials else int(2000 * self.scale)
            if "smb" in self.models:
                cap = max(1, int(32 * self.scale))
            while queue and len(group) < cap:
                n = max(0, queue[0].size)
                if group and size + n > 32 * M * self.scale:
                    break
                group.append(queue.popleft())
                size += n
            self.heads[kind] = (group, size)
        if self.large and "large" not in self.heads:
            _, _, e = heapq.heappop(self.large)
            self.heads["large"] = ([e], e.size)
        if "smb" in self.models and "dirs" in self.heads:
            group, size = self.heads.pop("dirs")
            return "dirs", "smb", group, size
        choices = []
        for kind, (group, size) in self.heads.items():
            if kind == "large" and reserve and "small" in self.heads:
                continue
            if kind == "dirs" and len(self.heads) > 1:
                continue
            method = (
                "rsync"
                if kind in ("large", "medium") and "rsync" in self.models
                else "tar"
            )
            if method not in self.models:
                method = next(iter(self.models))
            if kind == "small" and self.trials:
                method = self.trials[0]
            elif (
                kind == "small" and len(self.models) > 1 and self.models["tar"].samples
            ):
                method = min(
                    self.models, key=lambda m: self.models[m].cost(size, len(group))
                )
            choices.append((self.models[method].cost(size, len(group)), kind, method))
        _, kind, method = max(choices)
        if kind == "small" and self.trials:
            self.trials.popleft()
        group, size = self.heads.pop(kind)
        return kind, method, group, size


async def schedule(
    remote,
    root,
    entries,
    methods,
    net,
    limit,
    store,
    monitor,
    fixed=False,
    resume=False,
):
    queue = Queue(entries, methods, net)
    ctrl = Control(limit, net.get("bytes_per_second"))
    if fixed:
        ctrl.jobs = limit
    active = {}
    window = time.monotonic()
    transferred = 0

    async def worker(kind, method, group, size):
        send = {"tar": tar_ssh.send, "rsync": rsync.send, "smb": smb.send}[method]
        for attempt in range(3):
            start = time.monotonic()
            try:
                await send(remote, root, group, resume or attempt)
                break
            except (RuntimeError, TimeoutError, OSError):
                if not fixed:
                    ctrl.fail()
                if attempt == 2:
                    raise
                await asyncio.sleep(2**attempt)
        elapsed = time.monotonic() - start
        queue.models[method].observe(size, len(group), elapsed)
        if kind == "small" and not fixed:
            if elapsed > 3:
                queue.scale = max(0.125, queue.scale / 2)
            elif elapsed < 0.75:
                queue.scale = min(4, queue.scale * 1.5)
        store.mark(group)
        monitor.record(group, size, method)
        return size

    try:
        while queue or active:
            while queue and len(active) < ctrl.jobs:
                if "smb" in methods and "dirs" in active.values():
                    break
                reserve = (
                    ctrl.jobs > 1
                    and list(active.values()).count("large") >= ctrl.jobs - 1
                )
                batch = queue.pop(reserve)
                active[asyncio.create_task(worker(*batch))] = batch[0]
            monitor.refresh(ctrl.jobs)
            done, _ = await asyncio.wait(
                active, timeout=0.5, return_when=asyncio.FIRST_COMPLETED
            )
            for job in done:
                transferred += job.result()
                del active[job]
            now = time.monotonic()
            if not fixed and now - window >= 2 and transferred:
                ctrl.sample(transferred / (now - window))
                window, transferred = now, 0
    finally:
        for job in active:
            job.cancel()
        await asyncio.gather(*active, return_exceptions=True)
    return {
        "best_jobs": ctrl.best,
        "models": {m: vars(v) for m, v in queue.models.items()},
    }
