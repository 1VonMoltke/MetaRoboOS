# Campaign attempt 事务记录

`metaos_harness.attempts.AttemptLedger` 是不依赖 benchmark、模型或 Runtime 的 Harness 库。当前已实现持久状态与证据记录，尚未接入新的 RoboCasa executor/provider 或 campaign CLI；不能据此启动测评。完整进度见 [基础设施改进进度](infra-improvement-progress.md)。

## 身份与生命周期

新建 ledger 分配不可变 `run_id`，将实际工作区位置、manifest、manifest 内容 revision 和任务列表写入事务数据库。新运行拒绝覆盖已有目录；显式 `resume=True` 要求工作区、任务顺序和 manifest 完全相同。复制工作区后不能冒用原运行身份写入 summary。

manifest 由调用方提供已核验的模型、ICL、包、镜像、代码及政策身份，只放公开配置和凭据环境变量名，不放凭据值。完整 manifest 收集和 revision 切换尚待实验政策模块接入。

每条任务分配独立 `attempt_id` 和 ordinal，工作区固定为 `attempts/<attempt_id>/`。先提交执行意图，再由 executor 创建该目录和启动资源。phase 转换为：

```text
planned → waiting → starting → running → scored → cleanup_pending → finished
```

planned/waiting/starting/running 发生错误时也可进入 cleanup_pending。finished 必须已经确认清理，且存在评分或结构化执行失败；未取得评分的 infra 尝试不会计成任务失败。

## 评分与清理分别保存

- `record_score` 保存 success 布尔值、原生证据相对位置与 SHA256。证据必须位于该 attempt 的目录，禁止借用其他任务的分数。一旦接受评分就不能改写，也不能再为该任务分配重试来挑选最好结果。
- `record_cleanup` 单独保存清理状态；确认成功需要保留证据文件及哈希。已有分数但清理失败时分数仍保留，attempt 停在 cleanup_pending，下一条不得启动。
- `record_error` 分开保存首次执行错误和清理错误；只接受结构化 stage/code/exception 标识，不接收原始异常字符串。
- `record_resources` 累积进程、容器、lease、command 身份，拒绝凭据和任意附加字段。记录身份不代表获得权限；ledger 不执行资源清理或动作重放。

## 事务与恢复

attempt 更新和对应事件在同一 SQLite FULL/WAL 事务中提交。事件带顺序、前序哈希、run/attempt 身份；resume 对账事件投影和物化状态，并重新校验证据哈希。summary 原子替换并同步目录，不能覆盖父运行的 summary。

ledger 独占文件锁贯穿调度生命周期；executor 应通过 `pass_fds=(ledger.lock_fd,)` 把同一锁交给 launcher。调度器崩溃后，只要 launcher 仍存活，新调度器就不能进入。`close()` 仅关闭本进程的锁描述符，不显式解锁仍由子进程持有的同一文件描述。

打开或恢复 ledger 不会启动、续跑、重试、清理任何 episode。executor 后续需要根据已有 attempt 工作区和资源身份核对事实，保存原生评分、清理证据后才能推进；不能因一次状态查询失败就分配新 attempt。

## 已验证范围

隔离 wheel 环境覆盖分数与清理独立、未确认清理阻止下一条、清理后的 infra 重试、拒绝最佳分数选择、事务失败回滚、进程中途崩溃恢复、子进程继承锁、工作区复制保护、证据及事件变更检测。测试全部使用 CPU/文件/子进程 fixture，不包含 RoboCasa 仿真。

本阶段 18 项 ledger 检查及 11 项既有 Harness 图检查通过，安装源码与 wheel 内容一致。记录见 [验收索引](../evidence/infra-attempt-ledger-latest.json)。
