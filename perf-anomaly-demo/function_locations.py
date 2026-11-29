#!/usr/bin/env python3
"""Index PostgreSQL/MySQL function definitions for Function Analysis display.

The live profiler reports function names but not their source locations.  The
pinned PostgreSQL source tree is already retained for source evidence, so this
module builds a small name -> file:line index from it.  The index is a display
aid, not a call graph or proof that a function is on the hot path.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Dict, Iterable, Optional

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "results" / "function_locations.json"
MYSQL_CACHE = ROOT / "results" / "function_locations_mysql.json"
SCHEMA = 1
MYSQL_SOURCE_CANDIDATES = (
    Path("/root/mysql-src/src"),
    ROOT.parent / "mysql-src" / "src",
    ROOT.parent / "third_party" / "mysql-8.0.42",
)

DEFINITION = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*\(")
SKIP_NAMES = {
    "if", "for", "while", "switch", "return", "sizeof", "else", "do", "case",
    "defined", "assert", "ereport", "elog", "offsetof", "likely", "unlikely",
    "PG_FUNCTION_INFO_V1", "PG_MODULE_MAGIC", "PGDLLEXPORT",
}


def source_root(configured: str = "", dbms: str = "postgresql") -> Optional[Path]:
    candidates = [Path(configured)] if configured else []
    if str(dbms).lower() in {"mysql", "mariadb"}:
        configured_mysql = os.environ.get("MYSQL_SOURCE_ROOT", "").strip()
        if configured_mysql:
            candidates.append(Path(configured_mysql).expanduser())
        candidates.extend(MYSQL_SOURCE_CANDIDATES)
        for candidate in candidates:
            if candidate and (candidate / "sql").is_dir() and (candidate / "storage").is_dir():
                return candidate.resolve()
        return None
    candidates.extend([
        Path(os.environ.get("POSTGRES_SOURCE_ROOT", "")).expanduser()
        if os.environ.get("POSTGRES_SOURCE_ROOT") else None,
        Path("/root/keeninsight-postgres/third_party/postgresql-12.22"),
        ROOT.parent / "third_party" / "postgresql-12.22",
    ])
    for candidate in candidates:
        if candidate and (candidate / "src" / "backend").is_dir():
            return candidate.resolve()
    return None


def _priority(relative: str) -> int:
    if relative.startswith("src/backend/"):
        return 0
    if relative.startswith("src/common/"):
        return 1
    if relative.startswith("src/port/") or relative.startswith("src/include/"):
        return 2
    if relative.startswith("contrib/"):
        return 3
    return 4


def _is_definition(lines: list[str], index: int, name: str) -> bool:
    line = lines[index]
    if line.rstrip().endswith(";"):
        return False
    if "{" in line:
        return True
    # PostgreSQL puts the opening brace on its own line, but multi-line
    # argument lists can push it several lines down.
    for cursor in range(index + 1, min(len(lines), index + 40)):
        stripped = lines[cursor].strip()
        if not stripped:
            continue
        if ";" in stripped:
            return False
        if "{" in stripped:
            return True
    return False


MYSQL_KEYWORDS = {
    "if", "for", "while", "switch", "return", "sizeof", "else", "do", "case",
    "defined", "assert", "catch", "new", "delete", "throw", "operator",
}
MYSQL_CALLABLE = re.compile(r"(?P<name>[A-Za-z_~][A-Za-z0-9_:~]*)\s*\(")


def _mysql_definition_name(line: str) -> Optional[str]:
    stripped = line.strip()
    if not stripped or stripped.startswith(("#", "//", "/*", "*", "}", "using ", "typedef ")):
        return None
    # Definitions in the MySQL tree are top-level; indented matches are
    # overwhelmingly call sites, which must never be reported as definitions.
    if line[:1].isspace():
        return None
    if "=" in stripped.split("(", 1)[0]:
        return None
    match = MYSQL_CALLABLE.search(stripped)
    if not match:
        return None
    name = match.group("name")
    if name in MYSQL_KEYWORDS or name.endswith("::") or name.startswith("~"):
        return None
    prefix = stripped[:match.start()]
    # Template-qualified methods are not reliably identified by the simple
    # scanner; skipping them avoids aliasing an unrelated free function.
    if "<" in prefix:
        return None
    # Constructors/destructors are useful symbols but bare operators are not.
    if "operator" in prefix:
        return None
    return name


def _mysql_is_definition(lines: list[str], index: int) -> bool:
    text = lines[index]
    if text.rstrip().endswith(";"):
        return False
    if "{" in text.split("(", 1)[-1]:
        return True
    # C++ signatures can span dozens of parameter lines with block comments
    # that themselves contain semicolons.  Mask comments over a bounded
    # window, then accept only a definition whose body opens before any
    # declaration terminator.
    window = "\n".join(lines[index:min(len(lines), index + 120)])
    masked = re.sub(r"/\*.*?\*/", lambda match: "\n" * match.group(0).count("\n"),
                    window, flags=re.S)
    masked = re.sub(r"//[^\n]*", "", masked)
    for char in masked:
        if char == "{":
            return True
        if char == ";":
            return False
    return False


def _mysql_priority(relative: str) -> int:
    for rank, prefix in enumerate((
        "storage/innobase/", "sql/", "sql-common/", "mysys/", "strings/",
        "libbinlogevents/", "storage/", "plugin/", "components/", "extra/",
    )):
        if relative.startswith(prefix):
            return rank
    return 99


def canonical_symbol(name: str) -> str:
    """Strip C++ template arguments so concrete profiler names match tags."""

    text = str(name or "").strip()
    # Perf truncates long C++ symbols; drop an unclosed template tail so the
    # enclosing class can still be used as a source fallback.
    text = re.sub(r"<[^>]*$", "", text).strip()
    text = re.sub(r"\boperator\s+(?=[^A-Za-z0-9_])", "operator", text)
    previous = None
    while previous != text:
        previous = text
        text = re.sub(r"<[^<>]*>", "", text)
    return text


def symbol_keys(name: str, scope: str = "") -> Iterable[str]:
    keys = {str(name)}
    if scope and "::" not in str(name):
        keys.add(str(scope) + "::" + str(name))
    for key in list(keys):
        canonical = canonical_symbol(key)
        keys.add(canonical)
        if "::" in canonical:
            keys.add(canonical.rsplit("::", 1)[-1])
    return {key for key in keys if key}


def _ctags_function_index(root: Path) -> Dict[str, Dict[str, object]]:
    """Use universal-ctags when available for namespaced/class C++ methods."""

    ctags = shutil.which("ctags")
    if not ctags:
        return {}
    dirs = [
        root / name for name in (
            "storage", "sql", "sql-common", "mysys", "strings", "vio",
            "client", "libbinlogevents", "libbinlogstandalone", "plugin",
            "components", "include",
        ) if (root / name).is_dir()
    ]
    if not dirs:
        return {}
    command = [
        ctags, "-R", "--languages=C,C++", "--output-format=json",
        "--fields=+nK", "--extras=+q", "-f", "-",
    ] + [str(path) for path in dirs]
    index: Dict[str, Dict[str, object]] = {}
    try:
        process = subprocess.Popen(
            command, cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1,
        )
    except OSError:
        return {}
    try:
        for line in process.stdout or ():
            try:
                tag = json.loads(line)
            except ValueError:
                continue
            if not isinstance(tag, dict) or tag.get("kind") not in {"function", "class", "struct"}:
                continue
            name = str(tag.get("name") or "")
            if not name:
                continue
            path = str(tag.get("path") or "")
            try:
                relative = Path(path).resolve().relative_to(root.resolve()).as_posix()
            except (OSError, ValueError):
                continue
            if "/test/" in relative or "/unittest/" in relative:
                continue
            location = {"file": relative, "line": int(tag.get("line") or 0),
                        "priority": _mysql_priority(relative)}
            scope = str(tag.get("scope") or "")
            for key in symbol_keys(name, scope):
                key = canonical_symbol(key)
                previous = index.get(key)
                # Qualified spellings point at the most specific source;
                # bare aliases are retained only when no qualified tag exists.
                if previous and previous.get("line") and int(previous.get("priority", 99)) <= int(location["priority"]):
                    continue
                index[key] = dict(location)
    finally:
        process.stdout.close() if process.stdout else None
        process.wait(timeout=10)
    for value in index.values():
        value.pop("priority", None)
    return index


KERNEL_SYMBOL = re.compile(
    r"^(?:__x64_sys_|__sys_|__ia32_sys_|do_sys_|do_sched_|do_fsync|do_writepages|"
    r"do_futex|do_IRQ|do_softirq|do_nanosleep|do_io_getevents|ksys_|vfs_|__vfs_|"
    r"ext4_|__ext4_|file_write_and_wait_range|generic_|__generic_|new_sync_|"
    r"mpage_|io_submit|__io_submit|aio_|tcp_|__tcp_|ip_|__ip_|inet_|__inet_|"
    r"__sock|sock_|sockfd_|blk_|__blk_|bio_|__bio|nvme_|jbd2_|__jbd2_|journal_|"
    r"mark_buffer|unlock_buffer|unlock_page|wait_on_|__wake|wake_|try_to_wake|"
    r"activate_task|deactivate_task|enqueue_|dequeue_|pick_next_|set_next_task|"
    r"schedule|__sched|irq_|hrtimer_|__hrtimer_|remove_hrtimer|__remove_hrtimer|"
    r"ret_from_intr|softirq|__softirq|smp_|apic_|interrupt_entry|handle_edge_irq|"
    r"reschedule_|resched_|perf_|__perf_|x86_|__x86_|intel_pmu|native_|pvclock|"
    r"kvm_|sched_clock|copy_user|copy_page|_copy_to_iter|find_get_|xas_|"
    r"put_prev_|ctx_sched_|task_ctx_|psi_|update_blocked_|run_rebalance_|ttwu_|"
    r"futex_|get_futex|poll_schedule|ppoll$|pread64$|syscall$|process_backlog|"
    r"net_rx_|__netif|netif_|generic_make_request|submit_bio$|bio_|block_write|"
    r"__block_commit_write|generic_write|iov_iter_|rw_verify_|touch_atime|"
    r"__set_page|pagecache_|__mark_inode|__filemap|exit_to_usermode|"
    r"prepare_exit_to_usermode|swapgs_|entry_SYSCALL|__sched_text|"
    r"__softirqentry|__cxx|__libc|_int_free$|__memcpy|__strcmp|__vfprintf|"
    r"cfree@|_raw_spin|native_queued_spin|hardware::crc32_using_pclmul$|"
    r"kmem_|mempool_|__kmalloc|__sbitmap|__local_bh|__check_|__mod_|__test_set|"
    r"update_load_avg|__update_load_avg|update_rq_clock|update_process_times|"
    r"tick_|clock_|common_nsleep|read_tsc|lapic_|fbregs_|fpregs_|security_|"
    r"apparmor_|__fdget|__fget|__lll|_IO_|\[lib|bvec_|blkg_|wbt_|newidle_|"
    r"migrate_task|select_task|prepare_to_wait|autoremove_wake|trigger_load_|"
    r"calc_timer|rb_next|available_idle|check_preempt|event_sched_|io_queue_run|"
    r"flexible_sched_|dev_|__dev_|skb_|__skb_|lru_add_|file_update_time|clockevents_|"
    r"end_bio|io_schedule|clear_page|test_clear_page|__remove_hrtimer|"
    r"__wake_up|__str|__memset|__isoc99|__offtime|OPENSSL_|CRYPTO_|"
    r"do_syscall|ktime_|set_task_cpu|read_events|__update_idle|rcu_|remove_entity|"
    r"do_get_write_access|loopback_|preempt_|__lock_text|group_sched_|find_next_bit|"
    r"get_timespec|switch_fpu|__kfree_skb|__alloc_skb|cpuacct_|aa_|rb_erase|"
    r"handle_irq|__task_rq|tag_pages|sbitmap_|place_entity|set_next_buddy|"
    r"get_nohz_|__rq_qos|syscall_return|wait_for_stable|errseq_|update_cfs_|"
    r"default_wake|simple_copy_to_iter|sk_reset_|sk_stream_|__memchr|__sk_dst_|"
    r"__GI_____|_itoa_word|radix_tree_|account_|page_mapping|timerqueue_|cpumask_|"
    r"lookup_ioctx|_cond_resched|select_idle_|pagevec_|_copy_from_iter|"
    r"__dynamic_cast|visit_groups_merge|EVP_|SHA|google::protobuf|"
    r"flatten_associative_operator|set_next_entity|__handle_irq|mark_wake_futex|__intel_|"
    r"out_of_line_wait|__wait_on_bit|bit_wait_io|check_cfs_|poll_select_|"
    r"submit_bio_wait|map_id_up|load_balance|deadline_remove_|sk_page_|"
    r"from_kprojid|detach_if_pending|__cgroup|_copy_from_user|task_tick_|"
    r"update_io_ticks|do_epoll_|ep_poll|PageHuge|kmalloc_|cgroup_rstat_|"
    r"finish_wait|arch_perf_|__unqueue_futex|dd_bio_|add_transaction_credits|"
    r"plist_add|ipv4_dst_|eth_type_|inc_zone_|rb_insert_|percpu_counter_|"
    r"current_time|__radix_tree|lock_hrtimer_|common_file_perm|__enqueue_entity|"
    r"reweight_entity|blkdev_issue_flush|kfree$|mod_timer|start_this_handle|"
    r"unlink_chunk|__calc_delta|grab_cache_page|record_times)"
)
RUNTIME_SYMBOL = re.compile(
    r"^(?:std::|__cxxabiv1::|__libc|pthread_|__pthread|__lll|start_thread$|"
    r"_int_(?:free|malloc)$|__memcpy|__memset|__strcmp|__str|__vfprintf|"
    r"__vsnprintf|__isoc99|__offtime|cfree@|_IO_|\[lib|OPENSSL_|CRYPTO_|"
    r"__vfscanf|ENGINE_|malloc_|__memcmp|__intel_|fclose|fprintf|fputs|feof|"
    r"fflush|fdatasync|fopen|fread|fwrite|fseek|ftell|rewind|calloc|realloc|"
    r"memcpy|memset|strlen|strcpy|strncpy|strcmp|strncmp|strchr|strstr|snprintf|"
    r"sprintf|printf|vfprintf|scanf|sscanf|clock_gettime|gettimeofday|localtime|"
    r"gmtime|time$|SSL_|BIO_|EVP_|SHA|MD5_|RAND_|CRYPTO_)"
)
THREAD_SYMBOL = re.compile(r"^ib_")


def location_for_symbol(index: Dict[str, Dict[str, object]], name: str):
    """Resolve exact, template-canonical, or enclosing-class source locations."""

    exact = index.get(str(name))
    if exact:
        return exact, "exact"
    canonical = canonical_symbol(str(name))
    found = index.get(canonical)
    if found:
        return found, "canonical"
    if "::" in canonical:
        parent = canonical.rsplit("::", 1)[0]
        found = index.get(parent)
        if found:
            return found, "class"
    return None, None


def missing_symbol_scope(name: str) -> str:
    """Classify a symbol that has no MySQL source location."""

    text = str(name or "").strip()
    if not text:
        return "unindexed"
    if text in {"MYSQLparse", "yyparse", "MYSQLlex"}:
        return "generated"
    if RUNTIME_SYMBOL.match(text):
        return "runtime"
    if THREAD_SYMBOL.match(text):
        return "thread"
    if KERNEL_SYMBOL.match(text):
        return "kernel"
    return "unindexed"


MYSQL_CLASS_DEFINITION = re.compile(
    r"^\s*(?:template\s*<.*?>\s*)?(?:class|struct)\s+([A-Za-z_]\w*)\s*(?::[^;{]*)?\{"
)


def _mysql_class_index(root: Path) -> Dict[str, Dict[str, object]]:
    """Index class/struct definitions for methods with no standalone tag."""

    index: Dict[str, Dict[str, object]] = {}
    for path in root.rglob("*"):
        if path.suffix not in {".h", ".hpp", ".cc", ".cpp", ".c"}:
            continue
        relative = path.relative_to(root).as_posix()
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for number, line in enumerate(lines, 1):
            match = MYSQL_CLASS_DEFINITION.match(line)
            if not match:
                continue
            name = match.group(1)
            previous = index.get(name)
            priority = _mysql_priority(relative)
            if previous and int(previous.get("priority", 99)) <= priority:
                continue
            index[name] = {"file": relative, "line": number, "priority": priority}
    for value in index.values():
        value.pop("priority", None)
    return index


def build_mysql_index(root: Path) -> Dict[str, Dict[str, object]]:
    index: Dict[str, Dict[str, object]] = {}
    paths = sorted(
        path for path in root.rglob("*")
        if path.suffix in {".cc", ".cpp", ".c", ".h", ".hpp"}
        and "/test/" not in path.as_posix()
        and "/unittest/" not in path.as_posix()
    )
    for path in paths:
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            continue
        priority = _mysql_priority(relative)
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for number, line in enumerate(lines, 1):
            name = _mysql_definition_name(line)
            if not name or not _mysql_is_definition(lines, number - 1):
                continue
            location = {"file": relative, "line": number, "priority": priority}
            # Keep qualified C++ names distinct: aliasing a method to its bare
            # name can silently point at an unrelated free function with the
            # same name (for example ha_innobase::open_table vs open_table).
            previous = index.get(name)
            if previous and int(previous.get("priority", 99)) <= priority:
                continue
            index[name] = dict(location)
    # ctags recovers namespaced/class/template methods that the simple C
    # scanner cannot see.  Keep parser bare-name wins to avoid pointing an
    # ambiguous free function at a same-named class method.
    extra = {
        "hardware::crc32_using_pclmul": ("storage/innobase/ut/crc32.cc", 755),
        "ssl_wrapper_service::dummy_function_to_ensure_we_are_linked_into_the_server":
            ("sql/ssl_wrapper_service.cc", 44),
    }
    for key, (relative, line) in extra.items():
        if (root / relative).is_file():
            index.setdefault(key, {"file": relative, "line": line, "priority": 0})
    for key, value in _ctags_function_index(root).items():
        if "::" not in key and key in index:
            continue
        index[key] = dict(value)
    for key, value in _mysql_class_index(root).items():
        index.setdefault(key, dict(value))
    for value in index.values():
        value.pop("priority", None)
    return dict(sorted(index.items()))


def build_index(root: Path, dbms: str = "postgresql") -> Dict[str, Dict[str, object]]:
    if str(dbms).lower() in {"mysql", "mariadb"}:
        return build_mysql_index(root)
    index: Dict[str, Dict[str, object]] = {}
    paths = sorted(list(root.rglob("*.c")) + list(root.rglob("*.h")))
    for path in paths:
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            continue
        if "/test/" in relative or relative.startswith("src/test/"):
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        priority = _priority(relative)
        for number, line in enumerate(lines, 1):
            match = DEFINITION.match(line)
            if not match:
                continue
            name = match.group(1)
            if name in SKIP_NAMES or name.startswith("#"):
                continue
            if not _is_definition(lines, number - 1, name):
                continue
            previous = index.get(name)
            if previous and int(previous.get("priority", 99)) <= priority:
                continue
            index[name] = {"file": relative, "line": number, "priority": priority}
    for value in index.values():
        value.pop("priority", None)
    return dict(sorted(index.items()))


def _read_lines(path: Path) -> list:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _comment_block(lines: list, end_index: int):
    """Return (start_index, text) for the comment block ending before the function."""
    cursor = end_index
    while cursor >= 0 and not lines[cursor].strip():
        cursor -= 1
    if cursor < 0 or not lines[cursor].strip().endswith("*/"):
        return None, None
    end = cursor
    while cursor >= 0 and "/*" not in lines[cursor]:
        cursor -= 1
    if cursor < 0:
        return None, None
    start = cursor
    parts = []
    for line in lines[start:end + 1]:
        text = line.strip()
        if text.startswith("/*"):
            text = text[2:]
        if text.endswith("*/"):
            text = text[:-2]
        text = text.strip()
        if text.startswith("*"):
            text = text[1:].strip()
        if text:
            parts.append(text)
    return start, " ".join(parts).strip()[:1200] or None


def describe_function(name: str, index: Optional[Dict[str, Dict[str, object]]] = None,
                      root: Optional[Path] = None):
    """Read the function signature, leading comment and a bounded source excerpt."""
    index = index if index is not None else load_index()
    location, location_kind = location_for_symbol(index, str(name))
    if not location:
        return None
    root = root or source_root()
    if root is None:
        return None
    path = root / str(location.get("file"))
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return None
    lines = _read_lines(path)
    number = int(location.get("line") or 0)
    if number < 1 or number > len(lines):
        return None
    definition = number - 1

    signature_start = definition
    cursor = definition - 1
    while cursor >= 0 and definition - signature_start < 8:
        text = lines[cursor].strip()
        if not text:
            break
        if (text.startswith("/*") or text.startswith("*") or text.startswith("//")
                or text.endswith("*/") or text.endswith(";") or text.endswith("{")
                or text.endswith("}") or text.startswith("#")):
            break
        signature_start = cursor
        cursor -= 1

    signature_lines = []
    for cursor in range(signature_start, min(len(lines), definition + 60)):
        text = lines[cursor]
        if "{" in text:
            before = text.split("{", 1)[0].strip()
            if before:
                signature_lines.append(before)
            break
        signature_lines.append(text.strip())
    signature = re.sub(r"\s+", " ", " ".join(signature_lines)).strip()[:800]

    comment_start, description = _comment_block(lines, signature_start - 1)
    if description and description.startswith(str(name)):
        description = description[len(str(name)):].lstrip(" \t:-—")
        description = description or None
    excerpt_start = comment_start if comment_start is not None else signature_start
    excerpt_end = min(len(lines), definition + 60)
    excerpt = "\n".join(lines[excerpt_start:excerpt_end])
    if len(excerpt) > 6000:
        excerpt = excerpt[:6000] + "\n…"
    return {
        "name": str(name),
        "file": location.get("file"),
        "line": number,
        "locationKind": location_kind,
        "signature": signature or None,
        "description": description,
        "excerpt": excerpt,
        "excerptStartLine": excerpt_start + 1,
    }


def load_index(root: Optional[Path] = None, rebuild: bool = False,
               dbms: str = "postgresql") -> Dict[str, Dict[str, object]]:
    mysql = str(dbms).lower() in {"mysql", "mariadb"}
    root = root or source_root(dbms=dbms)
    if root is None:
        return {}
    cache = MYSQL_CACHE if mysql else CACHE
    if not rebuild and cache.is_file():
        try:
            payload = json.loads(cache.read_text(encoding="utf-8"))
            if payload.get("schemaVersion") == SCHEMA and payload.get("sourceRoot") == str(root):
                functions = payload.get("functions")
                if isinstance(functions, dict):
                    return functions
        except (OSError, ValueError):
            pass
    functions = build_index(root, dbms)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({
        "schemaVersion": SCHEMA,
        "sourceRoot": str(root),
        "dbms": "mysql" if mysql else "postgresql",
        "generatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "functionCount": len(functions),
        "functions": functions,
    }, ensure_ascii=False), encoding="utf-8")
    return functions


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", default="")
    parser.add_argument("--dbms", default="postgresql")
    parser.add_argument("--rebuild", action="store_true")
    args = parser.parse_args()
    root = source_root(args.source_root, dbms=args.dbms)
    if root is None:
        print("{} source tree not found".format(args.dbms), file=sys.stderr)
        return 2
    functions = load_index(root, rebuild=args.rebuild or True, dbms=args.dbms)
    print("source", root)
    print("functions", len(functions))
    samples = (("do_command", "btr_cur_search_to_nth_level", "open_table")
               if str(args.dbms).lower() in {"mysql", "mariadb"}
               else ("ExecComputeStoredGenerated", "pg_analyze_and_rewrite", "PortalRun"))
    for name in samples:
        print(name, functions.get(name))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
