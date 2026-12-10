"""BCC driver for the MySQL function/VFS probe set.

The driver attaches return and entry uprobes to the selected MySQL functions,
attaches VFS read/write kprobes, and attributes returned bytes to the
innermost active DBMS function for the same thread.  It keeps cumulative
metrics in the kernel and emits periodic summaries plus immediate alerts.
"""
from __future__ import annotations

import argparse
import atexit
import ctypes as ct
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import sys
import time
import uuid

from .collector import Sink, atomic_json, process_identity
from .mysql_catalog import BY_NAME, MYSQL_PROBES, SCHEMA, SYMBOL_ALIASES, choose_probes

ROOT = Path(__file__).resolve().parent


class Metric(ct.Structure):
    _fields_ = [("calls", ct.c_uint64), ("duration_ns", ct.c_uint64),
                ("bytes", ct.c_uint64), ("maximum_ns", ct.c_uint64)]


class Alert(ct.Structure):
    _fields_ = [("timestamp_ns", ct.c_uint64), ("duration_ns", ct.c_uint64),
                ("bytes", ct.c_uint64), ("pid", ct.c_uint32),
                ("tid", ct.c_uint32), ("func", ct.c_uint32), ("kind", ct.c_uint32)]


def command(args):
    try:
        return subprocess.check_output(args, text=True, stderr=subprocess.PIPE,
                                       timeout=30).strip()
    except subprocess.CalledProcessError as exc:
        raise RuntimeError("command failed: " + exc.stderr[-2000:]) from exc


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def parse_symbols(text):
    """Parse demangled ``nm -C --defined-only`` output into addresses."""
    symbols = {}
    for line in text.splitlines():
        parts = line.split(None, 2)
        if len(parts) != 3:
            continue
        address, kind, name = parts
        if kind.lower() not in {"t", "w"}:
            continue
        try:
            symbols.setdefault(name, int(address, 16))
        except ValueError:
            continue
    return symbols


def resolve_symbols(binary, names, debug_symbols=None):
    source = Path(debug_symbols) if debug_symbols else Path(binary)
    try:
        output = command(["nm", "-C", "--defined-only", str(source)])
    except Exception:
        return {}, list(names)
    symbols = parse_symbols(output)
    resolved = {}
    missing = []
    for name in names:
        wanted = [name] + list(SYMBOL_ALIASES.get(name, ()))
        address = None
        for candidate_name in wanted:
            address = symbols.get(candidate_name)
            if address is not None:
                break
            candidates = [value for key, value in symbols.items()
                          if key == candidate_name or key.startswith(candidate_name + "(")]
            if candidates:
                address = min(candidates)
                break
        if address is None:
            missing.append(name)
        else:
            resolved[name] = address
    return resolved, missing


def inspect_mysql(binary, profile="diagnostic", debug_symbols=None):
    binary = Path(binary).resolve()
    if not binary.is_file():
        raise ValueError("MySQL binary not found: " + str(binary))
    names, selection = choose_probes(profile)
    user_names = [name for name in names if BY_NAME[name].kind == "user"]
    resolved, missing = resolve_symbols(binary, user_names, debug_symbols)
    kallsyms = Path("/proc/kallsyms").read_text(errors="replace")
    kernel = {name: (" %s" % BY_NAME[name].symbol) in kallsyms
              for name in names if BY_NAME[name].kind == "kernel"}
    return {
        "schema": SCHEMA,
        "binary": str(binary),
        "binary_sha256": sha256_file(binary),
        "binary_version": command([str(binary), "--version"]),
        "kernel": platform.release(),
        "machine": platform.machine(),
        "selection": selection,
        "requested_probes": names,
        "resolved_user_symbols": resolved,
        "missing_user_symbols": missing,
        "kernel_symbols": kernel,
        "bcc_available": _bcc_available(),
    }


def _bcc_available():
    try:
        import bcc  # noqa: F401
        return True
    except Exception:
        return False


