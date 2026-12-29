import asyncio
import heapq
import resource
import time
from collections import Counter, deque

from .optimizer import Control, Model, SMBControl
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
                cap = 32 if kind == "dirs" else 1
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
    is_smb = "smb" in methods
    if is_smb:
        count = max(1, len(queue.small) + len(queue.medium) + len(queue.large))
        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        budget = count if soft == resource.RLIM_INFINITY else max(1, (soft - 32) // 2)
        ctrl = SMBControl(min(count, limit or count, budget), fixed)
        capacity = await remote.configure_workers(ctrl.limit, ctrl.jobs)
        if capacity < ctrl.jobs:
            ctrl.limit = capacity
            ctrl.change(capacity)
            ctrl.best = capacity
    else:
        ctrl = Control(limit, net.get("bytes_per_second"))
    if fixed and not is_smb:
        ctrl.jobs = ctrl.best = limit
    active = {}
    kinds = Counter()
    finished = asyncio.Queue()
    expanding = None
    window = time.monotonic()
    transferred = 0
    peak_active = completed = retries = 0
    remaining = sum(e.size >= 0 for e in entries)
    pending_marks = []
    last_flush = last_refresh = last_failure = 0

    def flush():
        if pending_marks:
            store.mark(pending_marks.copy())
            pending_marks.clear()

    async def expand(target):
        return target, await remote.grow(target)

    async def worker(kind, method, group, size):
        nonlocal retries, last_failure
        send = {"tar": tar_ssh.send, "rsync": rsync.send, "smb": smb.send}[method]
        for attempt in range(3):
            start = time.monotonic()
            try:
                await send(remote, root, group, resume or attempt)
                break
            except (RuntimeError, TimeoutError, OSError):
                retries += 1
                now = time.monotonic()
                if not fixed and (not is_smb or now - last_failure > 0.5):
                    ctrl.fail()
                    last_failure = now
                if attempt == 2:
                    raise
                await asyncio.sleep(2**attempt)
        elapsed = time.monotonic() - start
        queue.models[method].observe(size, len(group), elapsed)
        if kind == "small" and not fixed and not is_smb:
            if elapsed > 3:
                queue.scale = max(0.125, queue.scale / 2)
            elif elapsed < 0.75:
                queue.scale = min(4, queue.scale * 1.5)
        if is_smb:
            pending_marks.extend(group)
        else:
            store.mark(group)
        monitor.record(group, size, method)
        return size

    try:
        while queue or active:
            if expanding and expanding.done():
                requested, capacity = expanding.result()
                if capacity < requested:
                    ctrl.limit = capacity
                    ctrl.change(min(ctrl.jobs, capacity))
                expanding = None
                window = time.monotonic()
                transferred = completed = 0
            slots = min(ctrl.jobs, capacity) if is_smb else ctrl.jobs
            while queue and len(active) < slots:
                if is_smb and kinds["dirs"]:
                    break
                reserve = slots > 1 and kinds["large"] >= slots - 1
                batch = queue.pop(reserve)
                task = asyncio.create_task(worker(*batch))
                active[task] = batch[0]
                kinds[batch[0]] += 1
                task.add_done_callback(finished.put_nowait)
            if not kinds["dirs"]:
                peak_active = max(peak_active, len(active))
            if time.monotonic() - last_refresh >= 0.15:
                monitor.refresh(len(active))
                last_refresh = time.monotonic()
            try:
                async with asyncio.timeout(0.5):
                    job = await finished.get()
            except TimeoutError:
                continue
            while True:
                transferred += job.result()
                kind = active.pop(job)
                kinds[kind] -= 1
                if kind != "dirs":
                    remaining -= 1
                    completed += 1
                elif is_smb:
                    window = time.monotonic()
                if finished.empty():
                    break
                job = finished.get_nowait()
            now = time.monotonic()
            if is_smb:
                if len(pending_marks) >= 64 or now - last_flush >= 0.25:
                    flush()
                    last_flush = now
                # Include a per-file cost so empty and tiny files drive feedback too.
                if (
                    not fixed
                    and expanding is None
                    and queue
                    and remaining >= 2 * ctrl.jobs
                    and completed >= ctrl.jobs
                    and now - window >= 0.15
                ):
                    ctrl.sample((transferred + completed * 65536) / (now - window))
                    if ctrl.jobs > capacity:
                        expanding = asyncio.create_task(expand(ctrl.jobs))
                    window, transferred, completed = time.monotonic(), 0, 0
            elif not fixed and now - window >= 2 and transferred:
                ctrl.sample(transferred / (now - window))
                window, transferred = now, 0
    finally:
        for job in active:
            job.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        if expanding:
            await asyncio.gather(expanding, return_exceptions=True)
        flush()
    return {
        "best_jobs": ctrl.best,
        "peak_in_flight": peak_active,
        "retries": retries,
        **(
            {
                "job_limit": limit,
                "worker_capacity": min(ctrl.limit, capacity),
                "peak_workers": remote.peak_workers,
                "job_history": ctrl.history,
            }
            if is_smb
            else {}
        ),
        "models": {m: vars(v) for m, v in queue.models.items()},
    }
