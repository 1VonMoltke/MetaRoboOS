# 基础设施改进进度

依据 [RoboCasa 复盘](robocasa-infra-retrospective.md)，按 P0 → P1 → P2 推进。
本表记录交付证据，不把历史局部修复视为完整产品能力。

| 优先级 | 交付范围 | 状态 | 验收依据 |
| --- | --- | --- | --- |
| 基线 | 保存查询、续租、心跳、遥测解耦、Docker 对账及首错修复 | 已保存，Git `69b4138` | `work/robocasa-68-dockerfix-20261123/validation-summary.json`，124 项及 Docker CPU fixture |
| P0-1 | 生命周期 deadline、取消传播和清理预算 | 核心实现与回归完成 | [预算契约](lifecycle-budgets.md)、[验收索引](../evidence/infra-lifecycle-latest.json)；真实慢 Worker、启动取消、失权及容器删除回复丢失；未做 GPU 测评 |
| P0-2 | 可复用 campaign/attempt 事务状态机 | ledger、通用编排器/CLI 和 RoboCasa executor/provider 已实现；CPU 与历史产物验证通过，未新跑 GPU 仿真 | [attempt 契约](campaign-attempts.md)、[编排器验收](../evidence/infra-campaign-runner-latest.json)、[RoboCasa 验收](../evidence/infra-robocasa-campaign-latest.json)；独立评分/清理、跨重启预算、崩溃持锁、真实模板派生与 68 条原生证据只读核验 |
| P0-3 | 统一首错和资源证据 | 核心实现与 CPU/进程/Docker 验证完成；未新跑 GPU 仿真 | [诊断契约](diagnostic-evidence.md)、[验收索引](../evidence/infra-diagnostics-latest.json)；263 项回归、真实 Manager/Worker 首错与停止子错留存、离线安全导出、七个发行包的源码/wheel/安装字节核对 |
| P1-1 | 控制路径延迟与持续故障注入 | 核心实现与独立 Worker CPU 故障回归完成 | [控制通信契约](control-latency.md)、[验收索引](../evidence/infra-control-latest.json)；202 项回归及最终 6 项定向复核，日志/目录写入入口阻塞超过 TTL、周期丢回复、真实心跳/租约到期及精确到期边界 |
| P1-2 | 声明式模型连接资源 | 核心实现、真实 OpenSSH/CPU 装配和实际 RoboCasa 模板派生验证完成 | [连接契约](model-connection.md)、[验收索引](../evidence/infra-connection-latest.json)；135 项回归、50 个进程身份确认退出、启动前 gate/清理审计；未新跑 GPU 仿真 |
| P1-3 | 存储准入与指标 | 核心实现、CPU/真实 Docker/模板派生验证完成；实际测评数据盘低于水位，拒绝准入 | [存储契约](storage-admission.md)、[验收索引](../evidence/infra-storage-latest.json)；176 项回归、独立探测、双水位、限量日志和闭环产物归档；未新跑 GPU 仿真 |
| P1-4 | 冻结实验政策 | v2 清单、原生配置投影及离线分段报告已完成核心验证；未新跑 GPU 仿真 | [政策契约](experiment-policy.md)、[验收索引](../evidence/infra-policy-latest.json)；192 项回归、两个真实 CPU campaign、原生模板/配置校验、不同政策生成新 revision |
| P2 | 预检、诊断导出、Skills | 通用入口、RoboCasa 探针、独立安全导出及现有 Skills 工作流已完成核心验证 | [预检契约](preflight.md)、[验收索引](../evidence/infra-preflight-latest.json)；211 项回归、真实模板资源检查与两个 CPU campaign；未新跑 GPU episode |

## 开发与证据规则

- 使用新的环境、wheel 和 Bundle；不修改历史实验或封存环境。
- 仅清理本次拥有的资源；不重发执行结果未知的动作，不续用过期权限。
- 每阶段提交 Git，保留独立验证记录；未完成项继续保留，不缩减范围。
- 优先 CPU、进程集成和故障注入测试；没有实际模型/仿真验证时明确说明。

## 已交付：P0-3

