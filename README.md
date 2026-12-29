# Flasher

[中文说明](docs/README.zh-CN.md) · [Benchmark guide](docs/benchmark.md) · MIT

Upload a **new directory** from macOS to a trusted SSH server. Flasher streams small files through tar, schedules larger files with rsync and adjusts concurrency using completed batches. No dedicated server daemon is required. This is a 0.5 preview. NAS performance targets remain unverified.

## Install from source

Use Python 3.11+, OpenSSH and tar or rsync on both ends. The remote account needs a POSIX-compatible shell, find, mkdir, mv with -n, grep and wc. Optional SHA-256 verification uses sha256sum or shasum. Use SSH keys or an agent, and verify the server host key with SSH first. Configure nonstandard ports and usernames in your SSH config.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
flasher upload ./photos nas:/volume1/backup/photos --dry-run
flasher probe nas:/volume1/backup
flasher upload ./photos nas:/volume1/backup/photos --jobs 8 --sha256
flasher resume TASK_ID
```

The parent must exist and be writable. Use a fresh destination even if an existing directory is empty. The source directory's **contents** become the destination. Use --strategy auto, tar or rsync and --json for machine-readable results. Dry runs are offline estimates assuming both tools exist. Probe measures the SSH channel to /dev/null, without testing disk speed or directory permissions.

## Transfer contract

- Keep the source and remote staging area stable and private. Do not use a tree that other users can modify during a transfer. The scanner records ordinary files and directories, reports skipped links and special files, and checks for changes before publication. This is a consistency check, not a filesystem snapshot.
- File modification times are preserved to the precision supported by the backend. Ownership, ACLs, extended attributes, hard-link identity and directory timestamps are outside the contract. The default check compares paths, types and sizes. Use --sha256 to detect same-size content corruption at additional CPU and disk cost.
- A private sibling directory named .flasher-TASK_ID holds work until verification. Keep the target name reserved during the upload. No source deletion or merging. On interruption rerun resume with the printed ID, the same SSH configuration and the unchanged source. Completed batches are skipped, then the whole tree is verified. If staging was modified or verification fails, inspect it and start a new upload. A dropped connection during publication may mean the destination already exists.
- SQLite manifests contain local paths, destinations and optional hashes in ~/.flasher. Set FLASHER_HOME to a private directory outside the source. Manifests and abandoned staging directories are retained for manual inspection. Remove only confirmed obsolete tasks.
- The scheduler estimates launch time + bytes/rate + files × per-file cost. It compares the next directory-ordered batches and largest file, updating estimates from completed work. At 4,000 small files it tries two disjoint pilot batches when both transports exist. Jobs start at one and increase up to --jobs (default 8). Feedback is batch-granular. A single long file may show no progress until it finishes.
- Automatic network probing starts at 256 MiB, with a budget of 1/32 of the payload capped at 32 MiB. Explicit probe uses up to 32 MiB. The three-second data budget excludes SSH setup and latency sampling. Reported utilization compares useful bytes to an estimate, so it may exceed 100%.

SMB, incremental sync and a GUI are future work. See [benchmark guide](docs/benchmark.md) before running comparisons.

## Development

```sh
python -m pip install -e . ruff build
python -m unittest discover -s tests -v
ruff check src tests benchmarks
ruff format --check src tests benchmarks
python -m build
```

Tests run real tar, rsync and shell commands through a temporary local SSH stand-in. No live NAS is contacted.
