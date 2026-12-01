# RoboCasa 事务化 campaign

`metaos-robocasa-campaign` 提供独立 Harness provider `executor.robocasa_local`，将原生 RoboCasa Target50 episode 接到 `campaign.transactional`。它不导入原生 Agent、模型或仿真依赖；这些继续留在原生 Harness 环境和 OS 拥有的容器中。原 LIBERO campaign 的入口不变。

## 组件与工作区

```text
campaign.transactional → executor.robocasa_local
                       → 每个 attempt 的 metaos-local Bundle
                       → Manager / Worker / RoboCasa Device + 原生 Harness / Agent
```

executor 消费一个已构建的 RoboCasa 本地模板 Bundle、显式 panel、composer 脚本和原生 Agent 配置 SHA256。任务白名单来自模板源资产的 `robots/robocasa/eval/target50.json`，拒绝 seed 0、重复 task/seed、错误 split 和超出设备 seed allowlist 的采样。兼容历史 68 条 panel 的 `cases` 格式；`baseline_success` 不进入执行任务身份，但原 panel 文件本身仍被锁定。

```text
campaign-output/
  campaign.json                 # 不可变 run_id、工作区、manifest/revision
  experiment.json               # 冻结政策、输入与实现身份的独立快照
  campaign.lock
  attempts.sqlite3              # 事务状态与事件链
  summary.json                  # 原子快照
  attempts/<attempt_id>/
    launch.json                 # preparing / spawning / launched 等启动事实
    episode.json                # run/revision/attempt/task 与派生 Bundle 身份
    local.json
    resources/                  # 独立描述及 task.json；引用共享的冻结源资产
    bundle/                     # 本 attempt 的内容锁
    launcher.log
    run/                        # composer、Manager/Worker、原生结果和媒体
    audits/score-<sha256>.json   # 原生评分及文件哈希索引
    audits/cleanup-<sha256>.json # 独立资源清理快照
    audits/error-<sha256>.json   # 首错、清理子错与诊断源哈希
```

不为每个任务复制整棵源资产；只替换 context 的任务文件引用。派生时重新构建并核对其他输入及 OS plan 与模板一致，禁止改写旧模板或原生环境。改变模型、ICL、镜像、解释器或预算时，应创建新模板和 campaign Bundle；旧 campaign 不接受身份漂移后的 `--resume`。构建辅助入口自动收集 `agent_policy` 公开投影，preflight 核对原生继承配置解析结果。模型名不证明远端权重身份，未显式配置的默认值由已锁实现字节约束。见 [冻结政策与分段报告](experiment-policy.md)。

## 准备与启动

先按 [RoboCasa 集成说明](robocasa-integration.md) 和 [运行恢复说明](robocasa-runtime-recovery.md) 准备原生资产、不可变镜像和单任务模板。OS 环境需包含当前 lifecycle budget 实现；executor 在 preflight 检查 `manage` 的 Worker/native cleanup 参数。不要升级历史实验环境来满足这一要求，应创建新环境和模板。原生 Harness 环境需非 editable 安装并能加载被冻结的原生 AgentConfig。

`CAMPAIGN_PY` 是新建的轻量环境：安装当前 `metaos-harness`、`metaos-runtime` 和 `metaos-robocasa-campaign` wheel。它与模板引用的 OS、原生 Harness 解释器可以不同。先设置 `ROBOCASA_TEMPLATE`（模板目录）、`ROBOCASA_PANEL`（显式采样文件）和新的输出路径。

原生 Harness 环境也需当前 `metaos-robocasa-harness` 的协议/诊断/deadline 兼容声明；预检会实际导入该模块核对，不能仅以 AgentConfig 能加载为依据。历史环境保留原样，另建新原生环境并安装当前 runtime/contracts/diagnostics/Harness wheel，再更新新 application 资源的 Python 路径。