Harness 层已提供通用 attempt 事务记录和编排，由独立 executor 负责 benchmark 协议；已有 LIBERO 入口保留，新增可组装的 [RoboCasa executor/provider](robocasa-campaign.md)，不再需要把 `work/` 下临时 campaign 脚本作为新运行入口。

planned/waiting/starting/running/scored/cleanup_pending/finished、评分与清理双状态、独占运行、崩溃后观察既有身份、清理阻断和禁止最佳分数重试，已由通用编排与 CPU 流程覆盖。RoboCasa 原生评分审计及恢复已接入；真实模板 build/verify/派生和缺少凭据的预检拒绝通过，历史 68 条原生产物全部核验，尚未通过该新入口实际执行 GPU episode。后续有条件时补该项运行验收，不用历史审计代替新测评。

公共无第三方依赖包 `metaos-diagnostics` 已统一错误投影与关联上下文。Gateway 在调用 stop 前提交执行首错，停止/清理子错独立；OS 部分打开失败、RoboCasa 异步执行及 Harness 错误保存宿主机 journal。executor 收集自有 attempt 的只读证据快照，已有有效评分时也保存清理错误，不编造执行失败。ledger 验证分类、身份、首错及后续观察的证据哈希，并保存独立的 preflight 错误链。

`metaos-attempt-campaign diagnose` 不需要 Bundle、provider 或凭据，拒绝活动运行的锁，只读验证并导出字段白名单，不恢复执行、不查询或操作资源。导出资源状态仅为历史观察。真实 CPU Manager/Worker 故障样例确认仅执行一次，首错在进程退出后保留，停止未确认仍阻断 campaign；另有 stop 内进程退出和真实 Docker 删除回复丢失的检查。最终 12 组共 263 项通过，无跳过；评分审计器字节未变。安全诊断投影不处理故意填入协议标识字段的秘密，也不承诺在磁盘完全不可写时成功落盘。

开发检查期间 `/data3` 实际发生 ENOSPC，日志已纳入验收索引。仅将本阶段开发目录迁至 `/data2/xzx/MetaRoboOS/infra-diagnostics-20261124` 后完成检查，历史实验环境未修改。此事件不证明历史 RoboCasa 阻塞由磁盘写满造成。

## 已交付：P1-1

辅助事件日志使用独立 journal 锁和有上限的后台队列，不再占据控制/数据库锁；进度继续按命令合并。命令接受、首错、终态、epoch 与故障隔离保持同步 SQLite 提交。队列丢失计数可见，辅助日志不再承担恢复权威。Manager 心跳异常路径改为内存观察，health/heartbeat 状态和固定操作名的延迟直方图、锁等待、遥测积压可通过健康接口读取；监控已停止或判定故障时，公开健康状态立即降级，不等待 Catalog 的故障提交。

Worker 在心跳和控制 RPC 入口检查权限期限，阻止迟到心跳在 watchdog 尚未调度时恢复旧 Manager。真实独立 Worker 测试同时阻塞 journal 11.5 秒与约 4.66 MB Catalog 记录的提交入口，超过 10 秒租约 TTL，并施加并发查询和周期性心跳回复丢失。最终定向样例完成 75 次续租，丢失 18 次回复，最大续租耗时约 7 毫秒；身份/epoch 不变，仅执行一次，终态在日志仍阻塞时提交。真实租约到期和心跳中断均能在日志阻塞期间停止动作，旧权限不能恢复。所有样例拥有的 Worker 已核对退出。

8 组 202 项回归无跳过；最后一次只修改健康采样读取监控句柄的竞争窗口后，另复核 6 项控制故障检查，未重复计入 202 项。runtime 源码/wheel/wheelhouse/安装字节一致，上阶段验收文件和七个 wheel 的哈希保持不变。开发中一次离线装配检查因新 wheelhouse 被旧同版本 runtime 覆盖而正确拒绝；构建脚本已保证新 wheel 优先，原失败日志和最终通过结果分别保留。本阶段没有修改历史环境，也没有新 GPU 测评。

这些是指定 CPU 故障下的验证，不是硬实时或任意拥塞保证。权威 SQLite 提交、设备不合作或操作系统长时间不调度的阻塞不能通过异步遥测消除；共享清理预算和故障隔离仍须保留。

