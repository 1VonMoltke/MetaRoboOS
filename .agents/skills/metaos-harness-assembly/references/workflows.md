# 已实现的组装与运行工作流

所有命令从仓库根目录执行。路径/解释器由本机实际安装决定，下面使用变量的地方需先设置；不要把其他机器的绝对路径当作产品默认值。

生命周期预算见 [预算与清理确认](../../../../docs/lifecycle-budgets.md)：system 的 `worker_cleanup_timeout_s`、`native_cleanup_timeout_s` 和外层 `cleanup_timeout_s` 必须相容。预算冻结到 Bundle/manager-config；续跑不改旧预算。shutdown 请求接受不代表清理完成，核对同一 Worker 身份及 generation 的关闭证据。

## A. CPU Mock：外层工作区入门与装配验证

条件：`evidence/p1p2-latest.json` 的 artifacts 指向仍存在的已安装 OS 环境。缺失时先按 [本地装配文档](../../../../docs/local-composition.md) 安装已有发行包或手工登记资源池；`init` 不会安装环境。

```bash
mkdir -p work
ASSEMBLY_WORK=$(mktemp -d "$PWD/work/assembly-skill-XXXXXX")
./metaos-local init --resources "$ASSEMBLY_WORK/resources"
./metaos-local plan "$ASSEMBLY_WORK/resources/mock.json" --resources "$ASSEMBLY_WORK/resources"
./metaos-local build "$ASSEMBLY_WORK/resources/mock.json" \
  --resources "$ASSEMBLY_WORK/resources" --output "$ASSEMBLY_WORK/bundle"
./metaos-local verify "$ASSEMBLY_WORK/bundle"
# 执行已获授权的 CPU Mock 动作、取消和租约到期验证；无需 GPU/API。
./metaos-local run "$ASSEMBLY_WORK/bundle" --output "$ASSEMBLY_WORK/run" --timeout 180
```

检查 `run/actions.json` 的 normal/cancel/expire 和 `run/run.json` 的 `application_completed`、`cleanup_confirmed`。这验证 Manager/Worker 生命周期，不证明任何真实模型或仿真任务成功。

总超时包含进程初始化；冷缓存和繁忙磁盘会消耗启动预算。若出现 HTTP 超时，查看 system/harness/worker 日志并区分客户端请求时限与总时限。旧运行清理未确认时，先核对其拥有的进程；使用新目录复跑，保留失败记录。

Mock 的 SQLite 状态写入也受文件系统延迟影响。定位问题时可将新 run 输出放到低延迟本地盘；`/tmp` 仅适合临时验证，结果随后归档。增大外层 `--timeout` 不会增大 Client 的请求时限。遇到 `OutcomeUnknown`，先按 command_id 对账终态与停止确认，不自动重复提交。

## B. 仅组装 Harness 业务图

`HARNESS_PY` 是安装了目标 providers 的解释器，`HARNESS_SPEC` 是所选 YAML，`HARNESS_BUNDLE` 是尚不存在的输出目录。

```bash
"$HARNESS_PY" -I -B -m metaos_harness.cli components
"$HARNESS_PY" -I -B -m metaos_harness.cli plan --spec "$HARNESS_SPEC"
"$HARNESS_PY" -I -B -m metaos_harness.cli build --spec "$HARNESS_SPEC" --output "$HARNESS_BUNDLE"
"$HARNESS_PY" -I -B -m metaos_harness.cli verify --bundle "$HARNESS_BUNDLE"
```

参考 [默认业务图](../../../../configs/roborsi-libero.harness.yaml)。别名只用小写字母、数字和下划线且以字母开头；节点包含 `component/version/config/bindings`。所有节点须连到 `entrypoint`，依赖绑定必须与 descriptor.requires 一致；版本、配置、端口契约与声明语义需匹配。

自定义契约使用 `Host` 或自己的应用入口。当前 `metaos_harness.cli run` 的 Experiment schema 和结果提取是 LIBERO/RoboRSI 专用，不是任意业务图的通用 runner。

