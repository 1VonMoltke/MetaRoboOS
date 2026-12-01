# Campaign attempt 事务记录

`metaos_harness.attempts.AttemptLedger` 是不依赖 benchmark、模型或 Runtime 的 Harness 库。`campaign.transactional` 提供消费该 ledger 的可组装编排器，独立 CLI 为 `metaos-attempt-campaign`。[RoboCasa executor/provider](robocasa-campaign.md) 已接入，需单独安装 `metaos-robocasa-campaign` 并准备原生模板；原 LIBERO campaign 保留原有入口和行为。完整进度见 [基础设施改进进度](infra-improvement-progress.md)。

## 身份与生命周期

新建 ledger 分配不可变 `run_id`，将实际工作区位置、manifest、manifest 内容 revision 和任务列表写入事务数据库。新运行拒绝覆盖已有目录；显式 `resume=True` 要求工作区、任务顺序和 manifest 完全相同。复制工作区后不能冒用原运行身份写入 summary。

新运行使用 [冻结实验政策](experiment-policy.md) 的 v2 manifest 与 `experiment.json` 快照，固定 executor 身份、采样/重试及标准 CLI 提供的 Harness 包锁；RoboCasa provider 另收集原生模型、ICL、环境、镜像与政策身份。自定义 executor 负责自己的公开身份，凭据只经环境变量传递。政策改变须使用新 Bundle、新运行目录与新 revision，不原地切换旧账本。

每条任务分配独立 `attempt_id` 和 ordinal，工作区固定为 `attempts/<attempt_id>/`。先提交执行意图，再由 executor 创建该目录和启动资源。phase 转换为：

```text
planned → waiting → starting → running → scored → cleanup_pending → finished
```

planned/waiting/starting/running 发生错误时也可进入 cleanup_pending。finished 必须已经确认清理，且存在评分或结构化执行失败；未取得评分的 infra 尝试不会计成任务失败。

## 评分与清理分别保存

- `record_score` 保存 success 布尔值、原生证据相对位置与 SHA256。证据必须位于该 attempt 的目录，禁止借用其他任务的分数。一旦接受评分就不能改写，也不能再为该任务分配重试来挑选最好结果。
- `record_cleanup` 单独保存清理状态；确认成功需要保留证据文件及哈希。已有分数但清理失败时分数仍保留，attempt 停在 cleanup_pending，下一条不得启动。
- `record_error` 分开保存首次执行错误和清理错误；接受结构化 stage/code/exception、可选 diagnostic 与自有 evidence_path，不接收原始异常字符串。分类/关联身份必须一致，恢复时验证所有错误事件的证据哈希。见 [诊断契约](diagnostic-evidence.md)。
- 执行错误另记 `category` 和 `retryable`。只有明确分类为 infrastructure 且 `retryable=True` 的执行错误可自动重试；agent/implementation/verification/cancelled 和清理错误不参与自动重试。已有旧记录缺少重试资格时默认不重试。
- `record_resources` 累积进程、容器、lease、command 身份，拒绝凭据和任意附加字段。记录身份不代表获得权限；ledger 不执行资源清理或动作重放。

## 事务与恢复

attempt 更新和对应事件在同一 SQLite FULL/WAL 事务中提交。事件带顺序、前序哈希、run/attempt 身份；resume 对账事件投影和物化状态，并重新校验证据哈希。summary 原子替换并同步目录，不能覆盖父运行的 summary。

ledger 独占文件锁贯穿调度生命周期；executor 应通过 `pass_fds=(ledger.lock_fd,)` 把同一锁交给 launcher。调度器崩溃后，只要 launcher 仍存活，新调度器就不能进入。`close()` 仅关闭本进程的锁描述符，不显式解锁仍由子进程持有的同一文件描述。

打开或恢复 ledger 不会启动、续跑、重试、清理任何 episode。运行编排器时，executor 根据已有 attempt 工作区和资源身份核对事实，保存原生评分、清理证据后才能推进；不能因一次状态查询失败就分配新 attempt。

