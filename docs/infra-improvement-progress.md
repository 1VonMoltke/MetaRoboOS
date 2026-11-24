# 基础设施改进进度

依据 [RoboCasa 复盘](robocasa-infra-retrospective.md)，按 P0 → P1 → P2 推进。
本表记录交付证据，不把历史局部修复视为完整产品能力。

| 优先级 | 交付范围 | 状态 | 验收依据 |
| --- | --- | --- | --- |
| 基线 | 保存查询、续租、心跳、遥测解耦、Docker 对账及首错修复 | 已保存，Git `69b4138` | `work/robocasa-68-dockerfix-20261123/validation-summary.json`，124 项及 Docker CPU fixture |
| P0-1 | 生命周期 deadline、取消传播和清理预算 | 核心实现与回归完成 | [预算契约](lifecycle-budgets.md)、[验收索引](../evidence/infra-lifecycle-latest.json)；真实慢 Worker、启动取消、失权及容器删除回复丢失；未做 GPU 测评 |
| P0-2 | 可复用 campaign/attempt 事务状态机 | 进行中：ledger、通用编排器/provider/CLI 已实现；RoboCasa executor/provider 待接入 | [attempt 契约](campaign-attempts.md)、[编排器验收](../evidence/infra-campaign-runner-latest.json)；独立评分/清理、跨重启重试预算、崩溃持锁与真实 CPU composer/Manager/Worker 集成；完整交付还需 RoboCasa 可用 |
| P0-3 | 统一首错和资源证据 | 待实现 | attempt/command/lease/container 关联，执行与清理错误独立，删除后可诊断且无凭据 |
| P1-1 | 控制路径延迟与持续故障注入 | 待完善 | 遥测阻塞超过 TTL 不阻断控制，实际失权仍 fencing，无重复执行 |
| P1-2 | 声明式模型连接资源 | 待实现 | 故障分类、有界恢复、只管理拥有的隧道，保持共享服务 |
| P1-3 | 存储准入与指标 | 待实现 | 输出盘及 Docker 盘空间、inode、I/O 延迟，水位和日志上限 |
| P1-4 | 冻结实验政策 | 待实现 | 每次 attempt 固定模型/ICL/镜像/包/代码/重试/预算，变更产生 revision，分段披露 |
| P2 | 预检、诊断导出、Skills | 待实现 | 可复用 CLI、安全诊断包、运行身份与证据索引、开发指导 |

## 开发与证据规则

- 使用新的环境、wheel 和 Bundle；不修改历史实验或封存环境。
- 仅清理本次拥有的资源；不重发执行结果未知的动作，不续用过期权限。
- 每阶段提交 Git，保留独立验证记录；未完成项继续保留，不缩减范围。
- 优先 CPU、进程集成和故障注入测试；没有实际模型/仿真验证时明确说明。

## 下一阶段：P0-2

在 Harness 层提供通用 attempt 事务记录和 campaign 编排，由独立 executor 负责 benchmark 协议。保留已有 LIBERO 入口，新增可组装的 RoboCasa executor/provider，替代 `work/` 下临时 campaign 脚本。

验收需覆盖 planned/waiting/starting/running/scored/cleanup_pending/finished、评分与清理双状态、独占运行、崩溃后按已有身份恢复、清理未确认时阻止下一条。未知动作不重放，首次已接受评分不得用重试挑选最佳结果。当前 ledger、`campaign.transactional`、独立 CLI 和 CPU 贯穿流程已实现；仍需生产可用的 RoboCasa executor/provider、原生评分审计及对应恢复集成。P0-3 和 P1/P2 仍保留完整范围。
