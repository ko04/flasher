from .scanner import M


class Model:
    def __init__(self, network, method):
        self.h = network.get("latency_ms", 20) / 1000
        self.b = network.get("bytes_per_second") or 100 * M
        self.c = 0.00015 if method == "tar" else 0.00045
        self.samples = 0

    def cost(self, size, count):
        return self.h + size / self.b + count * self.c

    def observe(self, size, count, elapsed):
        self.samples += 1
        if size > count * 65536:
            self.b = 0.75 * self.b + 0.25 * size / max(
                elapsed - self.h - count * self.c, elapsed * 0.5
            )
        else:
            self.c = (
                0.75 * self.c + 0.25 * max(0, elapsed - self.h - size / self.b) / count
            )


class Control:
    def __init__(self, limit, ceiling=0):
        self.limit = limit
        self.ceiling = ceiling
        self.jobs = self.best = 1
        self.peak = self.avg = self.drops = self.flat = 0

    def fail(self):
        self.jobs = max(1, self.jobs // 2)
        self.best = self.jobs
        self.avg = self.peak = self.drops = self.flat = 0

    def sample(self, rate):
        prev = self.avg
        self.avg = 0.5 * (prev + rate) if prev else rate
        if self.avg > self.peak:
            self.peak, self.best = self.avg, self.jobs
        self.drops = self.drops + 1 if self.avg < prev * 0.9 else 0
        self.flat = self.flat + 1 if self.avg <= prev * 1.05 else 0
        if self.drops >= 2:
            self.fail()
        elif self.flat >= 2:
            self.jobs = self.best
            self.flat = 0
        elif (
            not self.ceiling or self.avg < 0.92 * self.ceiling
        ) and self.avg > prev * 1.05:
            self.jobs = min(self.limit, self.jobs + 1)


class SMBControl:
    """Rapidly grow the file window, then probe around the fastest observed size."""

    def __init__(self, limit, fixed=False):
        if limit < 1 or (fixed and limit > 512):
            raise ValueError("Invalid SMB concurrency")
        self.limit = limit
        self.fixed = fixed
        self.jobs = limit if fixed else min(32, limit)
        self.best = self.jobs
        self.peak = 0
        self.cooldown = self.stalls = 0
        self.history = [self.jobs]

    def change(self, jobs):
        self.jobs = max(1, min(self.limit, jobs))
        if self.jobs != self.history[-1]:
            self.history.append(self.jobs)

    def fail(self):
        if not self.fixed:
            self.change(self.jobs // 2)
            self.peak = self.stalls = 0
            self.best = self.jobs
            self.cooldown = 2

    def sample(self, rate):
        if self.fixed:
            return
        old = self.peak
        if rate > old:
            self.best = self.jobs
            self.peak = rate
        if self.cooldown:
            self.cooldown -= 1
            return
        if not old or rate >= old * 1.08:
            self.stalls = 0
            self.change(
                self.jobs * 2
                if not old or rate >= old * 1.25
                else self.jobs + self.jobs // 2
            )
        else:
            # Require two full observations before treating startup jitter as a loss.
            self.stalls += 1
            if self.stalls >= 2:
                if self.best < self.jobs:
                    self.change(self.best)
                elif rate < old * 0.85:
                    self.change(self.jobs // 2)
                else:
                    self.change(self.jobs + max(1, self.jobs // 4))
                self.stalls = 0
                self.cooldown = 2
                self.peak = 0