## 已交付：P1-2

独立包 `metaos-model-connection` 复用现有 service 资源，支持共享 API 观察和本次拥有的前台 OpenSSH。离线 validate/resource/attach 与运行期 GET health/models 探测分开；拒绝重定向，区分本地监听、转发、服务、鉴权、模型 ID、SSH 主机密钥/认证及预算错误。初次连接和连续中断使用固定预算，SSH 启动次数有总上限；只替换自己的已退出子进程，不接管共享隧道，不重发推理或动作。最初连续故障和最后探测结果分别保留，暂态恢复不写执行失败。

`attach-robocasa` 从已有 Bundle 派生独立 resources/Bundle，匹配原生 agent.json 的模型、端点和凭据变量，给 system 添加连接依赖使 readiness 先于 OS。运行 preflight 另核对解析后的原生配置；原资产、OS plan 与历史环境保持不变。composer 在 Popen 前同步、原子保存启动边界；只有明确尚未启动且无既有 OS 资源证据时免除 shutdown 要求。服务的可选 cleanup_report 由 composer 和独立 RoboCasa auditor 核对 owner/子进程，缺报告、强杀、未知启动区间均不能算清理成功。终止连接错误接入统一诊断，缺少因果证据时不覆盖已有 Agent 错误分类。

7 组共 135 项回归通过，无跳过；覆盖真实隔离 sshd 的转发、重连、主机密钥和认证拒绝、共享端口保护、总重启上限、取消和强杀未确认。真实 CPU Manager/Worker 组合完成正常动作/取消/租约到期，运行期持续连接失败会停止应用。实际 RoboCasa 模板派生及原生配置解析通过，缺凭据时零 attempt；未联系远程模型或启动 GPU。两个变更发行包的源码/wheel/wheelhouse/安装字节一致，之前阶段索引及 wheel 未变；50 个记录的进程身份确认退出，未发现携带测试工作区参数的遗留子进程。首次开发中的两个失败及最终通过证据分别保留，未修改历史环境。

health/models 通过不证明权重身份、图像/工具协议或推理性能；DNS 和部分底层 connect/TLS 行为仍受操作系统约束。新事务化 RoboCasa executor 的实际 GPU episode 验收仍未完成。

## 已交付：P1-3

独立包 `metaos-storage` 复用 local service，提供离线 validate/resource/attach、实际 probe、运行期守卫及本地 archive。守卫成为所有非资产资源的依赖，在 SSH/OS/应用启动前分别检查输出盘及明确 Docker daemon 的 DockerRootDir；独立子进程采集容量、inode、4 KiB fsync 延迟和本次文件用量，不占控制锁。新运行采用 8 GiB 准入水位，已准入运行在 1 GiB 停止水位以上可 warning；探测超时、慢 I/O 或配额触发会停止本次运行并保留独立首错。子进程强杀或身份未知继续记清理未确认，历史尾记录有界。

composer 将 stdout/stderr 排空与磁盘 writer 分开，使用有界队列和默认每资源 8 MiB 上限，run.json 披露丢弃/未完成状态，收尾共享 1 秒日志排空预算。RoboCasa 容器使用 `local` 日志驱动及默认 10 MiB × 2 上限、`--pull=never`，所有 Docker 操作与守卫均显式选择 daemon，排除环境 context/host/TLS 干扰。原生评分、首错和命令终态仍独立保留。archive 仅接收已确认关闭且记录进程均退出的显式产物，核对源与归档成员哈希，不删除源文件，也不将原始 trace 冒充脱敏诊断包。

10 组共 176 项回归通过，无跳过。最终显式 Docker daemon 修订后，重跑设备 9 项与启动恢复 11 项及实际模板派生，其余组源码不变；两处旧测试夹具不适配新参数的失败日志保留。真实 CPU Manager/Worker 完成动作、取消、租约到期，以及准入阻止 OS 启动和运行配额触发停止；独立 CPU Docker 容器验证日志驱动限额，自然退出后删除。实际关闭的 CPU 动作产物归档通过，源哈希不变。三个发行包的源码/wheel/wheelhouse/安装字节一致，之前阶段证据和 wheel 哈希不变；已记录进程身份均核对退出，详见验收索引的精确数量。

