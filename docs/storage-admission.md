# 存储准入、监测与本地产物归档

独立包 `metaos-storage` 使用已有 local service 机制提供 `metaos.storage/v1`。它在启动 OS 前检查输出文件系统，以及所选本地 Docker daemon 的真实 DockerRootDir；运行中继续采样。磁盘容量不足、inode 不足、慢 I/O 和超出产物限额有独立证据，不将其计为模型任务失败。

## 安装与声明

使用新环境和非 editable wheel；不升级历史实验环境。构建解释器需已有 setuptools/wheel，`DEPENDENCY_WHEELS` 为当前核验过的 runtime、contracts、diagnostics、SDK 和依赖 wheel。

```bash
python -m pip --isolated wheel --no-index --no-deps --no-build-isolation \
  --wheel-dir "$NEW_WHEELS" plugins/storage-guard
python -m venv "$STORAGE_ENV"
"$STORAGE_ENV/bin/python" -m pip --isolated install --no-index \
  --find-links "$DEPENDENCY_WHEELS" "$NEW_WHEELS/metaos_storage-0.1.0-py3-none-any.whl"
STORAGE_PY="$STORAGE_ENV/bin/python"
```

示例为 [storage.robocasa.json](../configs/storage.robocasa.json)。没有 Docker 的任务可删除 `docker` 对象。声明只含公开路径和政策，不接受凭据或远程 Docker transport。

| 字段 | 默认值与含义 |
| --- | --- |
| `min_free_bytes` / `stop_free_bytes` | 8 GiB / 1 GiB；新运行准入 / 已运行停止水位 |
| `min_free_inodes` / `stop_free_inodes` | 10000 / 1000；inode 采用同样双水位 |
| `min_free_fraction` / `stop_free_fraction` | 0 / 0；可选剩余容量比例，0 表示不增加比例门槛 |
| `max_io_latency_s` | 2 秒；唯一 4 KiB 私有临时文件的写入、fsync 与移除耗时 |
| `probe_timeout_s` | 5 秒；一次 Docker 查询和采样共享预算 |
| `poll_interval_s` | 10 秒；两次探测间隔 |
| `cleanup_timeout_s` | 2 秒；探测子进程退出预算，超出后强杀仍记未确认 |
| `max_run_bytes` | 20 GiB；本次 run 普通文件大小总和 |
| `max_log_file_bytes` | 64 MiB；单个 `.log` / `.jsonl` 文件大小门槛 |
| `max_scan_entries` | 100000；一次目录扫描的条目上限，超限不能当作完整检查 |

`docker.binary` 是明确的 Docker 可执行文件，`docker.host` 仅支持本地 Unix socket。守卫用该 daemon 的 `info` 查询 DockerRootDir，禁止受环境 Docker context/host 影响。`docker.probe_directory` 必须是开发者可写、且和 DockerRootDir 的 `st_dev` 相同的目录；示例 `/tmp` 需要按实际机器核对。不同文件系统会拒绝，不能用输出盘的 I/O 延迟代替 Docker 数据盘。数据目录不可访问时也拒绝，不猜测其父目录容量。

容量取 `statvfs.f_bavail`，inode 取 `f_favail`，反映调用用户当前可用量。文件系统没有 inode 统计时，启用了 inode 门槛就拒绝；如确实无需检查，显式将两项 inode 门槛设为 0。

```bash
# 离线验证，不探测文件系统、不联系 Docker。
"$STORAGE_PY" -I -B -m metaos_storage validate --config "$STORAGE_POLICY"
# 单次实际探测：ROOT 已存在，WORKSPACE 使用新目录；会创建并移除 4 KiB 临时文件。
"$STORAGE_PY" -I -B -m metaos_storage probe --config "$STORAGE_POLICY" \
  --root "$ROOT" --workspace "$WORKSPACE"
```

## 接入组合工作区

已有 Bundle 可离线派生：

```bash
"$STORAGE_PY" -I -B -m metaos_storage attach \
  --config "$STORAGE_POLICY" --python "$STORAGE_PY" \
  --template-bundle "$TEMPLATE_BUNDLE" \
  --composer "$PWD/scripts/metaos_local.py" --output "$NEW_ASSEMBLY"
./metaos-local verify "$NEW_ASSEMBLY/bundle"
```

