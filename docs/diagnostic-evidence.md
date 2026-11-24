# 首错、资源关联与安全诊断

`metaos-diagnostics` 是 OS 与 Harness 共用的无第三方依赖包，提供 `metaos.error/v1`、上下文和低频错误 journal，不包含 benchmark、SDK 或资源操作。安装当前 contracts/Harness 时须提供该 wheel，bootstrap 构建已纳入。使用新环境和 Bundle，不向历史实验环境补装来绕过锁漂移。

## 错误契约

```json
{
  "api": "metaos.error/v1",
  "stage": "native.http",
  "code": "native_request_rejected",
  "category": "infrastructure",
  "retryable": false,
  "exception": "HTTPError",
  "http_status": 500,
  "native": {"code": "initialization_timeout", "exception": "TimeoutError", "operation": "reset"},
  "correlation": {
    "run_id": "campaign-id", "revision": "content-digest", "attempt_id": "attempt-id",
    "case_id": "case-digest", "resource_id": "environments/robocasa365",
    "lease_id": "lease-id", "control_epoch": 1, "command_id": "command-id"
  }
}
```

stage/code/exception/native 只接受有长度限制的协议标识，不接受异常正文、traceback、HTTP headers、URL、请求/动作正文和任意嵌套 details。category 为 infrastructure/implementation/agent/verification/cancelled。只有 infrastructure 可声明 retryable；最终仍由 executor/campaign 的政策与清理门槛决定，远端错误不能授权重试。

correlation 另允许 episode/container 身份及镜像摘要。未知身份省略，不能编造 container_id，也不能从记录的 lease_id 推导当前控制权。identifier 是 provider 负责填写的协议元数据；字符白名单不是对任意文本的秘密检测器，不能把密钥放进标识字段。

```python
from metaos_diagnostics import error, scope
from metaos_contracts import SystemError

with scope(resource_id=resource_id, command_id=command_id):
    diagnostic = error("native.reset", "startup_timeout", native={"operation": "reset"})
    raise SystemError("native_request_rejected", "Native operation failed", 503, diagnostic=diagnostic)
```

`SystemError` 增加可选 diagnostic，经投影后通过公开 HTTP 和 Worker RPC 传递，保留原 code/message 和调用签名。`from_exception()` 提取类型和结构化原因，不复制 `str(exc)`；已有诊断的原始阶段继续保留。

## 记录顺序与进程边界

1. RoboCasa executor 通过 `METAOS_DIAGNOSTIC_CONTEXT` 传入 run/revision/attempt/case 四个公开标识；composer 验证后传给 OS、应用，Worker 继承。该上下文不是凭据，不写入 Bundle。
2. Gateway 命令线程添加 resource/lease/control_epoch/command；RoboCasa Operation 显式复制 contextvars，并补充 episode/container 身份。
3. Gateway **先同步保存首个 execution_error，再调用设备 stop**。即使进程在 stop 内退出，命令数据库仍保留原因。重启继续隔离未知动作，不恢复旧执行。
4. stop_error、停止证据、诊断写入错误与首错分别保留。首错写入失败不跳过物理停止；磁盘完全不可写时不承诺持久化成功。
5. OS `open_system` 在反向关闭前记录打开/运行错误，逐个记录关闭子错；清理失败不会替换已有执行异常。没有主错误时仍向上报告清理失败。
6. RoboCasa 打开失败、异步操作失败及 Harness 适配器失败写宿主机 `diagnostics.jsonl`，删除容器后仍可查。journal 追加、owner-only 创建并 fsync，失败返回 false，不替换原错；不用于 health/续租/进度遥测。

`ExecutionError` 增加可选 `diagnostic`、`evidence_path`。ledger 验证分类和关联身份，拒绝其他 run/attempt 的诊断，对自有目录的保留快照记录哈希。首错不可变；后续错误事件引用的证据也参与恢复校验。

preflight 失败保存在独立 metadata 哈希链，不分配 attempt；后续成功不会抹去历史失败，取消另有分类。

## RoboCasa 故障审计

executor 优先读取 Worker 已持久化命令首错，其次读取宿主机结构化 journal、Harness 命令终态；未评分且无更具体记录时，回退到原生 result 的 code/stage/exception 或 composer 的阶段错误。已有有效评分的 attempt 也保留退出/清理子错，不编造执行失败，不改写评分。旧产物丢失的具体原因仍是 unknown。

输出 `audits/error-<sha256>.json`，分别保留首错、执行观察、清理子错及源文件哈希，不复制原始消息或请求正文。按每文件 64 MiB、JSONL 每行 1 MiB 有界读取；超限、损坏或身份不符产生 verification 错误并拒绝重试，保留独立清理审计。Docker 查询失败另存 cleanup.container.inspect 阶段和异常类型，不当作容器消失。

新 provider 需主动采用契约；旧 LIBERO campaign 没有被改写为新 ledger。历史日志已丢失的底层原因无法补回。

## 离线安全导出

```bash
"$CAMPAIGN_PY" -I -B -m metaos_harness.campaign_cli diagnose \
  --campaign "$CAMPAIGN_OUTPUT" --output "$DIAGNOSTIC_JSON"
```

安装后的 `metaos-attempt-campaign diagnose` 等价。输出是 campaign 目录外的新文件，权限 0600，不覆盖。无需 Bundle、模型凭据或 executor；拒绝活动调度器/launcher 的锁。只读查询数据库，不 resume、不打开 provider、不查询或操作 Docker/设备/模型。

先核对 campaign 身份、事件链和物化状态、评分/清理/错误的保留证据哈希及 preflight 链，再输出字段白名单投影：run/revision/attempt、评分与清理状态、首错/清理错误、资源身份、ledger 记录时间线、证据哈希和内容指纹。summary 可以过期，不作为来源。

不复制 manifest、任务指令、prompt、模型请求、动作参数、原始日志、异常正文、凭据、原始文件内容或本机路径。资源状态是历史观察，不代表当前存活/清理认证。校验快照哈希不替代 benchmark 对全部原始评分媒体的专门审计，也不授权接续执行。

## 验证范围

CPU 检查覆盖原生 HTTP 原因穿过 Gateway/停止失败、进程在 stop 内直接退出后的 SQLite 留存、OS 清理不覆盖主错、跨线程上下文、RoboCasa 恢复/跨 attempt 拒绝、证据修改、预检历史、活动锁和离线 CLI。验收见 `evidence/infra-diagnostics-latest.json`，fixture 结果不代表 GPU 仿真或模型成功率。
