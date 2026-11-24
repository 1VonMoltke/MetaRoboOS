# 冻结实验政策与 revision 报告

事务化 campaign 新建运行时保存 `metaos.campaign-manifest/v2`，并将可独立查看的 `experiment.json` 与 SQLite 账本、`campaign.json` 绑定。每个 attempt 沿用其不可变 revision；采样、实现或政策改变后，须构建新 Bundle 并使用新运行目录。原运行的 `--resume` 会拒绝身份漂移，不会原地修改政策或重新挑选评分。

## 固定哪些信息

| 范围 | 身份与验证 |
| --- | --- |
| 采样与调度 | 全白名单哈希、已选 task/seed/split 顺序、选择策略/seed、infra 重试上限 |
| Harness 实现 | 已验证 lock fingerprint；标准 campaign CLI 另保存完整 Harness lock，含 provider 及声明依赖包的文件字节哈希 |
| RoboCasa 模型与 Agent | 原生解释器加载继承配置后的 fingerprint、配置文档/runtime/LLM 哈希、公开模型名/端点、工具纠错次数及已声明的 Agent 预算 |
| ICL、代码与资产 | ICL revision/manifest、源资产树与 launcher 文件内容锁、composer 文件哈希；不以可变工作树的 Git 标签代替实际代码字节 |
| 仿真与环境 | 固定镜像 digest、OS lock、各 Python 环境解释器与完整安装包身份；资源描述、声明的启动/清理/日志政策 |

`executor.robocasa_local` 的 provider plan 将上述公开投影纳入身份。构建辅助 CLI 在原生环境调用配置加载器，不创建 Agent、不联系模型或设备；运行前再次加载并核对，手工伪造纠错次数或模型声明不能通过 preflight。未显式配置的默认值由冻结的实现字节约束，清单明确标为实现默认，不猜测其数值。

模型 API 名称、端点和配置固定，不代表远端权重经过证明。清单保留 `weights_verified=false`；远程服务在相同名称下替换权重、底层驱动/内核差异和随机性仍需另行控制，清单本身不证明性能等价。Python 包身份来自实际已安装字节，而非仅比较版本号。

库调用者直接构造 `Campaign` 时可传入与 fingerprint 一致的 `runtime.harness_lock`；没有 lock 时明确记录 `fingerprint_only` 覆盖范围。自定义 executor 仍须通过 `identity()` 提供本 benchmark 的模型/资产/政策身份；通用编排器不会推断未知 provider 的私有设置。缺少完整 Bundle 输入的测试 fixture 标记为 `incomplete_template`，不作为实际仿真身份证明。

## 查看与导出

`CAMPAIGN_PY` 安装当前非 editable `metaos-harness` wheel。以下命令离线读取已停止运行的账本，不需要 Bundle、benchmark provider 或凭据：

```bash
"$CAMPAIGN_PY" -I -B -m metaos_harness.campaign_cli manifest \
  --campaign "$CAMPAIGN_OUTPUT" --output "$NEW_EXPORT_JSON"

"$CAMPAIGN_PY" -I -B -m metaos_harness.campaign_cli report \
  --campaign "$CAMPAIGN_OUTPUT_A" --campaign "$CAMPAIGN_OUTPUT_B" \
  --output "$NEW_REPORT_JSON"
```

安装后的 `metaos-attempt-campaign` 提供相同命令。输出须为源运行目录之外的新路径，权限为 0600。命令取得现有共享锁，拒绝活动 campaign/launcher，校验事务事件、评分/清理/错误证据哈希、工作区身份及冻结快照；不信任可过期的 `summary.json`，也不操作进程或容器。资源状态仅为历史观察。

这些是本地实验清单和结果报告，包含公开配置与本机路径，不是脱敏分享包。对外诊断继续使用 `diagnose` 的字段白名单导出；不在原始配置、清单或参数中写凭据。

## 报告口径

- 按完整 revision 分组列出运行、已评分 episode、成功/任务失败、未评分尝试及清理未确认项。总体 `combined_success_rate` 始终为 null，避免跨政策混算。
- 同一 revision 的多次独立运行保留全部已接受 episode，按 episode 统计；不会按 task/seed 挑选最好结果。跨运行重复采样在 `overlapping_cases` 明示。
- 有评分但清理未确认时仍保留评分，同时记录运行不完整。缺少评分不直接计为模型任务失败。
- 不同 revision 不必然表示算法不同：包字节、本机路径或采样身份变化也会改变完整身份。相同 revision 同样不自动构成统计等价证明；报告的 `strict_equivalence_claim` 固定为 false。

旧 manifest 可离线核验和导出，但标为 `legacy_opaque`，不会补造历史缺失的政策，也不会自动迁移旧账本到 v2。新版本实现包改变后的旧 Bundle 不可直接复用，应使用其原封存环境观察历史结果，另建新环境与 Bundle 执行新政策。

哈希和事务对账用于发现意外漂移，并非抵抗可同时篡改数据库、清单和全部证据的攻击者的签名机制。任一冻结文件缺失或不一致均拒绝继续；不通过自动重写旧清单掩盖缺失。
