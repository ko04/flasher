# Flasher 使用说明

从 macOS 向可信的 SMB 共享或 SSH 服务器首次上传整个目录。小文件通过 tar 流式解包，大文件优先使用 rsync。两端至少需要一种共同可用的传输工具。当前版本为 0.11 预览版，已在真实 NAS 上测试小文件传输。

## 网页控制台

安装后运行 `flasher web`，浏览器会自动打开中文控制台。默认只监听本机 127.0.0.1 的 8765 端口。加 `--port 0` 自动选择空闲端口，加 `--no-open` 只打印访问链接。请保管好带访问令牌的完整链接，不要对外转发端口。保持终端运行，按 Ctrl+C 关闭服务。

在 macOS 可点文件夹图标选择本地目录，也可直接输入路径。上传需要新目标，增量补传需要已有的 SMB 目录。上传预览只扫描本地，增量预览会读取 NAS。测速会在 SMB 目录临时写入测试文件。恢复功能使用上传任务 ID。每次 SMB 任务单独输入凭据，SSH 使用系统配置。

控制台每约 750 毫秒刷新一次。速率按已完成文件或批次计算，单个大文件传输时曲线可能暂时为零或出现峰值。一个服务同时运行一个任务，关闭网页不会停止任务。最近 20 条结果保留到服务关闭，取消时可能需要等当前读写结束。文件发布阶段不可取消。

## 通过 SMB 直连 NAS

在项目目录安装 Python 3.11+ 环境和依赖。无需挂载共享，无需打开 NAS 的 SSH 服务。

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
flasher upload ./photos "smb://nas/share/photos" --dry-run
flasher probe "smb://nas/share"
flasher upload ./photos "smb://nas/share/photos" --sha256
flasher resume 任务ID
```

将 nas 换成 NAS 主机名或 IPv4 地址，share 换成共享名。默认端口 445，支持 smb://nas:1445/share/photos。目标父目录应已存在，最后一级 photos 必须是新目录。使用可信网络和支持签名的 SMB2/3 服务器，签名不保证传输加密。

- 运行时在终端输入 SMB 用户名和密码。请勿将密码写入 URL。非交互环境可通过密钥管理器注入 FLASHER_SMB_USER 和 FLASHER_SMB_PASSWORD。任务数据库不记录密码，恢复时需使用相同账号。
- probe 在指定目录创建随机临时文件，写入最多 32 MiB 后删除，测得的速度包含缓存和存储影响。请确保账号可列目录、创建、写入、设置修改时间、重命名和删除临时文件。
- 建目录、写文件、列目录和 SHA-256 回读共享并发额度。父目录建好即放行子项，文件关闭后即可回读，直接子项全部就绪后再核对目录清单。所有检查通过后才会发布。默认不设固定并发上限，从最多 32 路起步，按实测收益扩容，连续停滞或降速时调整，出错时回退。按需增加签名连接并预留 SMB 请求额度。64 KiB 以内的小文件合并创建、写入、设置时间和关闭操作。终端分别显示目录、文件、目录清单和回读校验进度。
- 不传 --jobs 即可自动调节。--jobs 1024 可指定自适应上限，--fixed-jobs 512 可固定并发（1 到 512），两者不能同时使用。实际并发取决于文件数和设备资源。固定高并发可能影响 NAS 上其他业务。--json 中 job_history 表示目标变化，peak_in_flight 表示已派发任务峰值，peak_workers 表示所有阶段合计的实际执行峰值。stage_peaks 是每个阶段各自的在途任务峰值，不应相加。
- SMB 不执行远端解包。默认校验目录、文件名和大小，--sha256 会通过网络读回文件内容。
- 使用 --dry-run 提前检查不兼容字符、尾随空格或句点、大小写及 Unicode 归一化冲突。含 # 或 % 的地址分别用 %23 和 %25 表示。
- 中断后保留已完成批次和暂存目录。未完成批次会重新传输。上传及恢复期间请勿修改源目录和暂存区。

## 通过 SSH 上传

使用 Python 3.11 或更新版本。使用 SSH 时，先通过系统 SSH 核对服务器主机密钥并配置密钥登录。示例中的 nas 是 SSH 别名，替换为实际主机。远端需提供兼容 POSIX 的 shell、find、mkdir、支持 -n 的 mv、grep 和 wc。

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

## 向已有 SMB 目录增量补传

```sh
flasher sync ./photos smb://nas/share/photos --dry-run
flasher sync ./photos smb://nas/share/photos
flasher sync ./photos smb://nas/share/photos --sha256 --json
```

目标必须是共享下已存在的目录。sync 的预览会连接 NAS，只读比对。程序并行列目录，批量取得大小和修改时间。整棵子目录缺失时直接加入上传清单。默认按相对路径、大小和秒级修改时间跳过已有文件。大小相同但时间不同时自动比较 SHA-256。若担心同一秒内的等长修改，可用 --sha256 全量比较并回读校验新文件。

仅补传缺失文件和空目录。已有的短文件、内容不同的同名文件、名称或类型冲突均保留原件并列入 conflicts。命令成功后也应查看冲突清单。冲突目录下的内容不再处理。extra_entries 只统计已扫描目录中远端独有的直接子项。可用 --jobs 限制并发。

运行时请保持两端目录稳定。程序先写入同级暂存区，核对后按缺失文件或整棵子目录逐项移入，禁止覆盖。中断后可能留有 .flasher-sync-* 暂存目录。重新运行 sync 会跳过已发布内容，未发布的部分可能重传。resume 任务编号仅用于 upload。
