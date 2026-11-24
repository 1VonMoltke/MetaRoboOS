# RoboCasa 原生初始化与故障证据

68 条测评中断的统计、根因证据、已修复范围与后续验收项，见 [基础设施故障复盘](robocasa-infra-retrospective.md)。

`environment.robocasa_device` 可选配置 `native_startup_timeout_s`（600–1800 秒）需要与包含 `/opt/metaos/native_startup.py` 的原生镜像一起使用。未配置时使用原入口。

由 `scripts/robocasa_native_startup.py` 生成的入口核对原生源码哈希，保留原实现，并在内存中调整环境和 VLA 子进程原有的 600 秒 readiness 等待及 `env.reset` 超时。300 秒的附着等待、动作调用、任务 seed、评分规则及任务预算配置不变。初始化仍可能占用原生整体任务时限；不要据此声称实验策略完全相同。

设备将工作目录下的 `native-diagnostics/` 挂载进自己拥有的容器。`startup-events.jsonl` 记录阶段和耗时，`vla_server.log` 及 `cases/` 保存原生日志和 trace，容器删除后仍可查看。该目录属于 OS 诊断产物，不作为 Agent 的上下文输入。数据可能含观察和视频，应按实验产物管理存储空间。

原生 HTTP 异常和停止失败的选定错误字段保存在 `native-errors.jsonl`。Gateway 的终态 `result.execution_error` 保留执行异常类型、错误码和 HTTP 状态；`result.stop` / `stop_error` 保留停止证据。未确认停止时仍为 `outcome_unknown` 并隔离资源，不重放未知动作。

修复时建立新的 OS/Harness 环境，安装非 editable wheel，以新镜像 ID 和配置重新 build/verify。续跑前核对历史 score 哈希及旧容器、进程已退出；从未取得有效成绩的任务开始新 episode，保留旧证据和历史策略差异。

## Docker 启动慢响应

设备对 Docker 启动、查询、删除分别使用 90、15、60 秒的命令预算。`docker run` 超时后最多对账 45 秒，仅查询同一个 name/owner/image（已知时还核对 container ID），不重发 run/start。只有容器身份一致、处于运行状态且原生 HTTP 健康检查通过，才能完成打开；身份不一致、容器已退出、状态仍不确定都拒绝继续。日志抓取为尽力操作，不会因为抓日志超时而跳过资源清理。

外层 system 资源已有的 `startup_timeout_s` 现在同时用于等待 Manager 就绪；显式配置时传递 `--worker-start-timeout`，给 Worker 留该预算减 15 秒（范围 1–3600 秒），为 Manager 启动和附着预留时间。未配置时仍维持外层 120 秒、Worker 75 秒默认值。建议 RoboCasa system 资源显式使用 300 秒。此参数只控制设备打开阶段，与初始化 1200 秒、动作预算、租约和运行中 watchdog 分离。

`metaos manage --worker-start-timeout N` 的值保存在 `manager-config.json`，resume 会沿用原值；不能在 resume 时覆盖成不同预算，需要建立新工作区。发生清理未确认时，campaign 必须保留已产生的评分、停止接续并核对进程和容器，不能仅因它们后来消失就把历史清理状态改为成功。