事务化 campaign 可用 `metaos_harness.campaign_cli plan/build/verify/preflight/run` 或安装后的 `metaos-attempt-campaign`；声明中将已安装的 `metaos.campaign.executor/v1` provider 绑定到 `campaign.transactional`。详见 [attempt 契约与命令](../../../../docs/campaign-attempts.md)。plan/build/verify 不打开 provider；preflight 在新目录检查前提，不创建 attempt，实际 run 使用另一个新输出目录。run 支持相同 Bundle/工作区的 `--resume`，先观察旧 attempt 再决定是否启动新任务，清理未确认时阻断下一条。RoboCasa 使用独立安装的 `executor.robocasa_local` 和 [构建流程](../../../../docs/robocasa-campaign.md)；新入口已做 CPU/真实模板/历史原生证据验证，尚未新跑 GPU 仿真。

## C. 原 RoboRSI：单任务 LIBERO

依据 [RoboRSI 接入](../../../../docs/roborsi-modular.md) 和 [prepare_roborsi.py](../../../../scripts/prepare_roborsi.py)。与 SenseNova 单 Agent 的 `prepare_libero_api.py` 分开。

先准备：

| 变量 | 含义 |
| --- | --- |
| `HARNESS_PY` / `OS_PY` | 原 RoboRSI Harness/原生依赖环境与轻量 OS 环境的 Python |
| `HARNESS_SPEC` / `EXPERIMENT_SPEC` | 业务图与单任务配置；后者含 atomic、sim_task、seed、tool_budget |
| `LIBERO_ROOT` / `BDDL_DIR` / `INIT_DIR` | LIBERO 代码与任务资产 |
| `PYROKI_PY` / `PYROKI_PORT` / `GPU_ID` | 独立运动学环境、专用端口、本次可用 GPU |
| `ROBORSI_WORK` | 新工作区根；assembly、episode-bundle 尚不存在 |

```bash
python scripts/prepare_roborsi.py \
  --harness-python "$HARNESS_PY" --os-python "$OS_PY" \
  --spec "$HARNESS_SPEC" --experiment "$EXPERIMENT_SPEC" \
  --libero-root "$LIBERO_ROOT" --bddl "$BDDL_DIR" --init "$INIT_DIR" \
  --pyroki-python "$PYROKI_PY" --pyroki-port "$PYROKI_PORT" --gpu "$GPU_ID" \
  --output "$ROBORSI_WORK/assembly" --run-root "$ROBORSI_WORK/runs"
./metaos-local build "$ROBORSI_WORK/assembly/local.json" \
  --resources "$ROBORSI_WORK/assembly/resources" --output "$ROBORSI_WORK/episode-bundle"
./metaos-local verify "$ROBORSI_WORK/episode-bundle"
# 先在当前终端提供 OPENAI_API_KEY，勿写入配置。
./metaos-local run "$ROBORSI_WORK/episode-bundle" \
  --output "$ROBORSI_WORK/runs/task00" --timeout 14400
python scripts/verify_roborsi_run.py --run "$ROBORSI_WORK/runs/task00" \
  --output "$ROBORSI_WORK/task00-audit.json"
```

prepare 读取现有感知模型与机器人 cache，不隐式下载；可以用其 `--hf-cache/--robot-cache` 参数指定。run 输出必须位于 prepare 声明的 run-root 下。

模型调整应改 `model.config.base_url` 和各角色 `config.model`。当前 OpenAI 兼容模式使用 `openai/<served-model-id>`；模型 provider 会设置 base URL，单独修改 shell 的 `OPENAI_BASE_URL` 不能覆盖锁定配置。prepare 将 Engineer 模型写入原生感知配置。先检查 `/v1/models`、图像输入与标准 function tool_calls；服务鉴权与 SSH 隧道由实际环境决定。

输出 token 限制、reasoning、transport 是否可配需读 [模型实现](../../../../plugins/roborsi-components/src/metaos_roborsi/components.py) 及安装后的原实现；不要在 Schema 中添加不支持的参数。修改运行语义后重新构建。

## D. LIBERO campaign：选定条数与续跑

