import fcntl
import json
import os
import re
import sqlite3
from dataclasses import astuple
from pathlib import Path

from .scanner import Entry


class Store:
    def __init__(self, task, new=False):
        if not re.fullmatch("[a-f0-9]{32}", task):
            raise ValueError("Invalid task ID")
        home = Path(os.getenv("FLASHER_HOME", Path.home() / ".flasher"))
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = home / (task + ".sqlite")
        if new:
            path.touch(mode=0o600, exist_ok=False)
        if not path.is_file():
            raise ValueError("Unknown task")
        self.lock = path.with_suffix(".lock").open("a")
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.db = sqlite3.connect(path)

    def save(self, opts, entries):
        with self.db:
            self.db.execute("create table config(data text)")
            self.db.execute("insert into config values(?)", (json.dumps(opts),))
            self.db.execute(
                "create table files(path text primary key,size integer,mtime integer,inode integer,digest text,batch integer)"
            )
            self.db.executemany(
                "insert into files values(?,?,?,?,?,NULL)", map(astuple, entries)
            )

    def load(self):
        opts = json.loads(self.db.execute("select data from config").fetchone()[0])
        entries = [
            Entry(*r)
            for r in self.db.execute(
                "select path,size,mtime,inode,digest from files order by path"
            )
        ]
        return opts, entries

    def done(self):
        return {
            r[0]
            for r in self.db.execute("select path from files where batch is not null")
        }

    def mark(self, entries):
        with self.db:
            self.db.executemany(
                "update files set batch=? where path=?",
                ((self.seq, e.path) for e in entries),
            )
        self.seq += 1

    def start(self):
        self.seq = self.db.execute(
            "select coalesce(max(batch),0)+1 from files"
        ).fetchone()[0]

    def close(self):
        self.db.close()
        self.lock.close()
