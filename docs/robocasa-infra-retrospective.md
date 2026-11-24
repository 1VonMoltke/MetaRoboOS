# RoboCasa 68 条测评：基础设施故障复盘

范围为 2026-11-19 至 2026-11-23 的 MetaRoboOS 重组 SenseNova-RoboRSI、远程 27B、RoboCasa 同批 68 条采样。依据物理运行目录、run/result/事件、独立诊断和已安装包回归记录整理，不涵盖更早的 LIBERO 实验。本轮只整理证据与改进建议，不修改运行代码或重启实验。

## 统计口径

按实际 `cases/*/run/run.json` 目录去重，共 **76 次任务运行尝试**：

| 结果 | 次数 | 说明 |
| --- | ---: | --- |
| 有效原生评分 | 68 | 29 成功、39 任务失败 |
| 本地基础设施未判分 | 6 | 状态查询、续租、心跳、持久化、原生初始化、Docker 启动各一次 |
| 外部连接未判分 | 1 | 远程模型连接中断；结果被包装为 agent_error |
| Agent 工具纠错耗尽 | 1 | 模型生成错误工具名；不是纯基础设施错误 |

原始结果类型为 5 个 `infrastructure_error`、2 个 `agent_error`、1 个没有 Harness result 的启动失败。最后一项的外层 run 明确为基础设施错误。不能只按 `agent_error` 字符串统计责任归属。

68 条有效评分中另有 **2 条历史清理未确认**：LoadDishwasher / seed 1、SeparateFreezerRack / seed 1。它们已有原生失败评分，不再计为额外无效任务，也不能把清理失败改写成模型任务失败。当前资源已不存在，历史清理限制仍保留。

复制启动脚本误指向父工作区还造成过一次运维失误，但在目录防覆盖检查处停止，没有新增任务，未计入 76 次。预检、安装、测试及隧道恢复期间的失败也不计作 episode。

机器可读清单及源文件哈希见 [incidents.json](../work/robocasa-68-infra-review-20261124/incidents.json)，采集脚本见 [collect_incidents.py](../work/robocasa-68-infra-review-20261124/collect_incidents.py)。

## 逐次事故与原因

表中的第 N 条为 panel 的位置，源码目录索引从 0 起。

| 事故 | 证据支持的直接原因 | 底层原因的确定程度 | 已采取措施 |
| --- | --- | --- | --- |
| 第 1 条 CloseBlenderLid，初次运行 | reset 仍在执行，约 210 秒时等待路径抛出 HTTP TimeoutError，未进入模型推理 | Client 单次请求为 3 秒，瞬时查询异常会结束整个等待；当时未保留完整堆栈，不能确定具体超时请求和 reset 慢的来源 | 在同一命令有效期限内重新查询原 command_id；保留查询异常堆栈，不重发 reset/action |
| 第 14 条 OpenDrawer，连接中断 | Agent 报 ModelConnectionError；后续模型预检对本地端口得到 Connection refused | 可确认模型链路中断并由 SSH 转发恢复；无法仅靠错误包装定位最初断点在隧道还是远端服务 | 公钥免密、keepalive、缺失监听时重建转发、带鉴权的模型身份预检与有界等待 |
| 第 41 条 PackIdenticalLunches | reset 阶段租约续期失败，停止进一步控制，无原生评分 | 原 LeaseKeeper 任意续期异常都退出；原始续期异常没记录，不能把历史原因定为磁盘慢 | 仅在已确认租约仍有效时重试同一租约的传输异常；不重获权限，不接受过期后才收到的续期成功 |
| 第 50 条 StirVegetables | Worker 因 Manager 心跳丢失撤销权限，随后出现 stale_manager / stop_unconfirmed | 历史没有逐次心跳时延；fixture 复现单次心跳失败结束监控、单次 health 失败关闭健康心跳的脆弱路径 | 心跳独立短超时 0.25 秒、有界 1 秒恢复；容忍一次 health 传输失败；保留 Worker 1.5 秒 watchdog 和 10 秒租约 |
| 第 53 条 ArrangeBreadBasket | 本地状态查询连续超时，reset 期间 lease_expired，尚无初始观测 | 控制路径与持久化共锁的机制已复现；历史确切慢事务仍不可追溯 | Catalog 提交后发布内存快照，health 独立且不反复写静态 catalog；Gateway 进度内存更新、后台合并日志，续租不等待遥测持久化 |
| 第 62 条 PanTransfer | reset 约 600.56 秒失败，随后停止未确认，原始错误丢失 | 原生 VLA readiness、环境 readiness、env.reset 都有 600 秒上限，最可能为初始化超时；旧子进程日志不可恢复，无法确定具体阶段 | 原生入口校验源码身份，分阶段日志落盘；初始化等待 1200 秒；保留执行原错、原生 HTTP 错误和独立停止证据 |
| 第 66 条 WaffleReheat | docker run 超过 30 秒；容器实际已启动，异常处理将其清理，Worker 未就绪 | Docker 与小文件持久化同期变慢；存储压力可疑，无同期内核/daemon/I/O 日志，不能确定具体阻塞点 | Docker 启动 90 秒、超时后最多 45 秒核对同一容器；外层 300 秒、Worker 285 秒启动预算；无动作重放；新产物转到 /data2 |