依据 [campaign 文档](../../../../docs/roborsi-campaign.md)。确认 campaign 模块已安装；快捷入口 `./metaos-campaign` 指向当前仓库的独立 campaign 环境。需要换解释器时使用安装后的模块：`"$HARNESS_PY" -I -B -m metaos_roborsi_campaign.cli ...`。

1. 使用 `panel --count all --seed 0 --tool-budget 24 --output "$ROBORSI_WORK/panel.json"` 建立 120 条白名单。预算按实验目标选择，24 是现有示例，原 PRO 基线脚本使用 80。
2. 按 C 构建，但在 prepare 命令中增加 `--panel "$ROBORSI_WORK/panel.json"`；此时 panel 取代单任务配置。`HARNESS_PY` 也必须装有 campaign 包。不能将未准备 panel 的单任务 Bundle 当成全量入口。
3. 选择条数并查看清单：

```bash
./metaos-campaign build --episode-bundle "$ROBORSI_WORK/episode-bundle" \
  --count 20 --output "$ROBORSI_WORK/campaign-20"
./metaos-campaign plan --bundle "$ROBORSI_WORK/campaign-20"
./metaos-campaign run --bundle "$ROBORSI_WORK/campaign-20" \
  --output "$ROBORSI_WORK/runs/eval-20"
# 中断后，同一配置/输出且无同目录存活任务时：
./metaos-campaign run --bundle "$ROBORSI_WORK/campaign-20" \
  --output "$ROBORSI_WORK/runs/eval-20" --resume
```

`--count` 支持 1..120 或 `all`；默认 stratified 交错选取；随机抽样使用 build 的 `--selection random --selection-seed N`。协议是每任务一个固定 seed、顺序独立 episode，不是 pass@K 或多 GPU 并发。

`tool_budget` 沿用原角色循环口径，并非严格的工具函数调用总数；一条回复可能包含多个工具调用。统计中分别保留有效任务成功率和覆盖率；以 summary 的原生有效判分为准。基础设施错误不直接计为任务失败。

## E. 自定义外层资源与工作区

事务化预检按 [检查工作流](../../../../docs/preflight.md) 执行：`preflight --bundle "$CAMPAIGN_BUNDLE" --output "$NEW_CHECK_OUTPUT"`，再用 `diagnose --preflight "$NEW_CHECK_OUTPUT" --output "$NEW_SAFE_JSON"` 安全导出。先核对原生配置、存储、镜像、GPU 和模型各阶段；RoboCasa 模板需有实际先于 OS 的存储/连接 service。自有 SSH 的远端 readiness 为 deferred，由运行时 service 完成。水位通过不预留 GPU/磁盘；预检清理未确认阻止该 campaign 继续，不放宽门槛或改旧报告。

`native_harness_compatibility_missing` 表示实际原生 Harness 缺少所需协议/诊断/deadline 声明；AgentConfig 能加载并不证明新版 Harness 已安装。使用新原生环境和新 application Python 路径重建，不能升级历史环境或只改版本字符串。审计验收索引时用 [离线工具](../../../../docs/evidence-index-audit.md)，同时检查早期扁平哈希；旧 wheel 缺失或不匹配须单独保留限制。

按 [存储工作流](../../../../docs/storage-admission.md) 用 `metaos_storage attach` 派生新 Bundle，使守卫成为所有 service/system/application 的依赖。配置 Docker daemon 与 OS 一致；探测目录须与 DockerRootDir 同文件系统，不能拿输出盘代替。validate/resource/attach 离线，probe 会创建并移除唯一 4 KiB 文件。容量/inode、慢 I/O 和产物限额分别看 run/storage 的 sample/decision/first_error；强杀或未知探测进程不算确认清理。composer 的辅助日志有默认 8 MiB 上限，核对 run.json.logs 的丢失状态；不靠截断 trace/评分恢复。结束后的 archive 只读复制到新外部路径，不自动释放源盘，也不代替安全诊断导出。