def source():
    text = (ROOT / "mysql_collect.bpf.c").read_text()
    for probe in MYSQL_PROBES:
        if probe.kind != "user":
            continue
        text += "\nint enter_%d(struct pt_regs *ctx) { return fn_enter(ctx, %d); }\n" % (
            probe.id, probe.id)
        text += "int leave_%d(struct pt_regs *ctx) { return fn_leave(ctx, %d); }\n" % (
            probe.id, probe.id)
    return text


def metric_record(value):
    return {"calls": int(value.calls), "duration_ns": int(value.duration_ns),
            "bytes": int(value.bytes), "maximum_ns": int(value.maximum_ns)}


def collect_run(args):
    names, selection = choose_probes(args.profile)
    binary = Path(args.mysql_binary).resolve()
    resolved, missing = resolve_symbols(
        binary, [name for name in names if BY_NAME[name].kind == "user"],
        args.debug_symbols)
    if missing and not args.allow_missing_symbols:
        raise ValueError("missing MySQL symbols: " + ", ".join(missing))
    available = [name for name in names if name not in missing]
    target = process_identity(args.pid, binary)
    output = Path(args.output).resolve()
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    run_id = uuid.uuid4().hex
    manifest = {
        "schema": SCHEMA,
        "run_id": run_id,
        "status": "starting",
        "selection": selection,
        "requested_probes": names,
        "attached_probes": [],
        "unavailable_probes": missing,
        "target": target,
        "binary": str(binary),
        "binary_sha256": sha256_file(binary),
        "debug_symbols": args.debug_symbols,
        "kernel": platform.release(),
        "arguments": vars(args),
        "started_at_unix_ns": time.time_ns(),
    }
    atomic_json(output / "manifest.json", manifest)

    bpf = sink = None
    stop = [False]
    previous = {}
    old_handlers = {}
    try:
        from bcc import BPF
        cflags = ["-DALERT_LATENCY_NS=%dULL" % int(args.alert_latency_ms * 1e6),
                  "-DALERT_BYTES=%dULL" % int(args.alert_bytes)]
        bpf = BPF(text=source(), cflags=cflags)
        # BCC 0.12 cleanup is not idempotent; own exactly one explicit cleanup.
        atexit.unregister(bpf.cleanup)
        for name in available:
            probe = BY_NAME[name]
            try:
                if probe.kind == "kernel":
                    bpf.attach_kprobe(event=probe.symbol, fn_name=probe.symbol + "_enter")
                    bpf.attach_kretprobe(event=probe.symbol, fn_name=probe.symbol + "_leave",
                                        maxactive=128)
                else:
                    bpf.attach_uprobe(name=str(binary), addr=resolved[name],
                                      fn_name="enter_%d" % probe.id, pid=args.pid)
                    bpf.attach_uretprobe(name=str(binary), addr=resolved[name],
                                        fn_name="leave_%d" % probe.id, pid=args.pid)
                manifest["attached_probes"].append(name)
            except Exception as exc:
                manifest["unavailable_probes"].append(name)
                manifest.setdefault("attach_errors", {})[name] = str(exc)
        if "vfs_write" not in manifest["attached_probes"]:
            raise RuntimeError("kernel vfs_write probe is required")
        key = ct.c_uint32(args.pid)
        bpf["targets"][key] = ct.c_uint8(1)
        sink = Sink(output, int(args.max_output_mb * 1024 * 1024),
                    args.kafka_bootstrap, args.kafka_topic)

        def consume(cpu, data, size):
            alert = Alert.from_buffer_copy(ct.string_at(data, min(size, ct.sizeof(Alert))))
            name = MYSQL_PROBES[alert.func].name if alert.func < len(MYSQL_PROBES) else "unknown"
            sink.write({
                "schema": SCHEMA, "run_id": run_id, "type": "function_alert",
                "timestamp_ns": int(alert.timestamp_ns), "pid": int(alert.pid),
                "tid": int(alert.tid), "probe": name,
                "kind": "latency" if alert.kind == 1 else "io_bytes",
                "duration_ns": int(alert.duration_ns), "bytes": int(alert.bytes),
                "accounting": "notification_only; already included in cumulative summaries",
            })
            sink.handle.flush()

        bpf["alerts"].open_perf_buffer(consume, page_cnt=32)
        for sig in (signal.SIGINT, signal.SIGTERM):
            old_handlers[sig] = signal.signal(sig, lambda number, frame: stop.__setitem__(0, True))
        manifest.update(status="ready", ready_at_unix_ns=time.time_ns())
        atomic_json(output / "manifest.json", manifest)

        started = time.monotonic()
        next_report = started
        while not stop[0] and time.monotonic() - started < args.duration:
            bpf.perf_buffer_poll(timeout=100)
            now = time.monotonic()
            if now < next_report:
                continue
            functions = {}
            for probe in MYSQL_PROBES:
                if probe.name not in manifest["attached_probes"]:
                    continue
                try:
                    value = bpf["metrics"][ct.c_uint32(probe.id)]
                except KeyError:
                    continue
                current = metric_record(value)
                prior = previous.get(probe.name, {})
                functions[probe.name] = {
                    "cumulative": current,
                    "interval": {key: max(0, current[key] - int(prior.get(key, 0)))
                                 for key in ("calls", "duration_ns", "bytes")},
                }
                previous[probe.name] = current
            sink.write({
                "schema": SCHEMA, "run_id": run_id, "type": "function_snapshot",
                "timestamp_ns": time.monotonic_ns(), "pid": int(args.pid),
                "functions": functions,
                "selection": selection,
                "accounting": "cumulative counters; interval fields are deltas",
            })
            sink.handle.flush()
            next_report = now + args.report_seconds
        manifest["status"] = "completed"
        manifest["capture_wall_seconds"] = time.monotonic() - started
    except BaseException as exc:
        manifest.update(status="failed", error="{}: {}".format(type(exc).__name__, exc))
        raise
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
        if bpf is not None:
            try:
                bpf["targets"].clear()
                bpf.cleanup()
            except Exception as exc:
                manifest.setdefault("cleanup_errors", []).append(str(exc))
        if sink is not None:
            try:
                sink.close()
            except Exception as exc:
                manifest.setdefault("cleanup_errors", []).append("sink: " + str(exc))
            manifest.update(output_bytes=sink.bytes, output_records=sink.records)
        manifest["finished_at_unix_ns"] = time.time_ns()
        atomic_json(output / "manifest.json", manifest)