真实历史 RoboCasa 模板使用 `/data3/xzx/docker-d3/run/docker.sock`，不同于示例默认 daemon。初次 fixture 错用默认 daemon 被正确拒绝，修正记录与原失败分别保留；最终探测输出盘约 55.30 GiB 可用，但实际 Docker 数据盘仅约 0.60 GiB，低于 8 GiB 准入水位，因此拒绝启动，没有降低门槛或进行 GPU/模型调用。原模板、原生资产及历史安装环境未修改。数据盘容量需由后续明确的资源安排解决，不能用输出盘余量替代。

水位与配额是定期采样，不是文件系统硬配额或容量预留；操作系统不可中断 I/O 仍无法承诺有界退出。开发目录与新证据位于 `/data2`，`/data3` 继续只保存项目源码及已有实验，不自动删除历史产物。

## 已交付：P1-4

新 campaign 使用 v2 manifest 和独立 `experiment.json`，固定有序采样、infra 重试、executor 身份及标准 CLI 已验证的完整 Harness 包锁。SQLite 任务表、快照、事件中的 attempt revision 和保留证据均校验；配置或实现改变要求新 Bundle、新运行目录与新 revision，旧运行不能原地换政策。库调用者未提供完整 Harness lock 时明示 fingerprint_only，自定义 executor 的领域身份仍由 provider 负责，不将通用机制冒充任意 benchmark 的完整身份采集。

RoboCasa 构建辅助入口在原生解释器加载继承后的 AgentConfig，仅提取公开模型/端点、工具纠错次数、Agent 预算及配置哈希，连同 ICL、固定镜像、OS/Python 包字节、资产和 composer 身份进入清单。preflight 再核对实际解析结果；实际模板确认 tool_retries=3，伪造为 4 会拒绝。模型权重身份不具备远端证明，记录 weights_verified=false；未配置默认值由已锁代码约束，不猜测数值。

离线 manifest/report 不打开 provider，不恢复或操作资源，取得既有锁并验证账本与证据；活动运行拒绝。report 按完整 revision 分组、保留全部已接受 episode、披露重复采样和清理限制，不挑最好结果、不输出跨 revision 合并成功率；旧清单明确标为 legacy_opaque。清单和报告含公开配置/本机路径，属于本地私有产物，对外仍用 diagnose 安全投影。

11 组共 192 项最终回归通过，无跳过。两个额外独立 CPU campaign 经真实 composer→Manager/Worker 完成 normal/cancel/expire 动作与清理，resume 未重放；仅调整 infra 重试上限即生成不同 revision，报告分开列示。实际 RoboCasa 模板在新 OS 环境完成 build/verify、原生配置解析、政策不一致拒绝及离线任务派生；缺凭据运行均为零 attempt，两个政策的快照和分段报告核验通过，没有 GPU 或远程推理。两发行包源码/wheel/wheelhouse/安装内容一致，前序阶段证据及 wheel 保持不变；本次记录进程身份均确认退出，数量见索引。首次回归后增加任务表与冻结采样一致性检查，最终完整回归及模板派生重新执行，先前记录另存。

## 已交付：P2

通用 `preflight --bundle ... --output ...` 创建独立新目录，不分配 ledger/attempt；run 在恢复已有结果后复用同一检查。provider 以 PreflightEvidence/PreflightFailure 返回报告、deferred 和探针清理状态，通用层快照全部文件，成功/失败证据均进入事务链。预检清理未确认阻断该 campaign 的后续检查与 episode；普通状态查询不能改写未知或强杀的清理结论。snapshot 另绑定实际工作区，防止跨运行借用检查证据。