模型连接可用独立安装的 `metaos_model_connection`：`validate/resource/attach-robocasa` 离线，`probe` 只检查鉴权 health/models。按 [连接工作流](../../../../docs/model-connection.md) 从原模板派生新 Bundle，不修改旧资源/环境；原生模型、端点和 credential 变量须匹配。system 外层绑定 `metaos.model-connection/v1` 后连接先于 OS 启动。只恢复本次拥有的 SSH，不接管共享端点，不重发推理或设备动作。核对 run/connections 的终止和 cleanup 报告；强杀、缺报告或未知启动区间仍阻断。

长任务阻塞时，先分别查看 `Client.health()` 的 Manager 心跳/health 状态及 timing、`Client.instances()` 的 `last_health/health_updated_at_ns` 和 Worker 续租/持久化指标。指标为进程内观察，既有权限仍按 Worker 租约与心跳期限判断；日志积压或丢失不代表动作未执行。见 [控制通信](../../../../docs/control-latency.md)。

事务化 campaign 结束或阻塞后，可用 `"$CAMPAIGN_PY" -I -B -m metaos_harness.campaign_cli diagnose --campaign "$CAMPAIGN_OUTPUT" --output "$DIAGNOSTIC_JSON"` 导出安全诊断；无需 Bundle/provider，活动锁会拒绝。资源是历史观察，导出不会续跑或清理。不要直接打包原始日志/credentials/模型请求给外部。见 [诊断证据](../../../../docs/diagnostic-evidence.md)。

新事务化运行保存 `experiment.json` 冻结政策。`manifest --campaign ... --output ...` 离线导出本地清单，`report --campaign ... --campaign ... --output ...` 按 revision 报告；它们包含公开配置和本机路径，不能代替 diagnose 的安全分享包。政策变更使用新环境/Bundle/输出目录，不原地改旧账本；重复采样保留全部 episode，不挑最好分数。见 [实验政策](../../../../docs/experiment-policy.md)。

RoboCasa 原生初始化超时、Docker 启动对账及容器删除后的日志保留，见 [运行恢复说明](../../../../docs/robocasa-runtime-recovery.md)。启用 `native_startup_timeout_s` 必须使用匹配的新镜像并重建锁；慢启动时显式设置 system 资源的 `startup_timeout_s`（例如 300 秒），使外层与 Worker 等待一致。停止未确认时不得重放动作或直接接续下一条。

已有组件之外的应用或服务，按 [本地装配文档](../../../../docs/local-composition.md) 写资源池：

- 每个 `resource.json` 的 api 为 `metaos.local-resource/v1`；kind 为 system/application/service/asset。v1 要求一个 system、一个 application，其余节点都成为 application 的依赖。
- `requires` 是端口到契约，`provides` 是契约列表，`paths` 使用 file/tree/python；directory 仅限 OS root。资源路径相对自身 resource.json，Bundle 保存本机内容引用。
- 命令使用 argv 数组和显式模板，如 `{self.paths.python}`、`{system.endpoint}`、`{run.directory}`，不执行 shell 展开。
- `env` 仅列要传入的变量名；新启动的进程不会自动获得任意父环境变量。已有远程 API 通常作为 asset 输出公开端点，本地 service 则由 runner 拥有其生命周期。

预期布局：assembly/resources 和内层 harness 属于锁定输入；episode-bundle/campaign-N 保存构建；runs 下每次实验使用新目录。日志放 Bundle 外，避免自身运行改变被锁定的资产树。

RoboCasa 可通过 `--rollout-probe-spec` 在本地应用中打开独立的 rollout 预测 Harness provider。示例选择观察模式，明确改为 `early-stop` 可触发原生结束。修改后重建 Bundle。[安装与模式](../../../../docs/robocasa-rollout-probe.md)

构建 RoboCasa campaign 时可选 `--gpu-mode hold` 在任务间维持 RLDX-1 常驻显存，或选 `--gpu-mode auto` 在各次尝试前重新选卡。两种模式都支持候选卡名单和显存门槛。选卡策略写入 campaign 锁。[GPU 分配](../../../../docs/robocasa-campaign.md#gpu-分配模式)