## 可组装编排器与 executor 契约

新编排器由 `metaos-harness` wheel 注册，提供 `metaos.campaign/v1`，通过必需端口 `executor` 消费 `metaos.campaign.executor/v1`。公共类型位于 `metaos_harness.campaign_contracts`，也可从 `metaos_harness.campaign` 导入；Host 检查这两个契约的方法集合，行为仍须由 provider 自己验证。

| executor 方法 | 责任与边界 |
| --- | --- |
| `identity()` | 返回已核验的公开实现、模型、资产与政策身份；不启动资源，不含凭据 |
| `cases()` | 返回完整有序任务白名单，如 `[{"task_id":"OpenDrawer","seed":1}]`；禁止重复身份 |
| `preflight(output)` | 检查运行条件，不创建 episode 资源；失败时不分配 attempt |
| `execute(context, *, lock_fd, started)` | 每个 attempt 仅启动一次；launcher 继承锁；启动后立即 `started([资源身份])`，等待并按预算清理 |
| `reconcile(context)` | 核对既有日志、评分及资源身份；不启动或重放旧动作；返回观察，不以缺少日志推断清理成功 |
| 可选 `execution_scope()` | 返回上下文管理器。恢复对账后进入，可核对上次运行的跨 attempt 资源。资源在运行预检通过后按需启动，并在释放 campaign 锁前关闭。 |

`AttemptContext` 带不可变 run/revision/attempt/case 身份、ordinal、任务、attempt 目录、phase 和已记录资源。修改其任务副本不会改变 ledger。`execute` 必须在返回/抛出中断前完成其拥有资源的有界清理；强杀不能冒充清理成功。新资源只能写入自己 attempt 目录，不能使用父运行的可变 summary 作为评分来源。

统一 CLI 的 `preflight --bundle ... --output ...` 使用新目录检查前提，保留报告但不创建 ledger/attempt。executor 可返回 `PreflightEvidence` 或抛出 `PreflightFailure`，文件位于传入的 provider 目录；探针继承当前运行锁并在返回前清理。run 复用检查并将成功/失败报告哈希及清理状态存入事务链；预检清理未确认时阻止后续启动。独立预检可用 `diagnose --preflight ... --output ...` 安全导出，详见 [预检契约](preflight.md)。

两方法返回 `AttemptObservation`，分别携带：

- `ScoreEvidence(success, path)`：已核验的原生评分；校验 task/seed、原始分数、trace、媒体及 benchmark 规则是 executor 的责任。
- `CleanupEvidence(confirmed, path)`：独立清理证明。**证据需是保留不变的快照**，不要引用后续仍会写入的活动日志。评分与清理证据必须在自己的 attempt 目录内。
- `ExecutionError(stage, code, category="infrastructure", retryable=False, exception=None, diagnostic=None, evidence_path=None)`：首错和重试资格；`cleanup_errors` 独立记录清理子错。diagnostic 遵守 `metaos.error/v1`，证据须为自有 attempt 中的保留快照。
- `resources`：完整且已核对归属的进程、容器、lease、command 身份；不代表可以续用过期权限。

编排器先提交 starting，再调用 execute。`started` 在返回 executor 前将资源身份和 running 状态落盘。两者之间崩溃仍保留 starting，必须对账，不能当作从未执行。只有 planned/waiting 能按原 attempt 身份继续首次启动。已启动的未完成 attempt 全部先 reconcile；对账异常保持未确认，不执行下一条。

恢复评分发生在新任务 preflight 之前，因此 API 密钥缺失不会阻止继承已完成的原生结果。只有评分或分类错误、且清理确认后才能 finished；有评分不重试。重试上限按已持久化 ordinal 跨重启累计，每个任务最多 `1 + infra_retries` 次。没有资格或预算耗尽则 fail-fast，不跳过该任务继续跑。显式取消不属于自动 infra 重试；已取消且未判分的运行需保留证据，并按目标另建新运行。