RoboCasa 预检核对真实 OS 生命周期接口与原生配置、凭据存在、已依赖的双盘存储 service、同一 Docker daemon 固定镜像/nvidia runtime、明确 GPU 索引与容量，以及共享模型 GET health/models。旧模板缺少存储/连接声明或 OS 依赖会拒绝，不能冒充全项已通过。自有 SSH 仅核对本地 key 权限和端口，远端 readiness 明确 deferred，由运行期 service 在 OS 前验证。查询有单次预算、64 KiB 输出上限及进程身份记录，不保存 argv/凭据/原始响应；已确认自有的同 session 子进程有界清理，未知成员不接管。查询及存储采样继承当前锁，调度器崩溃后仍存活的探针能阻止并发恢复或导出。

`diagnose --preflight` 不打开 provider、不联系资源，验证锁/envelope/全部 provider 文件哈希后只导出阶段、结构化错误、deferred 和证据哈希，不复制路径或原始报告。campaign 原有 diagnose 同步支持成功/失败预检记录。组装 Skill 入口与工作流、provider 指南及架构地图已同步；Skill 校验和本地 Markdown 引用核对通过，未创建重复操作手册或修改无关扩展。

12 组共 211 项最终回归通过，无跳过；包括真实调度器退出后的 probe 持锁、超时/强杀/输出超限、已拥有子进程清理、落盘异常后的物理停止、证据变更拒绝、SSH 静态 deferred 和真实本地 HTTP/存储采样。两个额外 CPU campaign 完成独立预检→真实 composer/Manager/Worker 的 normal/cancel/expire 动作→清理→不重放 resume，以及脱敏导出。三个发行包的源码/wheel/wheelhouse/安装字节一致，前序阶段证据及 wheel 保持不变；本次记录的进程身份均确认退出，数量见索引。首次整组检查因 fixture 父目录未创建失败，修正并保留日志，没有降低生产检查门槛。

真实 RoboCasa 模板在新 OS 环境派生存储/连接依赖并构建新 campaign，独立预检与 run 均保留零 attempt 拒绝证据，安全导出通过。原生政策、固定镜像和 nvidia runtime 通过；当次输出盘约 49.78 GiB、Docker 数据盘约 1.45 GiB，数据盘低于 8 GiB 门槛；GPU 0 空闲 1972 MiB、利用率 100%，低于默认 4096 MiB 门槛。凭据未传入，未联系远端模型，没有启动 SSH、拉取镜像、分配 GPU 或执行仿真。伪造原生工具纠错次数仍会拒绝，原模板与历史环境未修改。

## 剩余运行验收

完成性逐项核对见 [审计说明](infra-completion-audit.md)。补充核对发现历史模板的原生 Harness 尚未包含后续诊断实现，已增加实际模块的协议/诊断/deadline 兼容检查，并在独立新原生环境安装当前 wheel；旧环境受跟踪文件未改。旧 Harness 被拒绝、新环境 native 阶段通过，14 组 244 项回归通过；详见 [兼容性索引](../evidence/infra-native-compat-latest.json)。

新增 [索引离线审计工具](evidence-index-audit.md)，同时处理早期扁平 SHA256 和后续结构化索引。11 个原有索引中，10 个可解析哈希项通过；早期 attempt-ledger 的旧 wheel archive 尚未找到，现存同名文件与旧 pin 不同，作为历史缺口保留，不改旧哈希或冒充通过。当前发行包字节与后续 ledger 回归另行验证，不补造旧 archive。

P0/P1/P2 的上述核心实现和 CPU/只读资源检查已提交分阶段证据；新事务化 RoboCasa executor 的真实 GPU episode 仍未通过验收，不能用历史产物或 CPU fixture 替代。需先明确解决 Docker 数据盘容量、选定可用 GPU，并提供模型连接条件，再以新环境/Bundle 执行一条端到端并核对评分、trace 和独立清理。当前不降低水位、不抢占其他 GPU 作业、不自动删除历史产物，也不把未执行项标为完成。

最新就绪检查另确认：模型 SSH 连接成功，但远端 8000 拒绝 TCP 连接；共享隧道未改动。现有镜像约 44.35 GiB，其他盘在按全镜像估算后也不能保留 8 GiB 准入水位；GPU 有候选但未预留。原始只读结果与精确来源见 [就绪索引](../evidence/infra-acceptance-readiness-latest.json)。已请求提供可用 Docker 存储安排及恢复后的模型端点；整体目标保持未完成。