新目录保存独立 resources/local.json/Bundle/assembly.json；不修改原模板、OS plan、资产或已安装环境。守卫成为每个 service、system 和 application 的依赖，检查先于 SSH/OS/应用启动。对于声明了不可变 Docker image 的 OS，辅助入口要求守卫检查同一个 daemon。使用新 Bundle 作为 [RoboCasa campaign](robocasa-campaign.md) 的模板。

也可用 `resource --config ... --python ... --output "$NEW_POOL/storage_guard"` 单独生成服务，再显式声明 `requires` 与 `bindings`。build/attach 不执行存储探测；实际 readiness 发生在运行阶段。单次运行和每个 campaign attempt 各有自己的守卫，因此上一条运行中的 warning 不会放宽下一条的准入水位。

探测在守卫拥有的独立子进程中执行，既不占 Manager/Worker 的控制锁，也不在心跳或续租线程中写探测文件。子进程超时会中止本次运行；停止错误单独保留，强杀或无法核对的子进程不会被报告为确认释放。连接与存储服务都遵守 [service cleanup 契约](model-connection.md)。

已准入后，低于 min 但仍高于 stop 的容量/inode 水位为 warning，现有动作可以继续；低于 stop、I/O 过慢、探测失败或产物限额触发均退出守卫。外层停止应用并清理本次资源，episode 重试仍由冻结的 campaign 政策决定。不会删除视频、日志或已有评分来自动腾出空间，也不重发设备动作。

`run/storage/<resource-name>/storage.json` 保存最新容量/inode/I/O、run 使用量、原因列表、采样次数和延迟最大值。`diagnostics.jsonl` 记录终止错误及清理子错；`cleanup.json` 保存所属 service、探测子进程关闭证据和累计次数。成功回收的进程仅保留最近 32 条身份，强杀标记持续保留，报告大小不会随长任务无限增长。HTTP health 在 ready/warning 时返回 200。

## 日志限量

本地 composer 对 system/application/service 的 stdout+stderr 默认保留最多 8 MiB，每个资源可显式配置 `log_limit_bytes`（1 KiB–1 GiB）。独立 reader 持续排空管道，writer 使用最多 1 MiB 队列；达到限额、队列满或磁盘写入失败时丢弃辅助日志块，避免输出挤占控制线程。`run.json.logs` 分别记录收到/写入/丢弃字节、限额、完成状态和错误类型。保留块按收到顺序写入，但可能存在丢失区间；首错、命令终态和评分不依靠这些辅助日志恢复。

RoboCasa Device 新版本为自己启动的容器选择 Docker `local` 日志驱动，默认每文件 10 MiB、2 个文件。可在新 SystemSpec 配置 `docker_log_max_size_mb`（1–64）和 `docker_log_max_files`（1–5），重新安装 Device wheel、构建新 Bundle。已有容器及历史环境不受影响。原生子进程直接写入的文件和模型 trace 不经过该驱动，由守卫的文件/run 配额观察，超过后停止运行并保留证据。

Device 的查询、启动、日志抓取与删除均显式选择声明的 Docker daemon，并排除环境中的 Docker context、host 和 TLS 配置，保证执行端与守卫检查同一数据盘。容器启动使用 `--pull=never`，已锁定镜像缺失时拒绝启动，不隐式下载。

这些是采样水位，不是文件系统硬配额或空间预留。并发写入、稀疏文件、硬链接、底层薄置备和轮询间隔会影响实际增长量；文件大小总和也不等于磁盘已分配块。已有程序持有原生日志的写文件描述符时，不会通过强制截断来伪装限额。超过内核调度或不可中断 I/O 的限制时，保留未知清理状态，不能保证硬实时终止。

## 结束后的只读归档

```bash
"$STORAGE_PY" -I -B -m metaos_storage archive --source "$CLOSED_RUN" \
  --include results --include actions.json \
  --output "$ARCHIVE_DISK/experiment.tar" --max-bytes 32212254720
```

仅选择实际存在的条目；RoboCasa 没有 actions.json 时省略该项。归档要求 run 已确认清理且记录的进程身份均已退出，输出位于源目录之外且不存在。检查目的盘容量和显式大小预算，写入私有临时 tar、核对归档成员 SHA256，最后独占发布 tar 和 `.manifest.json`。不移动或删除原文件，不改写评分与路径引用；归档本身不会自动释放源盘空间。

拒绝符号链接、越界路径、credentials/native.env/私钥等已知秘密文件。原始 trace、图像或模型请求仍可能包含敏感实验内容，因此这是本地私有产物归档，不是脱敏分享工具；向外导出诊断请用 [安全诊断 CLI](diagnostic-evidence.md)。
