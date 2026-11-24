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
| P1-3 | 存储准入与指标 | 待实现 | 输出盘及 Docker 盘空间、inode、I/O 延迟，水位和日志上限 |
| P1-4 | 冻结实验政策 | 待实现 | 每次 attempt 固定模型/ICL/镜像/包/代码/重试/预算，变更产生 revision，分段披露 |
| P2 | 预检、诊断导出、Skills | 已有离线安全导出及诊断契约指导；完整预检与资源探针待完善 | 可复用 CLI、安全诊断包、运行身份与证据索引、开发指导 |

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

## 下一阶段：P1-3

继续完成输出盘与 Docker 数据盘的存储准入/指标，随后冻结实验政策；完整 P2 预检、资源探针与 Skills 工作流继续保留。CPU 和历史证据核验不能替代新 GPU 测评。
