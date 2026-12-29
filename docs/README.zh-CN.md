# Flasher 使用说明

从 macOS 向可信的 SSH 服务器首次上传整个目录。小文件通过 tar 流式解包，大文件优先使用 rsync。两端至少需要一种共同可用的传输工具。当前版本为 0.5 预览版，尚未验证真实 NAS 性能。

## 安装与使用

使用 Python 3.11 或更新版本。先通过系统 SSH 核对服务器主机密钥并配置密钥登录。示例中的 nas 是 SSH 别名，替换为实际主机。远端需提供兼容 POSIX 的 shell、find、mkdir、支持 -n 的 mv、grep 和 wc。

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
flasher upload ./photos nas:/volume1/backup/photos --dry-run
flasher probe nas:/volume1/backup
flasher upload ./photos nas:/volume1/backup/photos --jobs 8 --sha256
flasher resume 任务ID
```

- 目标父目录必须存在且可写，目标目录必须不存在。上传后目标直接包含源目录下的内容。传输期间请独占目标名称，保持源目录和暂存区不变。
- --dry-run 只在本机预估，假设两种工具均可用。--strategy 支持 auto、tar、rsync。--json 输出机器可读结果。进度按已完成批次统计。
- probe 测量 SSH 到远端 /dev/null 的速度，不验证磁盘或目录权限。自动模式从 256 MiB 开始测速，最多使用任务字节数的 1/32，上限 32 MiB。小任务直接用传输结果调整策略。
- 保留普通文件、空目录和文件修改时间，跳过并报告软链接和特殊文件。权限、扩展属性、所有者及目录时间不保证一致。默认检查路径、类型和大小，--sha256 还会校验内容，需要远端 sha256sum 或 shasum。
- 任务记录保存在 ~/.flasher，可用 FLASHER_HOME 指定源目录外的私有目录。远端暂存目录为目标同级的 .flasher-任务ID。中断后使用原任务 ID 恢复，已完成批次会跳过。校验通过后才改名发布。如发布时断线，请先检查目标是否已生成。
- 清单和失败任务暂存目录保留供检查。确认任务已结束且无需恢复后再手动清理。若源文件已变更或暂存区被修改，请重新创建任务。

[基准测试与资源占用](benchmark.md) · [英文说明](../README.md)