def parser():
    parser = argparse.ArgumentParser(description="MySQL eBPF function/VFS collector")
    sub = parser.add_subparsers(dest="command", required=True)
    doctor = sub.add_parser("doctor", help="inspect MySQL symbols and probe plan")
    doctor.add_argument("--mysql-binary", default="/usr/sbin/mysqld")
    doctor.add_argument("--debug-symbols")
    doctor.add_argument("--profile", choices=("boundary", "resident", "diagnostic", "full"),
                        default="diagnostic")
    collect = sub.add_parser("collect", help="attach to an explicit mysqld PID")
    collect.add_argument("--pid", type=int, required=True)
    collect.add_argument("--mysql-binary", default="/usr/sbin/mysqld")
    collect.add_argument("--debug-symbols")
    collect.add_argument("--output", required=True)
    collect.add_argument("--profile", choices=("boundary", "resident", "diagnostic", "full"),
                         default="diagnostic")
    collect.add_argument("--duration", type=float, default=30)
    collect.add_argument("--report-seconds", type=float, default=1)
    collect.add_argument("--alert-latency-ms", type=float, default=10)
    collect.add_argument("--alert-bytes", type=int, default=1048576)
    collect.add_argument("--max-output-mb", type=float, default=128)
    collect.add_argument("--kafka-bootstrap")
    collect.add_argument("--kafka-topic", default="keeninsight-ebpf-mysql")
    collect.add_argument("--allow-missing-symbols", action="store_true")
    return parser


def main(argv=None):
    args = parser().parse_args(argv)
    if args.command == "doctor":
        print(json.dumps(inspect_mysql(args.mysql_binary, args.profile,
                                       args.debug_symbols), indent=2))
    else:
        collect_run(args)


if __name__ == "__main__":
    main()
