"""MySQL 8.0 probe catalog for the paper's eBPF collection path.

The catalog represents the probes required by the KeenInsight paper:
kernel resource hooks (VFS read/write) and DBMS functions that expose log,
checkpoint, dirty-page flush and lock-wait behavior.  Low-level record-access
helpers are deliberately excluded from diagnostic selections.
"""
from dataclasses import dataclass
from typing import Dict, Iterable, List, Tuple


@dataclass(frozen=True)
class MySQLProbe:
    id: int
    name: str
    kind: str
    symbol: str
    value: str
    group: str


MYSQL_PROBES: Tuple[MySQLProbe, ...] = (
    MySQLProbe(0, "vfs_read", "kernel", "vfs_read", "returned_bytes", "io"),
    MySQLProbe(1, "vfs_write", "kernel", "vfs_write", "returned_bytes", "io"),
    MySQLProbe(2, "log_buffer_flush_to_disk", "user",
               "log_buffer_flush_to_disk", "calls", "log_flush"),
    MySQLProbe(3, "log_write_up_to", "user", "log_write_up_to", "calls", "log_write"),
    MySQLProbe(4, "log_free_check_wait", "user", "log_free_check_wait", "calls", "log_space"),
    MySQLProbe(5, "log_writer_wait_on_checkpoint", "user",
               "log_writer_wait_on_checkpoint", "calls", "checkpoint"),
    MySQLProbe(6, "log_files_wait_for_next_file_available", "user",
               "log_files_wait_for_next_file_available", "calls", "checkpoint"),
    MySQLProbe(7, "buf_flush_do_batch", "user", "buf_flush_do_batch", "calls", "flush"),
    MySQLProbe(8, "lock_wait_suspend_thread", "user",
               "lock_wait_suspend_thread", "calls", "lock"),
)
BY_NAME: Dict[str, MySQLProbe] = {probe.name: probe for probe in MYSQL_PROBES}

# Compiler-inlined source functions may only expose their out-of-line slow path.
SYMBOL_ALIASES = {
    "log_writer_wait_on_checkpoint": (
        "log_writer_wait_on_checkpoint_pessimistic",
    ),
}

# These are implementation helpers, not diagnostic operations.  In particular,
# record access runs per row and would dominate a naive full-function probe set.
LOW_LEVEL = frozenset({
    "rec_get_offsets",
    "row_search_mvcc",
    "btr_cur_search_to_nth_level",
    "mach_read_from_4",
    "ut_delay",
    "os_event_wait_low",
    "ha_innobase::index_read",
    "handler::ha_index_read_map",
})

PROFILES = {
    "boundary": (),
    "resident": (
        "vfs_write",
        "log_writer_wait_on_checkpoint",
        "log_files_wait_for_next_file_available",
    ),
    "diagnostic": tuple(probe.name for probe in MYSQL_PROBES),
    "full": tuple(probe.name for probe in MYSQL_PROBES),
}
SCHEMA = "keeninsight.ebpf.mysql.v1"


def choose_probes(profile: str) -> Tuple[List[str], str]:
    """Return the selected probe names and a short selection label."""
    if profile not in PROFILES:
        raise ValueError("unknown MySQL eBPF profile: " + profile)
    names = list(PROFILES[profile])
    unknown = [name for name in names if name not in BY_NAME]
    if unknown:
        raise ValueError("unknown MySQL probes: " + ", ".join(unknown))
    selected = [name for name in names if name not in LOW_LEVEL]
    if profile in {"resident", "diagnostic", "full"} and "vfs_write" not in selected:
        raise ValueError("kernel vfs_write resource probe is required")
    return selected, "mysql_%s" % profile


def filter_low_level(names: Iterable[str]) -> List[str]:
    """Drop record-access helpers while preserving the selected semantic probes."""
    result = []
    for name in names:
        if name in LOW_LEVEL:
            continue
        if name not in BY_NAME:
            raise ValueError("unknown MySQL probe: " + name)
        result.append(name)
    return result
