# Flasher

[中文说明](docs/README.zh-CN.md) · [Benchmark guide](docs/benchmark.md) · MIT

Upload a **new directory** from macOS to a trusted SMB share or SSH server. Flasher streams small files through tar, schedules larger files with rsync and adjusts concurrency using completed batches. No dedicated server daemon is required. This is a 0.11 preview. Performance varies by workload and server.

## Local dashboard

After installation run `flasher web` to open a Chinese-language dashboard in your browser. Use `--no-open` to print the private link only or `--port 0` to select a free port. The default listener is 127.0.0.1 on port 8765. Keep the terminal running. Ctrl+C stops the service. Do not share the link or expose the port through a proxy.

Select a local folder on macOS or enter its path. Choose upload, SMB gap filling, a probe or resume by upload ID. A preview of an upload runs offline. A sync preview reads the NAS. The dashboard refreshes roughly every 750 ms. Rates use completed files or batches, so long individual files can produce gaps or spikes. Closing the tab leaves the task running. Only one dashboard job runs at a time. The latest 20 results stay in memory until shutdown. Enter SMB credentials for each task. SSH uses the system configuration.

## Install from source

Use Python 3.11+. For SSH, install OpenSSH and tar or rsync on both ends. The remote account needs a POSIX-compatible shell, find, mkdir, mv with -n, grep and wc. Optional SHA-256 verification uses sha256sum or shasum. Use SSH keys or an agent, and verify the server host key with SSH first. Configure nonstandard ports and usernames in your SSH config.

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

## Direct SMB2/3

No SSH or mounted drive is required. Specify the share name after the server, with an optional port (default 445). Use only trusted servers and networks. SMB signing is required. Signing does not guarantee transport encryption.

```sh
flasher upload ./photos smb://nas/share/photos --dry-run
flasher probe smb://nas/share
flasher upload ./photos smb://nas/share/photos --sha256
flasher resume TASK_ID
```

Enter the SMB username and password at the terminal. For unattended use, inject FLASHER_SMB_USER and FLASHER_SMB_PASSWORD from a secret manager. Never include credentials in the URL. Credentials are not saved in checkpoints. Resume with the same account. The target parent must allow list, create, write, timestamp updates, rename and removal of temporary files. SHA-256 reads the remote contents back.

The SMB probe creates a random temporary file inside the specified directory, writes up to 32 MiB and removes it. It measures end-to-end write speed including storage and caching. SMB uses a shared work queue. Creating a parent releases its children, a closed file can be hashed immediately, and each directory is checked once its immediate entries exist. The final rename waits for all checks, including empty directories and the staging root. Adaptive SMB has no preset worker ceiling. It starts at up to 32 operations, samples throughput, grows on sustained gains and backs off on degradation or errors. Extra signed sessions open on demand with reserved SMB credits. File count, available descriptors and server resources still constrain concurrency. Use --jobs N for an optional positive ceiling (including values above 512), or --fixed-jobs N for fixed concurrency (1–512). Files up to 64 KiB use compound operations. Directory creation, file uploads, listings and SHA-256 reads all share the concurrency budget. JSON reports job_limit (null by default), job_history (target), peak_in_flight (scheduled) and peak_workers (simultaneously executing across stages), stage_peaks (scheduled by operation) and stages (completion counts). No remote unpacker is needed. The offline check rejects incompatible Windows path characters, trailing spaces or dots and case/Unicode collisions. Use percent encoding for literal #, ? and % in URLs where allowed by the server.

## Transfer contract

- Keep the source and remote staging area stable and private. Do not use a tree that other users can modify during a transfer. The scanner records ordinary files and directories, reports skipped links and special files, and checks for changes before publication. This is a consistency check, not a filesystem snapshot.
- File modification times are preserved to the precision supported by the backend. Ownership, ACLs, extended attributes, hard-link identity and directory timestamps are outside the contract. The default check compares paths, types and sizes. Use --sha256 to detect same-size content corruption at additional CPU and disk cost.
- A private sibling directory named .flasher-TASK_ID holds work until verification. Keep the target name reserved during the upload. No source deletion or merging. On interruption rerun resume with the printed ID, the same SSH configuration and the unchanged source. Completed batches are skipped, then the whole tree is verified. If staging was modified or verification fails, inspect it and start a new upload. A dropped connection during publication may mean the destination already exists.
- SQLite manifests contain local paths, destinations and optional hashes in ~/.flasher. Set FLASHER_HOME to a private directory outside the source. Manifests and abandoned staging directories are retained for manual inspection. Remove only confirmed obsolete tasks.
- The scheduler estimates launch time + bytes/rate + files × per-file cost. It compares the next directory-ordered batches and largest file, updating estimates from completed work. At 4,000 small files it tries two disjoint pilot batches when both transports exist. SSH jobs start at one and increase up to --jobs (default 8). Feedback is batch-granular. A single long file may show no progress until it finishes.
- Automatic network probing starts at 256 MiB, with a budget of 1/32 of the payload capped at 32 MiB. Explicit probe uses up to 32 MiB. The three-second data budget excludes SSH setup and latency sampling. Reported utilization compares useful bytes to an estimate, so it may exceed 100%.

Incremental sync and a GUI are future work. See [benchmark guide](docs/benchmark.md) before running comparisons.

## Development

```sh
python -m pip install -e . ruff build
python -m unittest discover -s tests -v
ruff check src tests benchmarks
ruff format --check src tests benchmarks
python -m build
```

Linux CI also exercises a temporary Samba server on loopback. SSH tests run real tar, rsync and shell commands through a temporary local SSH stand-in. No live NAS is contacted.

## Fill gaps in an existing SMB directory

```sh
flasher sync ./photos smb://nas/share/photos --dry-run
flasher sync ./photos smb://nas/share/photos
flasher sync ./photos smb://nas/share/photos --sha256 --json
```

Unlike upload, sync requires an existing directory below the share. Its dry run connects and reads metadata without writing. Parallel directory listings provide sizes and timestamps in bulk. Missing subtrees require no further network scans. Equal names, sizes and whole-second modification times are a fast match. Same-size timestamp differences trigger SHA-256 comparison. Use --sha256 to catch same-size edits within a second and verify new data by reading it back.

Sync adds missing files and empty directories. It preserves destination-only entries and reports conflicts including shorter files, ambiguous names and changed contents. Review conflicts even on successful exit. A conflicting directory blocks its subtree. extra_entries counts unmatched entries directly visible in scanned directories. No destination-only subtree is explored. Use --jobs to limit concurrency.

Keep both trees stable. Writes go into a temporary sibling before verification and no-replace renames. Publication is atomic per missing file or subtree. Interrupted runs may leave a .flasher-sync-* sibling. Rerun sync to skip published data. Unpublished data may be sent again. Only upload uses resume task IDs.