配置为 `count`（正整数或 `all`）、`selection`（`first`/`random`）、`selection_seed` 和 `infra_retries`（0..5，默认 0）。随机抽样固定 seed 并保留原面板相对执行顺序。manifest 冻结 executor 身份、全白名单哈希、选择、政策及已核验 Harness lock；身份漂移拒绝续跑。`manifest` 离线导出清单，`report` 按 revision 分组并披露跨运行重复采样，不合并异构成功率。见 [政策契约与边界](experiment-policy.md)。

## 独立 CLI

下面的 `CAMPAIGN_SPEC` 必须声明一个**实际安装的** executor provider，以及绑定它的 `campaign.transactional`。通用 CLI 不替你安装 benchmark 或构造其配置。

```bash
"$HARNESS_PY" -I -B -m metaos_harness.cli components
"$HARNESS_PY" -I -B -m metaos_harness.campaign_cli plan --spec "$CAMPAIGN_SPEC"
"$HARNESS_PY" -I -B -m metaos_harness.campaign_cli build \
  --spec "$CAMPAIGN_SPEC" --output "$CAMPAIGN_BUNDLE"
"$HARNESS_PY" -I -B -m metaos_harness.campaign_cli verify --bundle "$CAMPAIGN_BUNDLE"
"$HARNESS_PY" -I -B -m metaos_harness.campaign_cli run \
  --bundle "$CAMPAIGN_BUNDLE" --output "$CAMPAIGN_OUTPUT"
# 同一 Bundle、政策和输出目录，显式恢复：
"$HARNESS_PY" -I -B -m metaos_harness.campaign_cli run \
  --bundle "$CAMPAIGN_BUNDLE" --output "$CAMPAIGN_OUTPUT" --resume
```

安装后的 `metaos-attempt-campaign` 提供相同子命令。plan/build/verify 只检查声明、provider plan 和锁，不调用 factory/open，也不调用 preflight/execute。executor 的 plan 应把自己的输入身份加入组件计划，才能在 Host 打开前检出锁漂移。运行状态为 completed/blocked/failed/cancelled/preflight_failed；退出码分别为 0/2/2/130/2。`summary.json` 是原子快照，实时状态仍须结合 ledger 和实际资源身份判断，不能只看可能过时的 running。

测试专用 executor 位于 `tests/fixtures/campaign-executor`，通过独立 wheel 安装，**不随产品默认安装，不是 RoboCasa executor**。它支持文件/子进程故障注入，也可运行真实 mock composer；其分数仅表示 CPU 机制验证，不能计为模型或仿真 benchmark 成绩。

`diagnose --campaign "$CAMPAIGN_OUTPUT" --output "$DIAGNOSTIC_JSON"` 无需 Bundle 或 executor，验证账本并导出安全投影；拒绝活动锁，不续跑或操作资源。preflight 错误独立保留，没有 attempt 也可诊断。见 [安全导出](diagnostic-evidence.md)。

## 已验证范围

隔离 wheel 环境覆盖分数与清理独立、未确认清理阻止下一条、清理后的 infra 重试、拒绝最佳分数选择、事务失败回滚、进程中途崩溃恢复、子进程继承锁、工作区复制保护、证据及事件变更检测。测试全部使用 CPU/文件/子进程 fixture，不包含 RoboCasa 仿真。

ledger 基础阶段记录见 [原验收索引](../evidence/infra-attempt-ledger-latest.json)。编排器阶段增加独立安装 provider、CLI plan/build/verify、评分/清理阻断、重试资格及跨重启预算、未知启动观察、取消、调度器崩溃后存活 launcher 持锁，以及实际 composer → Manager/Worker → mock 动作与清理。最新阶段见 [编排器验收索引](../evidence/infra-campaign-runner-latest.json)，不包含 GPU/RoboCasa 或远程模型测评。