```bash
"$CAMPAIGN_PY" -I -B -m metaos_harness.cli components
# 读取并校验原生 AgentConfig 的指纹，不创建 Agent、不联系模型或设备。
"$CAMPAIGN_PY" -I -B -m metaos_robocasa_campaign.cli \
  --template-bundle "$ROBOCASA_TEMPLATE" --panel "$ROBOCASA_PANEL" \
  --composer "$PWD/scripts/metaos_local.py" \
  --count 20 --infra-retries 0 --output "$ROBOCASA_CAMPAIGN"
"$CAMPAIGN_PY" -I -B -m metaos_harness.campaign_cli verify --bundle "$ROBOCASA_CAMPAIGN"

# 在当前环境提供 OPENAI_API_KEY，勿写入配置或命令参数。
"$CAMPAIGN_PY" -I -B -m metaos_harness.campaign_cli run \
  --bundle "$ROBOCASA_CAMPAIGN" --output "$ROBOCASA_OUTPUT"
# 同一 Bundle 和输出，且没有仍持锁的 launcher：
"$CAMPAIGN_PY" -I -B -m metaos_harness.campaign_cli run \
  --bundle "$ROBOCASA_CAMPAIGN" --output "$ROBOCASA_OUTPUT" --resume
```

安装后的命令分别为 `metaos-robocasa-campaign`（构建辅助入口）和 `metaos-attempt-campaign`（通用 plan/build/verify/preflight/run）。`--count` 是 panel 前 N 条或 `all`；`--timeout` 默认 14400 秒，是 composer 的运行预算，原生内部时限仍受模板/原生协议约束。`--preflight-policy` 可读取公开探针政策 JSON，将显存门槛、查询预算及 GPU 查询二进制路径冻结到 executor 配置。通用编排器另支持固定 seed 的随机选取，见 [attempt 契约](campaign-attempts.md)。

### GPU 分配模式

在构建命令附加其中一种参数。默认 `--gpu-mode fixed` 使用模板指定的 GPU。

| 参数 | 分配范围 |
| --- | --- |
| `--gpu-mode hold` | 第一条任务前自动选择符合显存门槛的 GPU。将镜像内的 RLDX-1 保持在显存中供整个 campaign 使用，后续任务和重试使用同一张卡。 |
| `--gpu-mode auto` | 每条任务和每次重试前重新扫描，按空闲显存优先选择并锁定 GPU，结束本次尝试后释放。 |

`--gpu-device 3 --gpu-device 7` 可将候选限制为 GPU 3 和 7。省略时扫描所有可见 GPU。默认要求至少 **18432 MiB** 空闲显存，可用 `--gpu-min-free-mib` 调整。无合适 GPU 时按 `--gpu-wait-s` 等待，默认 600 秒。等待超时记为可重试的基础设施错误，实际重试次数沿用 `--infra-retries`。预检报告候选，运行时锁定 UUID 并复查显存。每条尝试在 `episode.json` 记录实际 GPU UUID 和索引。

常驻模式要求模板使用镜像内的 RLDX-1。它会为每条任务启动独立仿真并建立新的 RLDX 会话，常驻服务的启动与清理记录位于 `resident-vla/`。GPU 锁在默认目录 `/tmp/metaos-gpu-<uid>` 内按 UUID 协调同一账号使用这些模式的 MetaRoboOS 作业。需要跨账号协作时，可以由管理员预先配置共享锁目录和权限，并让参与者使用同一个 `--gpu-lock-dir`。其他 CUDA 作业仍可使用卡上的剩余显存。整卡独占由服务器 GPU 调度器或设备隔离策略提供。

prepare/build/verify 不启动 episode。新版本可先运行 [统一预检](preflight.md) 的 `preflight --bundle ... --output ...`，核对模板字节、OS 生命周期接口、必需凭据、原生 Agent 政策、存储、镜像、GPU 和模型。模板须先用 [连接模块](model-connection.md) 的 `attach-robocasa` 派生：共享端点或自有 SSH 的 readiness 先于 OS 启动，声明匹配原生模型和端点。再用 [存储模块](storage-admission.md) 的 `attach` 派生，令每个 attempt 在服务/OS 启动前检查输出盘和相同 Docker daemon 数据盘，并监测运行水位。未声明这些 service 的模板会拒绝预检，不会重启共享模型服务；自有 SSH 的远端 readiness 明确 deferred，由运行期 service 核对。

