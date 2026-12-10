/*
 * MySQL 8.0 function probes plus kernel VFS resource correlation.
 *
 * DBMS function entry/return hooks measure calls and elapsed time.  VFS
 * return hooks attach returned bytes to the innermost active DBMS function
 * for the same thread.  A perf notification is emitted for slow calls or
 * large I/O events; ordinary observations remain cumulative in the maps.
 */
#include <uapi/linux/ptrace.h>

#define MAX_FUNCS 16

struct metric_t {
    u64 calls;
    u64 duration_ns;
    u64 bytes;
    u64 maximum_ns;
};

struct active_key_t {
    u32 tid;
    u32 func;
};

struct alert_t {
    u64 timestamp_ns;
    u64 duration_ns;
    u64 bytes;
    u32 pid;
    u32 tid;
    u32 func;
    u32 kind;
};

BPF_HASH(targets, u32, u8, 32);
BPF_HASH(metrics, u32, struct metric_t, MAX_FUNCS);
BPF_HASH(active_start, struct active_key_t, u64, 256);
BPF_HASH(active_top, u32, u32, 32);
BPF_HASH(vfs_start, u32, u64, 32);
BPF_PERF_OUTPUT(alerts);

static __always_inline int target(void) {
    u32 pid = bpf_get_current_pid_tgid() >> 32;
    return targets.lookup(&pid) != 0;
}

static __always_inline void notify(struct pt_regs *ctx, u32 func, u32 kind,
                                   u64 duration_ns, u64 bytes) {
    u64 identity = bpf_get_current_pid_tgid();
    struct alert_t alert = {};
    alert.timestamp_ns = bpf_ktime_get_ns();
    alert.duration_ns = duration_ns;
    alert.bytes = bytes;
    alert.pid = identity >> 32;
    alert.tid = identity;
    alert.func = func;
    alert.kind = kind;
    alerts.perf_submit(ctx, &alert, sizeof(alert));
}

static __always_inline int fn_enter(struct pt_regs *ctx, u32 func) {
    if (!target()) return 0;
    u64 identity = bpf_get_current_pid_tgid();
    u32 tid = identity;
    struct active_key_t key = {.tid = tid, .func = func};
    u64 now = bpf_ktime_get_ns();
    active_start.update(&key, &now);
    active_top.update(&tid, &func);

    u32 metric_key = func;
    struct metric_t *metric = metrics.lookup(&metric_key);
    if (!metric) {
        struct metric_t zero = {};
        metrics.update(&metric_key, &zero);
        metric = metrics.lookup(&metric_key);
    }
    if (metric) __sync_fetch_and_add(&metric->calls, 1ULL);
    return 0;
}

static __always_inline int fn_leave(struct pt_regs *ctx, u32 func) {
    if (!target()) return 0;
    u64 identity = bpf_get_current_pid_tgid();
    u32 tid = identity;
    struct active_key_t key = {.tid = tid, .func = func};
    u64 *start = active_start.lookup(&key);
    if (!start) return 0;
    u64 now = bpf_ktime_get_ns();
    u64 elapsed = now - *start;
    active_start.delete(&key);

    u32 metric_key = func;
    struct metric_t *metric = metrics.lookup(&metric_key);
    if (metric) {
        __sync_fetch_and_add(&metric->duration_ns, elapsed);
        if (elapsed > metric->maximum_ns) metric->maximum_ns = elapsed;
    }
    u32 *top = active_top.lookup(&tid);
    if (top && *top == func) active_top.delete(&tid);
    if (elapsed >= ALERT_LATENCY_NS) notify(ctx, func, 1, elapsed, 0);
    return 0;
}

static __always_inline int vfs_enter(struct pt_regs *ctx) {
    if (!target()) return 0;
    u32 tid = bpf_get_current_pid_tgid();
    u64 now = bpf_ktime_get_ns();
    vfs_start.update(&tid, &now);
    return 0;
}

static __always_inline int vfs_leave(struct pt_regs *ctx) {
    if (!target()) return 0;
    u32 tid = bpf_get_current_pid_tgid();
    vfs_start.delete(&tid);
    u32 *func = active_top.lookup(&tid);
    if (!func) return 0;
    s64 returned = PT_REGS_RC(ctx);
    if (returned <= 0) return 0;
    u64 bytes = (u64)returned;
    u32 metric_key = *func;
    struct metric_t *metric = metrics.lookup(&metric_key);
    if (metric) __sync_fetch_and_add(&metric->bytes, bytes);
    if (bytes >= ALERT_BYTES) notify(ctx, *func, 2, 0, bytes);
    return 0;
}

int vfs_read_enter(struct pt_regs *ctx) { return vfs_enter(ctx); }
int vfs_read_leave(struct pt_regs *ctx) { return vfs_leave(ctx); }
int vfs_write_enter(struct pt_regs *ctx) { return vfs_enter(ctx); }
int vfs_write_leave(struct pt_regs *ctx) { return vfs_leave(ctx); }
