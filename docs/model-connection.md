# 声明式模型连接

`metaos-model-connection` 是独立发行包，使用现有本地 `service` 资源管理模型连接。它支持外部共享 API，或本次运行拥有的前台 OpenSSH 转发；不提供推理代理，也不启动远端模型。

`validate`、`resource` 和 `attach-robocasa` 不联系模型、不启动隧道或设备。`probe` 只发带鉴权的 GET `/health` 和 `/v1/models`，核对精确 model ID；不发送推理。`serve` 持续观察连接并提供本机 readiness。

## 安装与配置

使用新环境和当前发行包，不修改历史实验环境。`DEPENDENCY_WHEELS` 包含已核验的 runtime、contracts、diagnostics、SDK 及依赖 wheel；构建解释器需已有 setuptools/wheel。

```bash
python -m pip --isolated wheel --no-index --no-deps --no-build-isolation \
  --wheel-dir "$NEW_WHEELS" plugins/model-connection
python -m venv "$CONNECTION_ENV"
"$CONNECTION_ENV/bin/python" -m pip --isolated install --no-index \
  --find-links "$DEPENDENCY_WHEELS" \
  "$NEW_WHEELS/metaos_model_connection-0.1.0-py3-none-any.whl"
CONNECTION_PY="$CONNECTION_ENV/bin/python"
```

公开声明 `connection.json` 示例：

```json
{
  "api": "metaos.model-connection/v1",
  "endpoint": "http://127.0.0.1:18000/v1",
  "model": "served-model-id",
  "api_key_env": "OPENAI_API_KEY",
  "health_path": "/health",
  "policy": {
    "startup_timeout_s": 30,
    "outage_timeout_s": 15,
    "request_timeout_s": 3,
    "retry_interval_s": 0.5,
    "poll_interval_s": 2,
    "cleanup_timeout_s": 5,
    "max_tunnel_starts": 3
  }
}
```

不声明 `ssh` 时，只观察既有共享 API，不启动、关闭或抢占其进程。需要托管隧道时，在同一声明中增加：

```json
"ssh": {
  "binary": "/usr/bin/ssh",
  "host": "model.example.org",
  "user": "researcher",
  "port": 10230,
  "remote_host": "127.0.0.1",
  "remote_port": 8000,
  "known_hosts": "/absolute/public/known_hosts",
  "identity_file_env": "MODEL_SSH_IDENTITY_FILE"
}
```

此片段需放入外层 JSON 对象，不能单独作为配置。`MODEL_SSH_IDENTITY_FILE` 的环境变量值为已有私钥的绝对路径，私钥必须属于当前用户且禁止组/其他用户访问。文件内容和该变量值不写入声明或 Bundle。known_hosts 由开发者预先核验主机公钥后提供；其公开字节和 ssh 可执行文件纳入资源内容锁。

托管隧道仅支持明确的 `http://127.0.0.1:PORT` 本地端点；远端服务通过隧道访问。使用 BatchMode 和严格主机密钥校验，禁用 SSH agent、共享 ControlMaster 及用户 SSH 配置。已有本地监听会被拒绝，不关闭共享隧道。

```bash
"$CONNECTION_PY" -I -B -m metaos_model_connection validate --config "$CONNECTION_CONFIG"
# 当前终端通过环境提供所声明的 API key；probe 不会建立缺失的隧道。
"$CONNECTION_PY" -I -B -m metaos_model_connection probe --config "$CONNECTION_CONFIG"
```

## 组装

通用资源生成：

```bash
"$CONNECTION_PY" -I -B -m metaos_model_connection resource \
  --config "$CONNECTION_CONFIG" --python "$CONNECTION_PY" \
  --output "$NEW_POOL/model_connection"
```

生成的 service 提供 `model.chat/v1`、`metaos.model-connection/v1`，输出公开 `endpoint`、`model_name` 和配置指纹。模型消费者绑定 `model.chat/v1`；system 的外层资源绑定 `metaos.model-connection/v1`，使连接就绪检查先于 OS 启动。两者均需在 `requires` 和组合声明 `bindings` 中显式添加。不改变内层 DeviceAPI/SystemSpec 接口。

已有 RoboCasa Bundle 可直接派生，保留原模型、原资产与 OS plan：

```bash
"$CONNECTION_PY" -I -B -m metaos_model_connection attach-robocasa \
  --config "$CONNECTION_CONFIG" --python "$CONNECTION_PY" \
  --template-bundle "$ROBOCASA_TEMPLATE" \
  --composer "$PWD/scripts/metaos_local.py" --output "$NEW_ASSEMBLY"
./metaos-local verify "$NEW_ASSEMBLY/bundle"
```

辅助入口要求原生 `agent.json` 显式配置的模型、端点与连接声明一致，且均使用 `OPENAI_API_KEY`；不改写 Agent 的模型政策。输出必须在模板和已锁定资产之外。新目录包含独立 resources、local.json、Bundle 和 assembly.json，旧资源描述/环境保持原位。使用新 Bundle 作为 [RoboCasa campaign](robocasa-campaign.md) 的模板；campaign 环境也要安装当前 `metaos-robocasa-campaign` wheel。运行 preflight 再核对实际解析后的 Agent 模型和端点。

## 恢复、错误与清理

连接状态为 starting/waiting/ready/recovering/failed/stopping/closed。初次连接使用 startup 预算；成功后每次连续中断使用固定 outage 预算，不随重试延长。SSH 启动次数为整次 service 的总上限。进程退出可替换自己拥有的 SSH 子进程；活着但无法转发的隧道先进行有界观察，持续不通则失败，不无限重建。

错误区分无本地监听、SSH 转发失败、请求超时、HTTP 不健康、鉴权失败、模型 ID 不符、协议错误、SSH 主机密钥/认证失败和重启预算耗尽。连续失败保留最初原因及最后探测结果；成功恢复的暂态观察不会生成执行失败。连接恢复不重发推理请求或设备动作，episode 是否重试由冻结的 campaign 政策决定。

运行证据在 `run/connections/<resource-name>/`：

- `connection.json`：service 身份、状态、配置指纹、终止原因、每代 SSH 的进程身份。
- `diagnostics.jsonl`：终止连接错误和清理子错；不保存原始 HTTP 正文、SSH stderr 或密钥。
- `cleanup.json`：`metaos.service-cleanup/v1`，声明所属 service、子进程退出和是否强制终止。

本地装配器对可选 `cleanup_report` 验证 run 内的普通文件、service PID/start_ticks/boot_id、退出状态及子进程当前缺席；RoboCasa auditor 从冻结 Bundle 获取应检查的报告，独立核对，不因报告字段缺失而跳过。缺报告、归属不符、活子进程和强制终止均不算确认清理。

连接失败发生在 OS 启动前时，composer 的原子、同步落盘 `launches` 记录能够证明尚未尝试启动。`spawning`、缺少记录、出现 managed 工作区或已有 Worker/容器证据都不能作此证明。历史运行没有这些记录时仍采用原来的严格清理要求。

健康与模型列表通过只证明当前地址能响应及提供该 ID，不证明权重身份、图像输入、工具调用或推理质量。已连接 socket 的请求预算覆盖慢响应头/正文；系统 DNS 解析及部分底层 connect/TLS 行为仍受操作系统限制，外层 supervisor 保留完整取消和清理预算。当前验收为本机真实 OpenSSH 与 CPU 装配，不代表新 GPU/模型测评。
