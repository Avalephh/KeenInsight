# MySQL foreground-TPS SHAP model

This directory contains a local, scenario-calibrated SHAP model trained only
from measured MySQL demo windows. It predicts the normal-control TPS retention
ratio (`pressure TPS / baseline TPS`) from the perf function profile captured
during the pressure phase.

- Training data: `results/mysql_shap_windows/` (nine collection rounds across
  the six focus scenarios, 54 measured windows).
- Target: measured MySQL normal-control TPS retention, not external pressure
  TPS and not a synthetic label.
- Calibration: the six demo scenarios have different retention levels. Their
  measured baseline means are fitted on training folds and the model explains
  the residual variation from the perf profile.
- Features: only MySQL source/function symbols; kernel, runtime, generated, and
  background-thread frames are excluded. The MySQL JOIN planning functions
  `JOIN::optimize`, `JOIN::make_join_plan` and `JOIN::estimate_rowcount` are
  explicitly associated with `read_rnd_buffer_size` because the range optimizer
  reaches the MRR buffer through `get_key_scans_params` /
  `check_quick_select`; the supplement is recorded in the model manifest.
- Method: `ExtraTreesRegressor` plus `shap.TreeExplainer` with
  `tree_path_dependent` background counts.
- Validation: held-out collection rounds, with scenario baselines fitted only
  on the training rounds. Current held-out MAE is about 3.2 percentage points
  (R² about 0.96).

The model is deliberately scoped to the six fixed MySQL demo scenarios. An
unknown scenario is marked unsupported, and a materially new profile outside
the training feature ranges is also marked low confidence. It is not causal
proof and does not replace measured before/after replay.

```bash
python3 perf-anomaly-demo/collect_mysql_shap_windows.py --rounds 3
python3 perf-anomaly-demo/sysinsight_shap.py train-mysql
```
