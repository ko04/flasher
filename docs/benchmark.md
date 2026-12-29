# Benchmark guide / 基准测试

Run against an existing, dedicated, writable remote parent. **Every run keeps its own output.** Three repetitions of four strategies require approximately 12 times the source size on the remote server, plus filesystem overhead. SHA-256 reads all files again and can dominate elapsed time.

默认四种策略各执行三次，保留全部结果。请提前准备至少 12 倍源数据容量及足够的 inode。每次使用新的目标目录，不会自动删除测试数据。先在小目录上验证。

```sh
python benchmarks/generate.py mixed ./fixture
flasher benchmark ./fixture nas:/volume1/bench --runs 3 --jobs 4 --sha256 --json > results.json
```

| Dataset | Files |
| --- | --- |
| tiny | 100,000 × 4 KiB |
| small | 50,000 × 64 KiB |
| medium | 1,000 × 1 MiB |
| large | 5 × 1 GiB |
| mixed | 100,000 × 1 KiB, 500 × 64 KiB, 100 × 1 MiB, 1 × 1 GiB |

The generator uses a fixed random seed. Compare single-rsync, fixed-rsync, single-tar and adaptive on the same source, network and NAS. All modes use the same scan and verification policy. Each strategy runs in a fresh process. Median seconds includes scanning, connection, optional probe, transfer, verification and publication. Transfer_seconds isolates batch execution. CPU seconds covers the local process and waited-for children. Peak RSS is the largest individual local process high-water mark, excluding remote resources and detached SSH masters. Cache state and concurrent traffic can affect results.

Acceptance targets for a future stable release are 2× single rsync on tiny files, 85% of probed throughput for large files and mixed elapsed time within 110% of the fastest fixed strategy. Confirm all hashes before interpreting speed. These are targets, not measured guarantees.


## SMB

```sh
flasher benchmark ./fixture smb://nas/share/bench --runs 3 --jobs 4 --sha256 --json
```

SMB compares one worker, fixed concurrency and adaptive concurrency. Three repetitions retain nine output directories. Use a dedicated test parent with sufficient free space. SHA-256 reads each output back over SMB.

SMB 模式比较单路、固定并发与自适应并发。默认三轮共保留九份输出，需预留至少九倍源数据容量。开启 SHA-256 会额外通过网络读回全部文件。


For SMB, omit --jobs to compare a single worker, a fixed target of 512 and adaptive scheduling with no preset ceiling. With --jobs N, adaptive scheduling is capped at N and the fixed baseline uses min(N, 512). Actual concurrency is recorded in peak_workers.

SMB 基准测试省略 --jobs 时，对比单路、固定 512 路和无预设上限的自适应调度。指定 --jobs N 时，自适应上限为 N，固定组使用 N 和 512 中较小的值。请结合 peak_workers 查看实际并发。


### SMB timing / SMB 计时

Since 0.9, transfer_seconds measures elapsed time through the last completed write or directory creation, including overlapping verification work. It is zero for a fully checkpointed resume. pipeline_seconds includes the remaining checks. Use seconds for end-to-end comparisons across versions. first_file_seconds and first_check_seconds record when the first file and check were scheduled, relative to the start of the pipeline. A missing stage has a null start time.

从 0.9 开始，transfer_seconds 计算至最后一次写入或建目录完成，期间可能已在并行校验。完全跳过写入的恢复任务为零。pipeline_seconds 包含整个流水线，跨版本比较请使用完整耗时 seconds。stages 中 dirs、file、list、hash 分别对应就绪目录、已写文件、已核对清单和已校验内容。清单数包含暂存根目录。