另有第 11 条 OpenCabinet：模型调用错误工具名 `robosi_action`，耗尽默认 1 次纠错预算。随后允许配置 `tool_retries=3`，由 SDK 反馈错误和可用工具，未自动做名字别名或执行错误动作。这是 Harness 的模型错误处理政策，须与基础设施修复分开记录；它改变实验行为，不能在性能比较中忽略。

## 三条关键故障链

### 1. 遥测写盘挤占控制通道

历史 Manager 每轮健康采样重写约 **4.66 MB** 实例记录，主要是 **340 个 catalog 条目**重复携带动作 Schema；这 340 个条目不是选中的 68 条测评。序列化和 SQLite 事务占用读取实例目录所需的锁，续租路由无法及时到达 Worker。Gateway 则在资源锁内同步保存进度，续租同样需要该锁。

控制实验向同一 Catalog 锁注入 11.5 秒等待：**10 秒租约过期，期间仍收到 66 次心跳，却没有续租到达 Worker**。它证明“心跳健康”与“控制权限能够续租”是两个不同性质，不能共用一个健康标记。这不证明历史事故恰好发生了同样长度的单次 SQLite 提交。

已修复的是这两处遥测耦合。命令接受、终态、故障隔离和 fencing epoch 仍同步持久化；不能把所有写盘都异步化，否则会损坏重启后的执行对账。

### 2. 多层时限互相冲突

原路径同时存在 Client 查询 3 秒、Worker 心跳 watchdog 1.5 秒、租约 10 秒、Docker run 30 秒、设备 HTTP 就绪 45 秒、Worker 启动 75 秒、外层 system 启动 120 秒、原生初始化 600 秒，以及任务/操作/整例时限。把最外层时限调大不能解除内层上限。

运行中控制超时与冷启动预算应分别管理。第 66 条已证明“命令回复超时”不等于“服务端没执行”：应先核对原容器身份和 readiness，不能直接重发 run/start；设备动作也必须遵守同一原则。

### 3. 清理错误掩盖首个执行错误

历史设备先将原生 HTTP 错误折叠成通用拒绝，Gateway 再把执行异常折叠成 stop_unconfirmed。VLA 子进程默认输出到 `/dev/null`，环境 trace 留在随后删除的容器中；采集文件甚至可能被最后一次“No such container”覆盖。故障后只剩“停止未确认”，无法判断最初发生了什么。

现已分别保留 `execution_error`、停止证据和清理结果，原生日志挂载到宿主机，日志抓取失败不会跳过资源清理。**容器清理时的显式 SIGKILL 和退出码 137 不能作为 OOM 证据。** PanTransfer 的具体历史初始化阶段仍不能补回。

## 当前修复的边界

| 层 | 本次源码/安装环境已做 | 仍需产品化 |
| --- | --- | --- |
| Runtime Client/Gateway | 同命令状态查询、有效期内续租传输恢复、执行与停止错误分离 | 通用重试分类、对账接口、延迟/锁等待指标 |
| Manager/Worker | 心跳与 health 分工；短心跳 RPC；内存健康快照与进度合并 | 明确的可用性状态机；慢持久化、拥塞、时钟边界的持续故障注入 |
| RoboCasa Device | Docker 归属校验、启动超时对账、持久诊断、阶段化启动 | 将可复用的进程/容器恢复语义抽成公共能力，保持业务插件只负责协议 |
| 本地装配器 | system startup_timeout_s 传入 Worker 并保存，resume 拒绝改预算 | 覆盖启动、运行、停止、回收的统一 deadline 传递与取消传播 |
| RoboCasa campaign | 有界连接预检、历史有效分数继承、当前严格清理门槛 | 当前仍是 work/ 下独立脚本；缺少与 LIBERO 同等程度的可复用 campaign provider 和事务化 attempt 管理 |
| 实验证据 | 新环境安装、重建锁、分段 policy 标记、原始分数哈希 | 一键导出完整 experiment manifest、性能对照的统一政策和审计 |

最后一次独立环境回归包括 P0 40、P1/P2 32、设备 18、Harness 21、本地装配 13，共 **124 项**；另有启动预算恢复检查和真实 Docker 无 GPU 的“启动成功但回复丢失”模拟。它证明已测路径，不代表上述遗留项已经完成。源码和本机已安装环境也不等于已发布的发行版。

## 后续改进优先级与验收标准

