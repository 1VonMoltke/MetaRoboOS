# 验收索引离线审计

`scripts/audit_evidence.py` 使用标准库读取本机证据，不导入 provider、不查询进程/模型/设备，不修改索引或修复历史哈希。它兼容结构化 `artifacts` / `sha256`，以及早期的 `summary_sha256`、`wheel_sha256` 字段。

```bash
python -B scripts/audit_evidence.py \
  --index evidence/infra-preflight-latest.json --output "$NEW_AUDIT_JSON"

# 早期索引没有 wheel 路径时，显式提供待核对文件；不因文件名相同就接受。
python -B scripts/audit_evidence.py \
  --index evidence/infra-attempt-ledger-latest.json \
  --legacy-wheel "$HISTORICAL_WHEEL" --output "$NEW_LEGACY_AUDIT_JSON"
```

支持多个 `--index` 和 `--wheelhouse`；`--legacy-wheel` 仅适用于单个索引。历史 summary 中以文件名记录的 wheels 仅在显式 wheelhouse 中查找，以完整 SHA256 匹配。摘要通过哈希核对后，才继续核对其中可识别的测试日志和 wheel；解析摘要前会再次核对所读字节，避免把变化后的内容当作已验证证据。

输出为本地报告，包含路径，不是脱敏分享包。`--output` 使用新的普通外部文件，权限 0600；不覆盖现有文件，也不在索引或被校验文件的父目录内新增报告。省略该参数只输出 JSON。索引中的路径按记录读取；自定义相对路径相对于命令的当前工作目录，仓库历史索引使用绝对路径。

状态含义：

- `passed`：本工具可解析的哈希引用已核对；未带哈希的引用另列 `unhashed_references`，不冒充不可变证据。
- `failed`：实际字节与 pin 不符、文件缺失/不可读、哈希无效或 JSON 不合法。
- `incomplete`：没有可核对的哈希、缺少明确文件路径或未找到声明的 wheel。`source_verified=true` 等布尔值不能替代实际字节验证。

任一索引 failed/incomplete，CLI 退出码为 2，总状态为 `needs_attention`；全部通过才返回 0。工具只验证文件身份，不证明测试结论、benchmark 成绩或资源当前已清理。

## 2026-11-24 历史限制

早期 `infra-attempt-ledger-latest.json` 的摘要和两组测试日志哈希可核对，但记录的 Harness wheel pin 为 `18b26c…651f5`，阶段目录现存同名文件为 `d7e63d…d2f01e`；在已检查的各阶段 wheels/wheelhouse 中没有找到原 pin 对应文件。原始索引不改写，审计按 mismatch 报告。当前代码的 ledger 回归和当前发行包身份另有后续证据，不能用它们补造旧 archive 的存在，也不能仅凭此差异断定当时测试无效。

统一复核记录见 [验收就绪索引](../evidence/infra-acceptance-readiness-latest.json)。这项历史缺口与当前未执行的 GPU episode 分开披露。
