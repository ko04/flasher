import os
import time

from .scanner import M


async def probe(remote, budget_mib=32):
    start = time.monotonic()
    for _ in range(3):
        await remote.cmd(":", timeout=10)
    latency = (time.monotonic() - start) / 3
    rates = []
    sent = 0
    deadline = time.monotonic() + 3
    for n in (1, 2, 4, 8, 16, 1):
        if sent >= budget_mib * M:
            break
        buf = os.urandom(min(n * M, budget_mib * M - sent))
        start = time.monotonic()
        if start >= deadline:
            break
        try:
            await remote.cmd("cat >/dev/null", data=buf, timeout=deadline - start)
        except TimeoutError:
            break
        rates.append(len(buf) / (time.monotonic() - start))
        sent += len(buf)
    return {
        "latency_ms": latency * 1000,
        "bytes_per_second": max(rates, default=0),
        "probe_bytes": sent,
        "methods": sorted(remote.methods),
    }