| 优先级 | 改进项 | 归属 | 可验证的完成标准 |
| --- | --- | --- | --- |
| P0 | 全链路 deadline 与清理预算 | runtime + local composer + device | 冷启动、查询、动作、停止、容器删除各有预算和剩余时间；外层不会先于内层合法清理时限杀进程；超时后查询同一身份，绝不重复未知动作 |
| P0 | 事务化 campaign / attempt 状态机 | Harness 编排层 | 为 planned/waiting/starting/running/scored/cleanup_pending/finished 明确状态转换；评分与清理双状态；清理未确认不启动下一条；重启可依据日志和身份对账 |
| P0 | 首错与资源证据统一持久保留 | runtime + provider | 每次失败都有 attempt/command/lease/container 关联 ID、阶段、原始结构化错误与 cleanup 子错误；删除容器后仍能定位失败；不记录密钥 |
| P1 | 控制通信延迟保障与故障注入 | Manager/Worker/Gateway | 注入超过 TTL 的遥测写盘堵塞，控制路径不被遥测锁拖住；对真正过期或失去 Manager 权限仍立即 fencing；无重复执行 |
| P1 | 模型连接作为声明式资源 | 本地 service/asset provider + Harness | 区分无监听、隧道不通、服务不健康、鉴权错误、模型身份错误；有界恢复仅管理自己拥有的隧道；不抢占共享服务 |
| P1 | 存储资源准入和运行时指标 | runtime/调度层 | 同时检查输出盘、Docker 数据盘空间、inode 和 I/O 延迟；有水位策略、限量日志及产物归档；不能只检查一个 1 GiB 门槛 |
| P1 | 实验政策冻结 | lock/manifest + campaign | 每个 attempt 固定重试、时限、模型、ICL、镜像、包和代码身份；任何改变生成新 revision；报告明确标出异构分段，禁止默默混算为严格等价实验 |
| P2 | 可复用诊断与预检入口 | CLI + Skills | 一次导出安全的诊断包；Agent 不必逐目录寻找日志；包括当前资源身份、计时、失败阶段及证据索引 |

清理预算存在一个尚需专门处理的静态风险：当前 `Manager.stop()` 给 Worker 退出约 4 秒，外层给 system 约 40 秒，但设备容器删除预算可达 60 秒。历史两次清理未确认不能全部归因为这一点，但这些数值不构成一致的清理契约。应按资源依赖反向关闭并共享 deadline，不能仅继续增加单个 timeout。

还应消除一次已发生的操作风险：复制 launch 脚本时使用父目录的相对 campaign 路径，导致父 summary 被覆盖后才被“任务目录已存在”守卫挡住。已按评分审计恢复父 summary，未改评分；未来应以不可变 run_id、独占锁、原子 summary 更新和启动入口身份校验保证新运行不能写父运行。

## 不能由此次证据得出的结论

- 不能将最终 39 条任务失败统称为 infra 失败；它们取得原生评分。运行开销是否间接降低成功率需要统一政策的对照实验。
- /data3 空间紧张是确认的运行风险，但没有记录到 ENOSPC，不能把所有慢请求归因于“磁盘写满”。
- 没有历史 OOM 证据，不能仅凭退出 137 推断 GPU/主机内存不足。
- 600 秒初始化失败的具体子阶段、最初续租/心跳失败的精确传输原因仍未知；修复后能继续运行不等于倒推出历史根因。
- 安全约束没有必要放松：不能自动重放未知动作、过期后续租或获取新 lease 来继续旧动作，也不能把清理未确认冒充释放成功。

## 主要证据与实现入口

- [初次失败诊断](../work/robocasa-68-20261119/diagnosis.json)、[连接恢复](../work/robocasa-68-resume-20261120/README.md)、[续租恢复](../work/robocasa-68-leasefix-20261121/README.md)、[心跳诊断](../work/robocasa-68-heartbeatfix-20261121/diagnosis.json)。
- [持久化阻塞诊断](../work/robocasa-68-diagnosis-20261121-2206/diagnosis.md)、[锁阻塞复现](../work/robocasa-68-diagnosis-20261121-2206/reproduction.json)、[持久化修复验证](../work/robocasa-68-iofix-20261121/validation-summary.json)。
- [PanTransfer 诊断](../work/robocasa-68-pantransfer-diagnosis-20261122/diagnosis.md)、[Docker 诊断](../work/robocasa-68-docker-diagnosis-20261123/diagnosis.md)、[124 项验证](../work/robocasa-68-dockerfix-20261123/validation-summary.json)、[父 summary 恢复审计](../work/robocasa-68-iofix-20261121/parent-summary-restoration.json)。
- 实现：[client.py](../packages/metaos-runtime/src/metaos_runtime/client.py)、[manager.py](../packages/metaos-runtime/src/metaos_runtime/manager.py)、[worker.py](../packages/metaos-runtime/src/metaos_runtime/worker.py)、[gateway.py](../packages/metaos-runtime/src/metaos_runtime/gateway.py)、[store.py](../packages/metaos-runtime/src/metaos_runtime/store.py)、[RoboCasa Device](../plugins/robocasa-device/src/metaos_robocasa_device/__init__.py)、[本地装配器](../scripts/metaos_local.py)。
- [运行恢复说明](robocasa-runtime-recovery.md)、[最终成绩汇总](../work/robocasa-68-results-20261124/report.md)。
