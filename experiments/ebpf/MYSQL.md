# MySQL 8.0 eBPF probe path

This branch now includes a MySQL-specific probe path alongside the original
PostgreSQL experiment.  It implements the collection shape required by the
KeenInsight paper:

- kernel resource probes for `vfs_read` and `vfs_write`;
- DBMS uprobes on the log, checkpoint, dirty-page flush and lock-wait path;
- per-thread temporal correlation of VFS returned bytes with the innermost
  active DBMS function;
- explicit exclusion of low-level record-access helpers;
- periodic function summaries plus immediate slow-call/large-I/O alerts;
- optional Kafka delivery through the existing sink.

## Probe allowlist

| Probe | Kind | Group | Purpose |
| --- | --- | --- | --- |
| `vfs_read` | kernel | I/O | read resource signal |
| `vfs_write` | kernel | I/O | write resource signal |
| `log_buffer_flush_to_disk` | DBMS | log flush | redo log-buffer flush |
| `log_write_up_to` | DBMS | log write | log writer progress |
| `log_free_check_wait` | DBMS | log space | waiting for free redo space |
| `log_writer_wait_on_checkpoint` | DBMS | checkpoint | writer blocked on checkpoint |
| `log_files_wait_for_next_file_available` | DBMS | checkpoint | redo-file availability wait |
| `buf_flush_do_batch` | DBMS | flush | dirty-page batch flush |
| `lock_wait_suspend_thread` | DBMS | lock | row-lock wait suspension |

Low-level record-access functions such as `rec_get_offsets`,
`row_search_mvcc`, `btr_cur_search_to_nth_level`, `mach_read_from_4`,
`ut_delay`, `os_event_wait_low`, `ha_innobase::index_read` and
`handler::ha_index_read_map` are deliberately not in any diagnostic profile.
They are retained only as a filter list so an offline selector cannot
accidentally add them.

## Profiles

| Profile | Probes |
| --- | --- |
| `boundary` | no DBMS/resource probes; control only |
| `resident` | `vfs_write`, `log_writer_wait_on_checkpoint`, `log_files_wait_for_next_file_available` |
| `diagnostic` | all probes in the table above |
| `full` | all probes in the table above |

## Correlation and reporting

The BPF program keeps a per-thread stack entry for each active selected DBMS
function.  A `vfs_read`/`vfs_write` return adds its returned byte count to the
innermost active function for that thread.  Calls outside a selected DBMS
function are not attributed to a function.  Function entry/return probes
record call count and elapsed time.

Ordinary observations remain cumulative in kernel maps and are written as
periodic `function_snapshot` records.  Calls above the latency threshold and
VFS returns above the byte threshold are emitted immediately as
`function_alert` records.  Both can be forwarded through the existing Kafka
sink.

## Requirements and commands

The MySQL binary must retain its C++ symbol table.  A binary without symbols
can be inspected, but cannot resolve the DBMS uprobes and the driver will fail
closed unless `--allow-missing-symbols` is explicitly supplied.  If a matching
debug-symbol file is available, pass it with `--debug-symbols`; addresses are
then resolved from the debug file while uprobes attach to the running binary.

```bash
# Read-only symbol and kernel probe check
python3 -m experiments.ebpf mysql doctor \
  --mysql-binary /path/to/symbol-rich/mysqld \
  --debug-symbols /path/to/mysqld.debug \
  --profile diagnostic

# Attach to one explicit mysqld PID
python3 -m experiments.ebpf mysql collect \
  --pid <mysqld_pid> \
  --mysql-binary /path/to/symbol-rich/mysqld \
  --debug-symbols /path/to/mysqld.debug \
  --profile diagnostic \
  --duration 30 \
  --report-seconds 1 \
  --output results/ebpf-mysql
```

The output directory contains `manifest.json` and `events.jsonl`.  A
`function_snapshot` contains cumulative and interval call/duration/byte
counters; a `function_alert` must not be added to the cumulative totals.

## Tuning handoff

`mysql-plan` maps observed DBMS functions to a knob without inventing values:

```bash
python3 -m experiments.ebpf mysql-plan \
  --input results/ebpf-mysql/events.jsonl \
  --candidate '{"innodb_redo_log_capacity": 1073741824}' \
  --output results/ebpf-mysql/tuning_plan.json
```

The candidate is applied and restored by the normal controlled configuration
path.  See [MYSQL_TRIAL.md](MYSQL_TRIAL.md) for an end-to-end TPC-C trial.
