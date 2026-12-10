# MySQL eBPF 采集到调优的接入试验

## 1. 试验条件

- MySQL 8.0.42，4 vCPU，本机 TPC-C-shaped `full_mix`，8 个客户端。
- eBPF：`mysql` diagnostic profile，9/9 probe 已挂载（VFS read/write + 7 个 DBMS 函数）。
- 采集：1 s 汇报；事件写入 `events.jsonl`。
- 调优：`innodb_redo_log_capacity` 100 MiB → 1 GiB；应用后保持 20 s，再恢复原值。
- 每个测量窗口 20 s；工作负载和采集器独立于原 bridge/门户。

## 2. 结果

| 阶段 | TPS | 平均时延 | 说明 |
|---|---:|---:|---|
| 无采集 | 425.18 | 17.00 ms | 仅 TPC-C |
| eBPF 诊断采集，调优前 | 426.98 | 18.32 ms | 9 个 probe；事件约 2k 条 |
| eBPF 采集 + redo 1 GiB，调优后 | 462.86 | 17.99 ms | +8.4% vs 调优前 |
| 复跑：调优前 | 426.35 | 18.24 ms | 9 个 probe |
| 复跑：调优后 | 479.81 | 17.72 ms | +12.5% vs 调优前 |
| 无调优对照：phase1/2/3 | 429.92 / 423.62 / 418.38 | — | 3 个连续窗口自然下降 |

eBPF 采集本身在该工作负载下没有产生可测量的 TPS 损失：无采集 425.18，采集 426.98（第一轮）；第二轮无采集 425.73，采集 426.35。差异在噪声范围内。

## 3. eBPF 如何选中参数

采集窗口内观察到：

- `buf_flush_do_batch`
- `log_write_up_to`

`mysql_tuning.py` 将这两个函数映射到 `innodb_redo_log_capacity`，并生成：

```json
{
  "status": "candidate_ready",
  "matchedKnobs": ["innodb_redo_log_capacity"],
  "candidate": {"innodb_redo_log_capacity": 1073741824}
}
```

随后由现有受控配置路径应用、复测并恢复。应用状态为
`applied_and_restored`，恢复前值 104857600。

## 4. 边界

- 这是**接入验证**，不是完整论文闭环：候选值来自已有的受控候选（1 GiB），本次没有重新运行 LLM 生成候选，也没有把 eBPF 事件接入 SHAP 训练。
- eBPF 负责函数证据和参数选择；应用/复测/恢复复用了现有 MySQL 配置路径。
- 两轮调优都观察到吞吐提升，且无调优对照在连续窗口中下降，支持提升不是单纯预热；仍需更多随机顺序轮次确认统计显著性。
- 当前采集依赖带 C++ 符号的 mysqld；试验使用与运行中二进制 build-id 匹配的 debug symbols，通过地址挂载 uprobe。
