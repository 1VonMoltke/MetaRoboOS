# 统一预检与资源证据

`metaos-attempt-campaign preflight` 验证冻结 Bundle 后打开 campaign/executor 的检查入口，生成独立报告，不分配 attempt、不执行 episode。事务化 `run` 在恢复旧 attempt、核对已有评分之后，也调用同一预检流程；失败时保留证据且不启动新任务。`plan/build/verify` 继续只检查声明和内容锁，不进行网络或设备检查。

```bash
"$CAMPAIGN_PY" -I -B -m metaos_harness.campaign_cli preflight \
  --bundle "$CAMPAIGN_BUNDLE" --output "$NEW_CHECK_OUTPUT"
# 失败或成功后都可离线安全导出；不需要 Bundle、模型凭据或 benchmark provider。
"$CAMPAIGN_PY" -I -B -m metaos_harness.campaign_cli diagnose \
  --preflight "$NEW_CHECK_OUTPUT" --output "$NEW_SAFE_DIAGNOSTIC"
```

独立预检输出目录必须不存在；它没有 campaign 账本，不能作为 `run --resume` 的目录。成功后使用另一个新目录运行 campaign。`preflight_passed` / `preflight_failed` / `cancelled` 的退出码为 0 / 2 / 130。报告包含 revision、Harness fingerprint、结构化首错、明确延后的项目、探针清理状态及所有 provider 文件的哈希；原始异常正文和凭据不进入公共错误字段。

## RoboCasa 检查范围

新 `executor.robocasa_local` 使用以下检查，失败按阶段分别保留；只要先前探针确认退出，独立的本地资源检查仍会继续，便于一次看到多个问题。

| 阶段 | 实际检查 | 不代表 |
| --- | --- | --- |
| native | 实际 OS 环境支持生命周期清理参数；原生解释器解析 Agent 继承配置，与冻结政策一致 | Agent 已创建或模型已推理 |
| credentials | 必需凭据变量存在 | 远端已接受鉴权 |
| storage | 已绑定的存储 service 对输出盘和同一 Docker daemon 数据盘采集容量、inode、fsync 延迟，按声明水位准入 | 已预留空间或建立硬配额 |
| image | 同一 daemon 已有固定 digest 的镜像，且注册 nvidia runtime；只执行 inspect/info | 镜像已下载、容器已启动或 CUDA 在容器中可用 |
| gpu | 明确 GPU 索引/UUID、显存总量/余量和利用率；默认至少 4096 MiB 空闲 | 已占用/预留 GPU，或保证随后仍有相同余量 |
| model | 共享 API 使用鉴权 GET health/models，核对模型名；不发送推理 | 权重身份、图像/工具协议或模型质量已证明 |

预检要求模板有 [存储 service](storage-admission.md) 和 [模型连接 service](model-connection.md)，且它们确实位于 OS 的依赖链。未接入的旧模板会报告 declaration/dependency missing，不能当作所有资源已检查。先从旧模板派生新 Bundle，再构建新的 campaign，不修改历史安装环境。

native 阶段还要求实际原生 Harness 模块声明 `HARNESS_COMPATIBILITY`：`protocol=robocasa-harness-vla-v1`、`diagnostics=metaos.error/v1`、`deadline=case_deadline_v1`。只会加载 Agent 配置的旧 Harness 仍可能缺少首错与 deadline 集成，不能因此判为兼容；此时报告 `native_harness_compatibility_missing`。在独立新环境安装当前 Harness/runtime/contracts/diagnostics wheel，更新新模板的 application Python 后重建。包名/版本号相同不代表实现字节相同；兼容声明也不代替冻结包身份或真实 GPU 验收。

自有 SSH 模式只核对本地 key 路径/权限和转发端口可用，不启动 SSH、不接管已有监听。报告将 `model.remote_readiness` 标为 deferred；实际 SSH 主机认证、远端 health/models 必须由运行期连接 service 在 OS 启动前完成。deferred 不等同于已连通。

executor 配置的可选 `preflight` 对象支持 `query_timeout_s`（默认 5 秒，0.1–120）、`min_gpu_free_mib`（默认 4096，1–1048576）与 `nvidia_smi`（默认 `/usr/bin/nvidia-smi` 的绝对路径）。解析后的默认政策及可用 GPU 查询二进制哈希进入输入身份。修改这些设置需新 revision；GPU 余量门槛应依据实际模型需求设置，不能仅为绕过拒绝而降低。

构建辅助 CLI 的 `--preflight-policy "$POLICY_JSON"` 将该对象嵌入新配置；构建阶段不执行探测。原生配置解析另有 120 秒预算；进入探针前的 Bundle 字节/环境核验沿用已有 composer 的冷扫描预算，不与单次只读查询预算混淆。

## 所有权、清理与恢复

只读查询记录 spawning 边界、PID/start_ticks/boot_id、阶段、耗时与退出证据；不保存 argv、环境值或原始输出。输出读取上限为 64 KiB，有单次预算；超时后先终止已核对身份的自有进程，必要的强杀继续记清理未确认。仅在自有 session leader 仍可核对时观察其子进程；退出后才出现的未知成员不被当作可接管资源。固定查询工具不应自行脱离 session；这种行为不能作为普通成功路径处理。

探针继承独立预检锁或 campaign ledger 锁。父进程意外退出时，只要探针仍持锁，新的预检证据导出或调度恢复都会拒绝；缺少终态报告也不当作成功。存储采样继续使用已有守卫的独立子进程及清理证据。

campaign 对每次预检的成功/失败、报告哈希及清理状态建立事务哈希链。resume、manifest/report 和 diagnose 都核对保留文件；证据变化会拒绝继续。预检清理未确认时，原 campaign 停为 blocked，不自动启动新探针或 episode，也不靠修改旧报告解除。应先核对已记录资源身份、保留历史限制，再依据新的资源安排创建新运行。

探测是当时的观察，运行期仍需保留连接/存储守卫。底层不可中断 I/O、操作系统长时间不调度或未知程序脱离进程归属时，不能承诺硬实时退出。

## 产物与安全导出

```text
check-output/
  preflight.lock
  preflight/<check-id>/
    preflight.json              # 公共 envelope、状态与所有 provider 文件哈希
    provider/resources.json     # RoboCasa 各阶段结果与本地资源指标
    provider/queries.json       # 自有只读查询的进程/退出证据
    provider/storage-*/         # 存储 sample、首错与 cleanup
```

campaign 运行将同样的 `preflight/` 树保存在 campaign 输出下，并在 `summary.json.preflight_checks` 暴露报告哈希与清理状态；`preflight_errors` 继续仅列出历史失败。

原始报告可能包含本机路径或 provider 的私有内容，保留在权限受限的本地目录。`diagnose --preflight` 取得既有锁、验证 envelope 和全部文件哈希，只导出 revision、阶段状态、结构化错误、deferred 与证据哈希，不复制路径、配置、原始日志、模型请求或凭据；资源状态标明为历史观察，不执行新的探测或清理。campaign 的安全导出仍使用 `diagnose --campaign`。

通用 executor 可返回 `PreflightEvidence(path, deferred=(), cleanup_confirmed=True)`；失败用 `PreflightFailure(diagnostic, evidence)` 保留首错。证据必须在传入的新 provider 目录内，子进程使用 `inherited_lock()` 继承当前锁，并在返回或取消前完成自己资源的有界清理。兼容只做无资源检查、返回 None 的旧 executor，但不据此宣称通用层已推断其全部运行条件。
