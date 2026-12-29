"""Generate deterministic non-sparse benchmark fixtures."""

import argparse
import random
from pathlib import Path

SETS = {
    "tiny": [(100000, 4096)],
    "small": [(50000, 65536)],
    "medium": [(1000, 2**20)],
    "large": [(5, 2**30)],
    "mixed": [(100000, 1024), (500, 65536), (100, 2**20), (1, 2**30)],
}


def generate(root, name):
    root.mkdir(parents=True, exist_ok=False)
    rng = random.Random(42)
    for count, size in SETS[name]:
        for i in range(count):
            folder = root / str(size) / str(i // 1000)
            folder.mkdir(parents=True, exist_ok=True)
            with (folder / str(i)).open("xb") as f:
                left = size
                while left:
                    n = min(left, 2**20)
                    f.write(rng.randbytes(n))
                    left -= n


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("dataset", choices=SETS)
    p.add_argument("path", type=Path)
    args = p.parse_args()
    generate(args.path, args.dataset)
