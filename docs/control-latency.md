# 控制通信、遥测与故障注入

Manager 心跳、客户端租约和设备命令是三种独立期限。心跳可达不代表续租可达；诊断中的“ready”和延迟指标均不能授予控制权。Worker 仍使用 1.5 秒 Manager 心跳期限，租约按自身单调时钟的 expires_at_ns 校验。

## 控制与观察的边界

- `state.sqlite3` 的命令接受、执行状态变化、首错、终态、控制 epoch 和故障隔离保持同步提交。提交未确认不能解释为未执行，也不能授权动作重放。
- `events.jsonl` 是辅助观察日志，使用独立 journal 锁；租约事件、命令事件镜像和控制暂停事件从热路径进入有上限的后台队列。进度按命令合并。慢日志不占据数据库事务锁或续租所需的资源锁。
- 待写事件最多 256 条，写线程另持有一个最多 256 条的当前批次；溢出丢弃最旧观察并增加计数。辅助日志可能延迟、丢失或包含晚写入的旧进度；以命令数据库和记录时间判断状态，不能按日志行顺序恢复动作。正常关闭尝试排空队列，写线程未退出则报清理失败。
- Manager 心跳异常路径只更新有上限的内存观察，不同步打印日志。原有传输恢复政策保留：短心跳 RPC、有界恢复；持续心跳故障或重复 health 故障仍隔离实例。
- watchdog 每轮检查 Manager 权限，心跳和控制 RPC 也在执行前检查。达到心跳期限后先撤销权限并设置 suspended，再由 watchdog 停止动作；迟到心跳不能趁 watchdog 尚未调度而恢复旧权限。重新 claim 仍须执行既有停止与对账流程。

## 指标入口

使用当前环境的 `metaos_runtime.client.Client`：

```python
client = Client(endpoint, credentials_file)
manager = client.health()
instances = client.instances()
```

`health()` 提供 Manager 的 renew 转发耗时、Catalog 提交/锁等待、每个实例的 heartbeat/health 观察状态与 RPC 耗时。观察状态为 starting、ready 或 retrying，隔离原因独立存于 fault_code，stopped 表示监控已停止；这些字段不代替实际实例状态。last_error_code 保留最近一次错误，恢复后不抹去历史计数。

对于 desired=running 的实例，监控已停止或已经判定故障时，公开 health.status 立即为 degraded，即使数据库中的 actual 尚在等待提交；不向仍在运行的旧 Worker 恢复转发。

实例的 `last_health` 保存最近一次成功 Worker 健康采样，可能过期；同时检查 `health_updated_at_ns`。Worker 采样包含续租锁等待与总耗时、命令提交和 journal 追加/锁等待耗时，以及遥测积压和丢失计数。公开健康入口不为采样主动写盘。

所有 timing 按进程累计，只有预先声明的操作名，不用 command/task ID 建立动态指标。包含 count、failures、sum_s、max_s、last_s、单调时钟时间及固定边界的非累计直方图。边界最后的 null 表示大于 10 秒；不是精确百分位数。进程重启会重置指标，采样应另行归档；不能将不同进程的单调时间直接相减。

## 可重复的 CPU 故障检查

使用新 wheel 安装到独立 OS 环境；不要向历史测评环境替换 runtime。测试必须有 mock-arm 和 joint-degrees provider：

```bash
METAOS_TEST_ROOT="$DEV_OUTPUT/tests" "$OS_PY" -B -m unittest discover \
  -s tests/p1p2 -p 'test_*.py' -v
```

`test_control_faults.py` 启动独立 Worker，并只在测试子进程注入 journal 等待，不在生产插件增加故障开关。验证：

1. journal 阻塞 11.5 秒、租约 TTL 10 秒，同时阻塞一笔约 4.66 MB Catalog 记录的提交入口并发起状态查询，每四次丢失一个实际到达 Worker 的心跳回复。续租保持相同身份和 epoch，动作只执行一次，终态在日志仍阻塞时提交。
2. 日志阻塞时真实租约到期仍停止动作，旧租约续期被拒绝。
3. 日志阻塞时真实心跳中断仍停止动作，迟到旧 Manager 心跳被拒绝。
4. 精确到期边界上，无需等待 watchdog 调度，心跳和控制 RPC 均拒绝过期权限；遥测溢出有上限且可观察。

验收索引见 `evidence/infra-control-latest.json`。这是本机 CPU/HTTP/进程故障验证；不是硬实时保证、任意拥塞下的服务等级承诺或新 GPU 测评。设备 start/tick/stop 不合作、权威 SQLite/epoch 提交堵塞、操作系统长时间不调度等情况仍可能延迟物理停止，必须保持隔离并由 supervisor 按预算升级处理。持久化介质全面故障不能通过异步遥测消除。
