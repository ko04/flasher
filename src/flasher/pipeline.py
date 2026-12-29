"""Dependency-aware SMB work queue. All mutations happen on the event loop."""

import heapq
from collections import Counter, defaultdict, deque

from .scanner import Entry


class Pipeline:
    def __init__(self, entries, done, sha):
        self.done = done
        self.sha = sha
        self.children = defaultdict(dict)
        self.left = Counter()
        self.files = []
        self.todo = {kind: deque() for kind in ("dirs", "list", "hash")}
        self.turns = deque(("dirs", "file", "hash", "file", "list"))
        self.counts = Counter()
        self.root = Entry("", -1, 0, 0)
        self.directories = {"": self.root}
        for e in entries:
            parent, _, name = e.path.rpartition("/")
            self.children[parent][name] = e
            if e.size < 0:
                self.directories[e.path] = e
        self.unlock(self.root)

    def unlock(self, directory):
        # A completed directory releases only its own immediate children.
        for child in self.children[directory.path].values():
            if child.size < 0:
                self.todo["dirs"].append(child)
            elif child.path in self.done:
                if self.sha:
                    self.todo["hash"].append(child)
                continue
            else:
                heapq.heappush(self.files, (-child.size, child.path, child))
            self.left[directory.path] += 1
        if not self.left[directory.path]:
            self.todo["list"].append(directory)

    def __bool__(self):
        return bool(self.files or any(self.todo.values()))

    def pop(self):
        for _ in range(len(self.turns)):
            kind = self.turns[0]
            self.turns.rotate(-1)
            if kind == "file":
                if self.files:
                    return kind, heapq.heappop(self.files)[2]
            elif self.todo[kind]:
                return kind, self.todo[kind].popleft()
        raise RuntimeError("Empty pipeline")

    def finish(self, kind, entry):
        self.counts[kind] += 1
        if kind not in ("dirs", "file"):
            return
        parent = entry.path.rpartition("/")[0]
        self.left[parent] -= 1
        if not self.left[parent]:
            self.todo["list"].append(self.directories[parent])
        if kind == "dirs":
            self.unlock(entry)
        elif self.sha:
            self.todo["hash"].append(entry)

    def check_complete(self):
        if self.counts["list"] != len(self.directories) or any(self.left.values()):
            raise RuntimeError("Incomplete SMB directory verification")
        if (
            self.sha
            and self.counts["hash"]
            != sum(len(v) for v in self.children.values()) - len(self.directories) + 1
        ):
            raise RuntimeError("Incomplete SMB content verification")