preflight 失败保留结构化原因，不分配 attempt。新版本关联 run/revision/attempt 与 command/lease/container，并保留原生阶段错误；可用通用 CLI `diagnose --campaign "$ROBOCASA_OUTPUT" --output "$DIAGNOSTIC_JSON"` 在无活动锁时安全导出，见 [诊断契约](diagnostic-evidence.md)。新 OS/Harness 环境需包含 `metaos-diagnostics`；不改写历史安装环境或丢失的历史原因。

## 评分、清理与恢复

模板绑定 rollout 预测组件时，预检加载 CPU 权重并核对组件。早停票据经原生结束命令审计，清理确认后调度推进，完成的截断计入 `probe_aborted`。[组件配置](robocasa-rollout-probe.md)

评分审计独立核对 task/seed/split、原生协议、镜像和 Agent 指纹、原生 score 哈希、`states.json` 的 `extras.success`、完整 runner trace 及事件哈希、ICL case/release 证据、非空模型请求日志和媒体/benchmark artifact 哈希。有效 task_failure 也是评分，不因失败而重试。审计快照仅保留公开身份与哈希，不复制提示词、请求正文或凭据。

恢复以及启动下一条前，已生成评分快照指向的原始证据会再次核验。相同进程中按文件设备/inode/大小/mtime/ctime 缓存哈希，文件变化即重新读取；新进程重新计算哈希。复制或移动工作区不能冒用原运行身份。

清理审计另查 composer/application/Agent/Worker 的完整 PID/start_ticks/boot_id、匹配 generation 的 Worker 关闭标记、Manager shutdown、租约归零、容器 ownership journal 及当前 Docker inspect。Docker 查询有界，错误或超时不算容器不存在；不会执行 `run/start/rm`。已不存在的资源不能追溯改写历史 `cleanup_unconfirmed`，强杀也不算确认清理。

声明了 `cleanup_report` 的 service 由冻结 Bundle 决定审计集合，报告必须归属本次 service，所有 SSH 子进程必须已退出且未强杀。OS 启动前的连接失败仅在同步落盘的明确非启动记录、资源记录和工作区一致时免除 OS shutdown 要求；未知启动区间仍阻断。连接 service 的终止错误纳入首错审计，暂态探测不写执行失败，其他 Agent 错误保留原分类。

启动前先持久化 spawning；Popen 后保存身份、回调 running 并让 launcher 继承 ledger 锁。未知启动区间只能观察，不能重放。没有调用 launcher 的准备阶段可保留无资源证明；清理未确认时阻止下一条。取消时先给 composer 完整清理预算，超出后保留 supervisor escalation 证据，不宣称成功。

完整停止、评分与重试规则由通用编排器负责：仅已分类且确认清理的 infra 错误允许在冻结预算内重试；Agent/实现/审计错误不自动重试，也不重新挑选最佳分数。

## 验证范围

本阶段验证包括已安装 wheel 的组件发现、业务图 plan/build/verify、RoboCasa 评分/清理及故障注入、真实 launcher 与事务编排器组合；另使用真实 RoboCasa 资源模板验证派生 Bundle、内容锁及缺少凭据时零 attempt 启动。历史同批 68 条原生产物只读审计全部通过，仍为 29 成功、39 任务失败，保留历史混合政策和清理限制。

**本阶段没有新运行 GPU 仿真或远程模型测评。** CPU 原生产物 fixture 不代表真实 benchmark 成绩，历史审计也不是重新复现实验。验收索引见 [RoboCasa campaign 记录](../evidence/infra-robocasa-campaign-latest.json)；后续首错、连接、控制通信、存储及政策冻结的独立验收见 [进度表](infra-improvement-progress.md)，更广预检继续推进。
