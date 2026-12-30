import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

M = 1024**2


@dataclass(frozen=True, slots=True)
class Entry:
    path: str
    size: int
    mtime: int
    inode: int
    digest: str = ""

    @property
    def kind(self):
        if self.size < 0:
            return "dir"
        if self.size <= 65536:
            return "tiny"
        if self.size <= M:
            return "small"
        if self.size <= 64 * M:
            return "medium"
        return "large"


def scan(root: Path, sha=False):
    entries = []
    skipped = []
    if not root.is_dir():
        raise ValueError("Source must be a directory")
    stack = [(root, "")]
    while stack:
        folder, prefix = stack.pop()
        with os.scandir(folder) as it:
            for obj in it:
                name = prefix + obj.name
                st = obj.stat(follow_symlinks=False)
                digest = ""
                if stat.S_ISDIR(st.st_mode):
                    stack.append((obj.path, name + "/"))
                    size = -1
                elif stat.S_ISREG(st.st_mode):
                    size = st.st_size
                    if sha:
                        with open(obj.path, "rb") as f:
                            digest = hashlib.file_digest(f, "sha256").hexdigest()
                else:
                    skipped.append(name)
                    continue
                entries.append(Entry(name, size, st.st_mtime_ns, st.st_ino, digest))
    return sorted(entries, key=lambda e: e.path), sorted(skipped)
