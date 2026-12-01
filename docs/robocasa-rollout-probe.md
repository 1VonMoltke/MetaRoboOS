# RoboCasa rollout 失败预测组件

`rollout_probe.robocasa_gru` 在 RoboCasa Harness 收到一次工具执行结果后，使用工具类型、数值参数和机器人状态变化估计失败分数。组件在原生 Harness 进程内用 NumPy 逐步更新 GRU，运行时依赖已打包的 CPU 权重。每个 episode 重新初始化网络状态，从第 2 个工具事件起可以触发早停。

## 组装和模式

在新工作目录执行 [RoboCasa 安装流程](robocasa-integration.md)，给 `bootstrap_robocasa.py` 加上 `--with-rollout-probe`。将下面的参数追加到 `prepare_robocasa.py`，然后按正常流程构建并验证本地 Bundle。

```bash
--rollout-probe-spec configs/robocasa-rollout-probe.harness.yaml
```

这个参数绑定 HarnessSpec 文件，外层 Bundle 一并冻结该声明和 Python 环境。也可对单任务 `metaos-robocasa-harness` 入口直接传入同名参数。[示例声明](../configs/robocasa-rollout-probe.harness.yaml)

| 设置 | 行为 |
| --- | --- |
| 省略 `--rollout-probe-spec` | 关闭组件 |
| `mode: observe` | 记录分数、阈值和是否会早停，任务继续原生执行。示例使用此模式。 |
| `mode: early-stop` | 超过阈值后通过原生结束接口结束当前 rollout |
| `model: commands_feedback` | 使用本地从头训练的工具指令与执行反馈 GRU |
| `model: actprobe_pretrained` | 使用 ActProbe RoboCasa 预训练后在本地微调的同结构 GRU |
| `threshold_logit` | 可选的有限数值。省略时使用对应权重的历史校准阈值。 |

分数和模型哈希在单任务的 `gateway-commands.jsonl` 中记录为 `rollout_probe_prediction`。原生确认结束后记录 `rollout-probe-stop.json`。campaign 审计这份证据并在确认资源清理后推进。汇总中的 `probe_aborted` 单独计数，任务的完整 rollout 成败仍以正常结束的原生判分为准。[RoboCasa campaign](robocasa-campaign.md)

权重来自此前完成的 RoboCasa 离线实验。跨域版本使用 [ActProbe](https://github.com/air-embodied-brain/actprobe) Apache-2.0 发布的 RoboCasa 特征做预训练。仓库附带两个 NumPy 权重文件，可通过训练输出目录重导出。[权重导出脚本](../scripts/export_robocasa_rollout_probe.py)
