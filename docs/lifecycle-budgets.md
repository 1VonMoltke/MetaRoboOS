# 生命周期预算与清理确认

MetaRoboOS 的本地执行链路区分启动、命令有效期和清理预算。超时只表示等待结束，不能证明服务端未执行，也不能证明资源已停止。

## 本地资源声明

`metaos.local-resource/v1` 的 system 资源支持以下预算字段（附加在原有含 `api/kind/paths` 的声明上）：

```json
{
  "startup_timeout_s": 300,
  "worker_cleanup_timeout_s": 90,
  "native_cleanup_timeout_s": 90,
  "cleanup_timeout_s": 195
}
```

- `startup_timeout_s`：外层启动预算；显式声明时 Worker 启动预算扣除 15 秒 supervisor 余量，范围限制见 CLI。
- `worker_cleanup_timeout_s`：Worker 停止命令、关闭 Gateway 和逆序关闭组件的共享预算，默认 90 秒。
- `native_cleanup_timeout_s`：Worker 退出后，Manager 对拥有的原生容器核对及回收的预算，默认 90 秒。
- `cleanup_timeout_s`：外层等待 Manager 退出的预算，至少为以上两项之和加 15 秒，默认自动计算。application 默认 40 秒，service 默认 10 秒。

Worker/native 清理预算各为 1–3600 秒。外层预算大于 0 且不超过 86400 秒。过小的 system 外层预算在 compose/build 时即被拒绝。

直接运行 Runtime 时使用 `manage --worker-cleanup-timeout 90 --native-cleanup-timeout 90`。预算写入 `manager-config.json`；`--resume` 不允许更改。修改政策需要新 Bundle/运行目录，涉及依赖变更时需要新环境；不能修改旧锁绕过校验。

同进程的 `serve` 使用 `--cleanup-timeout`（默认 90 秒）为 Gateway 与组件关闭提供共享预算；它没有独立 Worker 的进程隔离，阻塞插件应使用 `manage` 运行。

## 预算传播

`metaos_contracts.lifecycle` 提供 `Deadline`、`timeout_for`、`deadline_scope`、`Lifecycle`、`lifecycle_scope` 和 `cleanup_scope`，不依赖具体 Runtime 或仿真环境。

- 时间戳采用本机 monotonic 纳秒，只适合同一机器、同一次系统启动；不作为跨机器协议。
- 嵌套的 `deadline_scope` 取所有父级限制；HTTP/Docker 等待使用剩余预算。
- 命令执行使用原 `not_after_ns`。RoboCasa 的异步 Operation 复制调用上下文，使设备 HTTP 线程也受命令期限限制。
- 命令取消/过期后的停止使用独立的最多 10 秒预算；进程关闭时还受共享清理期限限制。
- 启动失败使用 `cleanup_scope` 切换至清理预算。多个组件的逆序关闭共享截止时间，不为每个组件重新起算。
- 启动期间收到 SIGTERM/SIGINT 会阻止后续启动操作，并关闭已打开资源。任意阻塞的第三方 Python 调用不能被协作式 deadline 强制中断，最终由 supervisor 按身份升级终止，并保留未确认状态。

新设备插件应在外部 I/O 前调用 `timeout_for(本次最大等待秒数)`，异步线程需要显式复制 context。公共 `DeviceAPI` 和 SDK 的 `describe/plan/prepare/open` 签名保持兼容；第三方插件不会自动获得对阻塞函数的抢占能力。

## 停止确认与对账

shutdown RPC 仅确认请求已接受，不代表 handle 已关闭。Manager 只有在同一 Worker 身份和 generation 的关闭记录存在、进程已退出、未强制终止、原生资源清理无错误时，才报告 `cleanup_confirmed=true`。

容器对账校验 name、owner、image 及已有 container_id。删除回复丢失时只查询同一身份的消失状态；不重复删除或启动。容器消失不等于物理动作停止确认，证据保留 `physical_stop_confirmation=false`。

超预算、归属不符或无法确认的停止保留 `fault/stop_unconfirmed`，需要显式对账。启动错误与清理错误分别保留；不能以获取新 lease 的方式继续执行旧动作。

## 验证范围

CPU 回归覆盖真实 Worker 延迟 5 秒关闭、超过预算后的强制退出、启动期间信号取消、HTTP 查询剩余预算、容器删除回复丢失和错误归属拒绝。它们不代替 GPU/真实模型或原生仿真资格验证。

后续 campaign 状态机、统一诊断包和完整实验 manifest 的进度见 [改进进度](infra-improvement-progress.md)。
