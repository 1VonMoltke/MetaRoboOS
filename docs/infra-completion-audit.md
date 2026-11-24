# 基础设施改进完成性核对

2026-11-24 按原 [故障复盘](robocasa-infra-retrospective.md) 的 P0→P1→P2 范围复核。当前代码的核心改进及指定 CPU/只读资源检查已取得证据，**整体目标未标为完成**：新事务化 RoboCasa 入口仍缺一条真实 GPU episode，且早期一个 wheel 的历史 pin 存在保留缺口。

## 按验收条件核对

| 要求 | 当前可支持的结论 | 证据与限制 |
| --- | --- | --- |
| P0-1：启动/执行/取消/清理预算，未知动作不重放 | 已实现并做 CPU/进程及真实 Docker CPU 故障检查 | [生命周期索引](../evidence/infra-lifecycle-latest.json)；任意不可中断 I/O 不承诺硬实时，强杀保持未确认 |
| P0-2：事务化 attempt、独立评分/清理、跨重启对账 | 通用编排、RoboCasa executor 与 CLI 已实现；当前 ledger/campaign 回归通过 | [编排索引](../evidence/infra-campaign-runner-latest.json)、[RoboCasa 索引](../evidence/infra-robocasa-campaign-latest.json)；历史 68 条只读审计不是新 GPU 运行；早期 foundation wheel 限制见下文 |
| P0-3：首错与资源关联，安全诊断 | OS/设备/应用错误分层保留，离线投影已验证 | [诊断索引](../evidence/infra-diagnostics-latest.json)；本轮另修正原生环境选择，避免模板继续使用旧 Harness |
| P1-1：控制与遥测解耦、持续故障注入 | 指定 CPU 故障下保持权限校验、续租和不重复执行 | [控制索引](../evidence/infra-control-latest.json)；不是任意拥塞或任意设备的可用性保证 |
| P1-2：声明式模型连接、自有 SSH 与有界恢复 | 已验证自有隧道、鉴权/身份分类及清理，运行中仍有守卫 | [连接索引](../evidence/infra-connection-latest.json)；不管理共享模型进程，不证明远端权重或推理协议完全等价 |
| P1-3：输出盘/Docker 盘准入、指标、日志及归档 | 双水位、容量/inode/fsync、限量日志和只读归档已有验证 | [存储索引](../evidence/infra-storage-latest.json)；采样不预留空间，不自动删除原生产物 |
| P1-4：冻结模型/ICL/镜像/包/代码/重试/预算，分 revision 报告 | v2 manifest、不可变 attempt revision、拒绝漂移与分段报告已验证 | [政策索引](../evidence/infra-policy-latest.json)；未声明默认值由代码字节绑定，远端权重仍未证明 |
| P2：统一预检、安全导出、Skills 工作流 | 独立 preflight、RoboCasa 资源探针及离线导出已实现并验证 | [预检索引](../evidence/infra-preflight-latest.json)；deferred 不代表已连通，清理未确认阻断 |
| 新入口真实 GPU episode | **未完成** | 原生评分、模型 trace、媒体与独立清理需在资源条件满足后实际取得 |

## 当前源码、安装环境与补充修复

本轮对轻量环境的 12 个项目发行包（含测试 fixture）逐项比较源码、wheel 和安装 Python 文件，全部一致；新原生环境的 Harness 另做同样字节核对。实际运行的第三方 SDK 和依赖继续受新 Bundle 的 Python 内容锁约束，不以版本号代替文件身份。

发现旧历史模板引用的原生 Harness 尚缺统一诊断改动后，增加了协议/诊断/deadline 兼容声明检查。新环境在新 venv 中复制原生环境的受跟踪依赖，重新生成 console-script 前缀及 RECORD，再以当前非 editable wheel 安装 Harness/runtime/contracts/diagnostics。旧环境的受跟踪文件哈希逐项保持不变，未向其补装。实际预检证明旧环境拒绝、新环境 native 阶段通过；资源失败仍正常保留，不启动 episode。

本轮 14 组共 **244 项**通过，无跳过，包括 23 项在新原生环境执行的 Gateway/SDK/工具纠错 CPU 检查。208 个记录进程身份确认退出；这是本轮保留证据的进程集合，不补造历史清理成功。记录见 [兼容性验收索引](../evidence/infra-native-compat-latest.json)。不把不同阶段重复回归数相加当作独立覆盖率。

## 历史证据缺口

统一 [离线索引审计](evidence-index-audit.md) 覆盖 11 个原有索引，其中 10 个可解析的哈希项通过。早期 attempt-ledger 索引的 summary 和两组日志通过，但原 wheel pin 对应 archive 在已检查的阶段目录中未找到，现存同名 wheel 的哈希不同。原 pin、摘要和日志均未改写；报告明确 mismatch。未带哈希的可变文档引用另列，不声称它们已冻结。

当前 ledger/campaign 功能由后续回归与当前包字节另行验证，这不恢复旧 archive，也不证明早期测试无效。如从原备份找回该 wheel，应按旧 pin 核对，不能用新构建替换历史身份。详细清单和来源哈希见 [完成性与就绪索引](../evidence/infra-acceptance-readiness-latest.json)。

## 真实 GPU 验收的外部条件

以下为本轮只读采样，准确时间见上述就绪索引，不是容量预留或持续监控：

- 所选 Docker 数据盘约余 **1.45 GiB**，低于固定的 **8 GiB** 准入水位。镜像未压缩层大小约 **44.35 GiB**，默认 daemon 没有该镜像，仅共享其 27 层中的 1 层。`/data1`、`/data2` 约余 39.73/49.76 GiB；按完整 image.Size 保守估算，无法迁入后仍留 8 GiB。实际新增占用受共享层、稀疏文件和实现影响，未尝试复制，也不把估算冒充实测。
- GPU 2/5/6/7 当次利用率低且显存余量较多，可在重新安排资源后作为候选；未占用、未预留，也不据此断言它们可独占。
- 共享 SSH 转发仍监听 18000；直接 SSH 只读查询成功，但模型机 `127.0.0.1:8000` 返回 TCP errno 111。当前 HTTP 重置不能据此归为 SSH 认证失败，也不应盲目重建共享隧道。
- 当前执行环境未提供声明的模型凭据。后续仍通过环境变量传递，不写入对话、配置、Bundle 或报告。

需要可满足水位的 Docker 数据盘/daemon、明确的可用 GPU，以及恢复的 27B 端点/凭据条件。届时从本轮准备的新 OS/原生环境派生新 Bundle，重新 preflight，再执行一条 episode 并核对原生 score、非空模型 trace、媒体和独立清理。保留当前拒绝与历史限制，不降低水位、不抢占作业、不删除历史产物，也不将目标标为完成。
